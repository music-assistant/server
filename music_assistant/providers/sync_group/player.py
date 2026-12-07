"""Sync Group Player implementation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import (
    PlayerCommandFailed,
    ResourceBusyError,
    UnsupportedFeaturedException,
)
from propcache import under_cached_property as cached_property

from music_assistant.constants import (
    APPLICATION_NAME,
    ATTR_GROUP_MEMBERS,
    CONF_DYNAMIC_GROUP_MEMBERS,
    CONF_GROUP_MEMBERS,
    CONF_POWER_CONTROL,
    PlaybackMethod,
)
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.models.player import DeviceInfo, PlayerMedia
from music_assistant.models.player_protocol import (
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)

from .constants import (
    CONF_ALLOWED_MEMBERS,
    CONF_ENTRY_SGP_NOTE,
    EXTRA_FEATURES_FROM_MEMBERS,
    FEATURES_FROM_LEADER,
    IDLE_GRACE_SECONDS,
    PLAYBACK_START_TIMEOUT,
    REFORM_DEBOUNCE_SECONDS,
    RELEASED_MEMBER_RETURN_TIMEOUT,
    STUCK_MEMBER_TIMEOUT,
    VOLUME_FEATURES_FROM_MEMBERS,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from music_assistant_models.enums import RepeatMode
    from music_assistant_models.player import PlayerSource

    from music_assistant.models.player import Player

    from .provider import SyncGroupProvider


def _is_online(player: Player) -> bool:
    """Return whether a player takes part and its device is on the network."""
    return player.available and not player.offline_by_power_control


def _can_group_with_once_playing(player: Player) -> set[str]:
    """Return the ids of the players a player can group with once the group plays on it."""
    # A source of its own, such as a TV input, keeps what its audio protocols can group with
    # out of its can_group_with, and the queue of the group replaces that source.
    return player.can_group_with | player.protocol_can_group_with


def _is_group_capable(player: Player) -> bool:
    """Return whether a player can be grouped, so a group can offer it as a member."""
    # A slaved player reports an empty can_group_with while it is synced, but it is
    # group-capable all the same and joining it takes it over from its current leader.
    return bool(_can_group_with_once_playing(player) or player.synced_to)


def _plays_own_input(player: Player) -> bool:
    """Return whether a player plays an input of its own, such as a soundbar its TV."""
    return player.playback_state == PlaybackState.PLAYING and any(
        source.is_input and source.id == player.active_source for source in player.source_list
    )


class SyncGroupPlayer(PlayerProtocol):
    """Sync Group Player implementation."""

    _attr_type: PlayerType = PlayerType.GROUP
    _attr_role = ProtocolRole.VIRTUAL
    sync_leader: Player | None = None
    """The player of the member that leads this syncgroup while it is formed."""

    def __init__(self, provider: SyncGroupProvider, protocol_id: str) -> None:
        """
        Initialize SyncGroupPlayer instance.

        :param provider: The sync group provider.
        :param protocol_id: Id of the protocol of the group, whose config is stored.
        """
        super().__init__(provider, protocol_id)
        # the default name, not the custom one: the player's name already prefers the
        # custom name, while update_state persists this one as the default name
        self._attr_name = self.config.default_name or f"SyncGroup {protocol_id}"
        self._attr_available = True
        self._attr_device_info = DeviceInfo(model=provider.name, manufacturer=APPLICATION_NAME)
        # Group players default to "no opinion" on power. The session lifecycle
        # (form on play, dissolve on stop, debounced idle deform) governs whether
        # the group is considered active. Users who want an explicit on/off button
        # can assign 'Fake power control' which is then reflected via extra_data.
        self._attr_powered = None
        self._attr_needs_poll = True
        # task that dissolves the group after the idle grace window expires
        self._idle_grace_task: asyncio.Task[None] | None = None
        # task that re-forms the group (debounced) after the sync leader was removed
        self._reform_task: asyncio.Task[None] | None = None
        # Takeover acquired while fake power forms the group before play_media.
        self._pending_content_takeover: tuple[PlayerProtocol, object] | None = None
        self._preparing_play_media = False
        # the member an input is being selected of, for as long as the selection runs
        self._selected_input_leader: Player | None = None
        # protocol hint for the debounced re-form, snapshotted before the old
        # leader was cleared so the new leader keeps protocol continuity
        self._reform_protocol_domain: str | None = None
        # monotonic timestamp of the last playback start issued to the leader
        # (-inf means never)
        self._playback_start_at: float = float("-inf")
        # set while the live session goes from its leader to one of its members
        self._session_changes_hands = False
        # members that left the sync leader outside this group, with their protocol of the live
        # session, if any: judged once they stay out
        self._left_members: dict[str, PlayerProtocol | None] = {}
        # members a group with fixed members leaves out of its playback until it forms again
        self._kept_out_member_ids: set[str] = set()
        self._update_attributes()

    @cached_property
    def is_dynamic(self) -> bool:
        """Return if the player is a dynamic group player."""
        return bool(self.config.get_value(CONF_DYNAMIC_GROUP_MEMBERS, False))

    @property
    def synced_to(self) -> str | None:
        """Return the id of the player this player is synced to (sync leader)."""
        # groups can't be synced
        return None

    @property
    def is_active_session(self) -> bool:
        """
        Return whether this sync group is currently holding its members.

        The session is considered active while a sync leader is set (formed and
        potentially playing/paused), while the idle grace timer is still
        pending, or while a debounced re-form is pending. The state derivation
        reads this to decide whether the configured members should be marked as
        ``active_group`` for this group.
        """
        return (
            self.sync_leader is not None
            or self._idle_grace_task is not None
            or self._reform_task is not None
        )

    async def on_config_updated(self) -> None:
        """Handle logic when the PlayerConfig is first loaded or updated."""
        # Config is only available after the player was registered
        self._cache.clear()  # clear to prevent loading old is_dynamic
        preset_members = cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []))
        if self.is_dynamic:
            # In dynamic mode the configured members act as a preset: they are
            # pulled in when the group is powered on
            self._attr_static_group_members = []
            self._attr_supported_features.add(PlayerFeature.SET_MEMBERS)
        else:
            self._attr_static_group_members = list(preset_members)
            self._attr_supported_features.discard(PlayerFeature.SET_MEMBERS)
        # Only realign the effective member list to the preset when we are
        # dormant. Otherwise a config save (e.g. user toggling an unrelated
        # field) would wipe any dynamic joins that happened during this session.
        if not self.is_active_session:
            self._attr_group_members = list(preset_members)

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        # PlayerFeature.POWER is intentionally NOT advertised by default: it forces
        # users to remember to power the group off to release its members, which
        # makes "play X on a single member from HA" silently redirect to the whole
        # group long after playback ended. The new lifecycle forms the group on
        # play and dissolves it on stop (with a short idle grace), so explicit
        # power control is no longer required.
        # Users who DO want an explicit on/off button can assign 'Fake power
        # control' in the player config; we then advertise POWER so the UI shows
        # the toggle. The raw config value is read here to avoid recursion via
        # the power_control property (which itself may inspect supported features).
        base_features: set[PlayerFeature] = {PlayerFeature.PLAY_MEDIA}
        # the power control is a setting of the player, not of this protocol
        if (player := self.player) and self.mass.config.get_player_value(
            player.player_id, CONF_POWER_CONTROL
        ) == PLAYER_CONTROL_FAKE:
            base_features.add(PlayerFeature.POWER)
        if self.is_dynamic:
            base_features.add(PlayerFeature.SET_MEMBERS)
        if self.sync_leader:
            # playback capabilities (enqueue, gapless, DSP) and the transport of a source
            # the leader plays itself stay bound to the sync leader: those commands are
            # only ever forwarded there
            base_features.update(
                (EXTRA_FEATURES_FROM_MEMBERS | FEATURES_FROM_LEADER)
                & self.sync_leader.supported_features
            )
            member_features = VOLUME_FEATURES_FROM_MEMBERS
        else:
            member_features = EXTRA_FEATURES_FROM_MEMBERS
        # Volume and mute are fanned out to every capable member of the live session,
        # so an active sync leader that lacks a control must not hide it from the
        # group. A dormant group derives all of its features from the configured members.
        for member_id in self.group_members:
            member_player = self.mass.players.get_player(member_id)
            if member_player and _is_online(member_player):
                for feature in member_features:
                    if feature in member_player.supported_features:
                        base_features.add(feature)
        return base_features

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the continuous stream only while the sync leader plays its queue as one."""
        # the group plays with the playback method of its leader, it has no setting of its own
        if (leader := self.sync_leader) and leader.flow_mode:
            return {PlaybackMethod.CONTINUOUS}
        return {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS}

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return WAV, FLAC and MP3 in the sample rates of the sync leader."""
        # not cached: sync_leader can change during dynamic group reforms,
        # so we always re-resolve to stay in sync with the current leader
        if session := self._active_session_protocol():
            sample_rates = session.get_supported_sample_rates()
        else:
            sample_rates = [(44100, 16), (48000, 16)]
        return playable_formats_for(
            (ContentType.WAV, ContentType.FLAC, ContentType.MP3), sample_rates
        )

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the group plays the sample rates of its sync leader."""
        return True

    def resolve_output_protocol(self) -> PlayerProtocol:
        """Return the protocol of the sync leader that plays the stream, else the group itself."""
        return self._active_session_protocol() or self

    def pull_channel_count(
        self, source_channels: int | None, joining: Sequence[PlayerProtocol] = ()
    ) -> int | None:
        """
        Return the channel count the leader pulls the audio of a source in, or None.

        A group that is not formed answers what it gives once it plays: that of the member that
        would lead, with the others in its group.

        :param source_channels: Channel count of the source, None for the most channels any
            source is pulled in.
        :param joining: Protocols that are to join the leader before it plays.
        """
        if session := self._active_session_protocol():
            return session.pull_channel_count(source_channels, joining)
        leader, _ = self._find_sync_leader()
        if leader is None:
            return None
        # the members a forming group keeps; one that is away is not in the list of the leader
        joinable = _can_group_with_once_playing(leader)
        protocol, members = self.mass.players.get_next_group_protocols(
            leader,
            [
                x
                for x in self._attr_group_members
                if x in joinable
                and (member := self.mass.players.get_player(x))
                and not _plays_own_input(member)
            ],
        )
        return (
            protocol.pull_channel_count(source_channels, [*members, *joining]) if protocol else None
        )

    @property
    def stops_on_pause(self) -> bool:
        """Return whether a pause would stop the leader, which can not resume what it plays."""
        session = self._active_session_protocol()
        if session is None:
            return False
        if session.stops_on_pause:
            return True
        # The group takes PAUSE from its leader, which can have it on another of its
        # protocols than the one the session plays on (an AirPlay speaker that leads a
        # Sendspin session through its bridge). The leader can not pause that session, so
        # its pause would end in a stop of the leader, which dissolves the group. The group
        # then pauses as one that can not pause: it holds its output and shows as paused.
        return (
            PlayerFeature.PAUSE in self.supported_features
            and PlayerFeature.PAUSE not in session.supported_features
        )

    @property
    def active_source(self) -> str | None:
        """Return the active source id of the current media (if any)."""
        # NOTE: Not using 'state' here as we need the 'raw' value provided by the sync leader player
        if not self.sync_leader or not (device := self.sync_leader.device_protocol):
            return None
        # deal with output protocols on the sync leader
        output_protocol_domain: str | None = None
        if (session := self._active_session_protocol()) is not device and session:
            output_protocol_domain = session.provider.domain
        # active source as reported by the player itself
        if (
            (active_source := device.active_source)
            # try to catch cases where player reports an active source
            # that is actually from an active output protocol (e.g. AirPlay)
            and active_source.lower() != output_protocol_domain
            and not (
                # try to handle sendspin bridge where the player itself
                # is reporting the bridged protocol as active source
                # we need to ignore that
                output_protocol_domain == "sendspin"
                and (active_source.lower() in ("airplay", "cast", "chromecast", "network"))
            )
        ):
            return active_source
        return None

    @property
    def trusts_reported_source(self) -> bool:
        """Return whether an input the sync leader plays counts as a takeover of the group."""
        if not (leader := self.sync_leader) or not (device := leader.device_protocol):
            return False
        # next to another output the report of the device can be stale, and an input that is
        # passive or can play is not selected again by a resume, such as after an announcement
        return (
            device.trusts_reported_source
            and self._active_session_protocol() is device
            and any(
                x.is_input and not x.passive and not x.can_play_pause
                for x in device.source_list
                if x.id == device.active_source
            )
        )

    @property
    def source_list(self) -> list[PlayerSource]:
        """
        Return list of available (native) sources for this player.

        These are the sources of the sync leader's device, whose inputs belong to the leader.
        While the group is not formed, that is the member that would lead it.
        """
        # NOTE: Not using 'state' here as we need the 'raw' value provided by the sync leader player
        if (leader := self._input_leader()) and (device := leader.device_protocol):
            return [
                replace(source, owner_player_id=leader.player_id)
                if source.is_input and source.owner_player_id is None
                else source
                for source in device.source_list
            ]
        return []

    @property
    def can_group_with(self) -> set[str]:
        """Return the id's of players this player can group with."""
        if not self.is_dynamic:
            # in case of static members,
            # we can only group with the players defined in the config, so we return those directly
            return set(self._attr_static_group_members)
        # Aggregate can_group_with from ALL current group members (not just the leader).
        # A sync group can accommodate protocol switches, so a player compatible with
        # ANY current member is a valid candidate to join.
        member_ids = self._attr_group_members if self._attr_group_members else []
        # current members bypass the allow-list filter (filter constrains joiners only)
        current_members = set(member_ids)
        can_group_with: set[str] = set()
        for member_id in member_ids:
            member_player = self.mass.players.get_player(member_id)
            if not member_player or not _is_online(member_player):
                continue
            member_can_group_with = self._can_group_with_in_group(member_player)
            if not member_can_group_with and member_player.synced_to:
                # slaved: its compatibility list is empty for now, it can tell us nothing
                continue
            can_group_with.add(member_player.player_id)
            can_group_with.update(member_can_group_with)
        if can_group_with:
            return {
                pid
                for pid in can_group_with
                if pid in current_members or self._is_member_allowed(pid)
            }
        # Without any member that can report its compatibility (empty group, all members
        # offline or all of them still slaved), offer any compatible player.
        # Actual compatibility is validated when adding members
        group_player_id = self.player.player_id if self.player else None
        can_group_with = set()
        for player in self.mass.players.iter_players(return_unavailable=False):
            if not _is_online(player) or player.type == PlayerType.GROUP:
                # let's avoid showing group players as options to group with
                continue
            if PlayerFeature.SET_MEMBERS not in player.supported_features:
                continue
            if (active_group := player.active_group) and active_group != group_player_id:
                # captured by another group player. A (possibly stale) claim by this group
                # itself is fine: a former member keeps reporting it for a few seconds
                # after the group dissolved.
                continue
            if not _is_group_capable(player):
                continue
            can_group_with.add(player.player_id)
        return {pid for pid in can_group_with if self._is_member_allowed(pid)}

    @property
    def group_members(self) -> list[str]:
        """Return the live or configured members of this sync group."""
        if sync_leader := self.sync_leader:
            # Use the leader's final group_members here so protocol-specific ids get correctly
            # translated. An active leader with no live children is still the sole
            # member; configured members must not be presented as live in that state.
            return sync_leader.group_members or [sync_leader.player_id]
        # While dormant, retain the configured list so saved groups remain visible
        # and can be formed again on the next playback start.
        return self._attr_group_members

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the given player (if any)."""
        # keep saved player ids so the UI can render a user friendly name
        # prevents the bug where only the player ids show up during playback
        saved_ids = {
            *cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []) or []),
            *cast("list[str]", self.config.get_value(CONF_ALLOWED_MEMBERS, []) or []),
        }
        possible_players = sorted(
            [
                ConfigValueOption(x.player_id, title=x.name)
                for x in self.mass.players.all_players(True, False)
                if x.type != PlayerType.GROUP
                and (
                    x.player_id in saved_ids
                    or (PlayerFeature.SET_MEMBERS in x.supported_features and _is_group_capable(x))
                )
            ],
            key=lambda x: x.title or "",
        )
        entries: list[ConfigEntry] = [
            # syncgroup specific entries
            CONF_ENTRY_SGP_NOTE,
            ConfigEntry(
                key=CONF_GROUP_MEMBERS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                default_value=[],
                required=False,  # needed for dynamic members (which allows empty members list)
                options=possible_players,
            ),
            ConfigEntry(
                key=CONF_DYNAMIC_GROUP_MEMBERS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
            ),
            ConfigEntry(
                key=CONF_ALLOWED_MEMBERS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                default_value=[],
                required=False,
                options=possible_players,
                depends_on=CONF_DYNAMIC_GROUP_MEMBERS,
                advanced=True,
            ),
        ]
        return entries

    @asynccontextmanager
    async def prepare_play_media(self) -> AsyncIterator[None]:
        """Keep fake-power formation's takeover transaction scoped to playback."""
        self._preparing_play_media = True
        try:
            yield
        finally:
            self._preparing_play_media = False
            if self._pending_content_takeover is not None:
                owner, token = self._pending_content_takeover
                self._pending_content_takeover = None
                await owner.on_group_content_takeover_aborted(token)

    async def power(self, powered: bool) -> None:
        """
        Handle POWER command to group player.

        Only called when the user has assigned a power control (native or fake)
        to the group. Powering ON pre-forms the group so its members are
        captured immediately (matching the legacy behaviour for users who opt
        in). Powering OFF stops any playback and dissolves the group.

        :param powered: True to power on (form/capture), False to power off (dissolve).
        """
        # always cancel pending lifecycle tasks on explicit power transitions
        self._cancel_idle_grace_timer()

        if not powered and self._pending_content_takeover is not None:
            owner, token = self._pending_content_takeover
            self._pending_content_takeover = None
            await owner.on_group_content_takeover_aborted(token)
        if not powered and self.playback_state in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        ):
            # stop directly via the leader to avoid re-entering our own stop()
            # logic (which would dissolve before we re-dissolve below).
            if sync_leader := self.sync_leader:
                await self.mass.players._handle_cmd_stop(sync_leader.player_id)

        if powered:
            # apply the configured preset members on power-on so unjoins
            # during a powered session stick until the next power cycle
            preset_members = cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []))
            self._attr_group_members = [
                *preset_members,
                *[x for x in self._attr_group_members if x not in preset_members],
            ]
            takeover = await self._form_syncgroup(new_content=self._preparing_play_media)
            if takeover is not None:
                self._pending_content_takeover = takeover
        else:
            # dissolve syncgroup when powering off
            await self._dissolve_syncgroup()

        if self._attr_powered != powered:
            self._attr_powered = powered
            self._update_attributes()
            self.update_state()

    async def stop(self) -> None:
        """
        Send STOP command to given player.

        An explicit stop on the group dissolves the syncgroup immediately so the
        members are released back to individual control. The idle grace timer is
        intentionally only used when the queue ends naturally (playback_state
        transitions to IDLE without a stop command). Users who want the group
        to stay formed across stops can assign Fake power control and use that
        to pin the group as 'active'.
        """
        self._cancel_idle_grace_timer()
        # an explicit stop also voids any pending debounced re-form and the
        # startup marker — the user asked for silence
        self._cancel_reform_timer()
        self._playback_start_at = float("-inf")
        self._attr_current_media = None
        if sync_leader := self.sync_leader:
            # Use internal handler to target the sync leader directly,
            # bypassing group/sync redirect that would loop back to this player.
            await self.mass.players._handle_cmd_stop(sync_leader.player_id)
        # Skip the dissolve when the user has explicitly powered the group on
        # via Fake power control — they expect the group to stay 'active' until
        # they power it off, even after a stop.
        if self._attr_powered is True:
            return
        await self._dissolve_syncgroup()

    async def hold(self) -> None:
        """
        Silence the group while what it plays is paused, keeping its members together.

        A play_media plays on with the same members.
        """
        if session := self._active_session_protocol():
            await session.hold()

    async def play(self) -> None:
        """Send PLAY (unpause) command to given player."""
        # a source the leader plays itself is resumed on the leader, not streamed by us
        if (leader := self.sync_leader) and any(
            source.id == self.active_source for source in self.source_list
        ):
            await self.mass.players._handle_cmd_play(leader.player_id)
            return
        # The controller has already powered us on, but the group may not be
        # formed (e.g. after _dissolve_and_reform left us powered with no leader).
        # _form_syncgroup is idempotent so calling it here is cheap when already formed.
        await self._form_syncgroup()
        # Hold the group's playback lock until the leader actually reports playing
        # so a concurrent (un)group command can't race the in-flight start — which
        # would otherwise leave a player streaming outside the group.
        async with self._await_leader_playback():
            await self.mass.players.cmd_resume(
                self._group_player.player_id, self._attr_active_source, self._attr_current_media
            )

    async def poll(self) -> None:
        """Poll player for state updates."""
        self._update_attributes()
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on given player."""
        previous_media = self._attr_current_media
        new_content = previous_media is None or (
            previous_media.uri,
            previous_media.source_id,
            previous_media.queue_item_id,
        ) != (media.uri, media.source_id, media.queue_item_id)
        self._attr_current_media = media
        self._attr_active_source = media.source_id or None
        # The controller has already powered us on, but the group may not be
        # formed (e.g. after _dissolve_and_reform left us powered with no leader).
        # _form_syncgroup is idempotent so calling it here is cheap when already formed.
        takeover = self._pending_content_takeover
        self._pending_content_takeover = None
        playback_started = False
        try:
            if takeover is None:
                takeover = await self._form_syncgroup(new_content=new_content)
            if sync_leader := self.sync_leader:
                # Use internal handler to target the sync leader directly,
                # bypassing group/sync redirect that would loop back to this player.
                # Hold the group's playback lock until the leader confirms playback
                # (see play()) so a concurrent (un)group command can't race the start.
                async with (
                    self.mass.players.get_player_lock(
                        sync_leader.player_id, PlayerLockPurpose.PLAYBACK
                    ),
                    self._await_leader_playback(),
                ):
                    await self.mass.players._handle_play_media(sync_leader.player_id, media)
                playback_started = True
            else:
                raise RuntimeError(
                    "An empty group cannot play media, consider adding members first"
                )
        finally:
            if takeover is not None:
                takeover_owner, takeover_token = takeover
                if playback_started:
                    await takeover_owner.on_group_content_takeover_finished(takeover_token)
                else:
                    await takeover_owner.on_group_content_takeover_aborted(takeover_token)

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of a next media item on the player."""
        if sync_leader := self.sync_leader:
            if PlayerFeature.ENQUEUE not in sync_leader.supported_features:
                # this may happen in race conditions where we just switched sync leaders
                # and the new leader doesn't support enqueueing next media.
                return
            # the leader is commanded from under the group's lock, like play_media does,
            # so leader-scoped work such as a member re-join cannot interleave with it.
            # A busy leader drops the handover, like the handover's own lock does
            async with self.mass.players.get_player_lock(
                sync_leader.player_id, PlayerLockPurpose.PLAYBACK
            ):
                if self.sync_leader is not sync_leader:
                    # the group was re-led while we waited: the new leader gets its own
                    # handover from the queue, this one is for a leader that is gone
                    return
                # Use internal handler to bypass group redirect logic and avoid infinite loop
                await self.mass.players._handle_enqueue_next_media(sync_leader.player_id, media)

    async def pause(self) -> None:
        """Send PAUSE command to given player."""
        await self.mass.players._handle_cmd_pause(self._require_sync_leader().player_id)

    async def seek(self, position: int) -> None:
        """
        Send SEEK command to given player.

        :param position: The position to seek to, in seconds.
        """
        await self._require_leader_protocol().seek(position)

    async def next_track(self) -> None:
        """Send NEXT_TRACK command to given player."""
        await self._require_leader_protocol().next_track()

    async def previous_track(self) -> None:
        """Send PREVIOUS_TRACK command to given player."""
        await self._require_leader_protocol().previous_track()

    async def set_shuffle(self, shuffle_enabled: bool) -> None:
        """
        Send SET SHUFFLE command to given player.

        :param shuffle_enabled: Whether the source should play its content shuffled.
        """
        await self._require_leader_protocol().set_shuffle(shuffle_enabled)

    async def set_repeat(self, repeat_mode: RepeatMode) -> None:
        """
        Send SET REPEAT command to given player.

        :param repeat_mode: The repeat mode the source should apply.
        """
        await self._require_leader_protocol().set_repeat(repeat_mode)

    @asynccontextmanager
    async def prepare_select_source(self, source: str) -> AsyncIterator[None]:
        """
        Keep offering the inputs of the same member while other members power on.

        :param source: The source(id) that is about to be selected.
        """
        if not any(x.id == source for x in self.source_list):
            yield
            return
        self._selected_input_leader = self._input_leader()
        try:
            yield
        finally:
            self._selected_input_leader = None

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT SOURCE command on the group.

        The sources of the group are those of its sync leader, which switches to the source.
        A group that is not formed yet is formed first.

        :param source: The source(id) to select, as defined in the source_list.
        """
        if self.sync_leader is None:
            await self._form_syncgroup()
        sync_leader = self._require_sync_leader()
        try:
            # Use internal handler to target the sync leader directly,
            # bypassing group/sync redirect that would loop back to this player.
            async with self.mass.players.get_player_lock(
                sync_leader.player_id, PlayerLockPurpose.PLAYBACK
            ):
                await self.mass.players._handle_select_source(sync_leader.player_id, source)
        finally:
            self._schedule_idle_grace_unless_playing()

    async def set_members(  # noqa: C901, PLR0912, PLR0915
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        :param player_ids_to_add: Ids of the players to add to the group.
        :param player_ids_to_remove: Ids of the players to remove from the group.
        """
        if not self.is_dynamic:
            raise UnsupportedFeaturedException(
                f"Group {self.display_name} does not allow dynamically adding/removing members!",
                translation_key="not_dynamic",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )
        sync_leader = self.sync_leader or self._select_sync_leader(new_members=player_ids_to_add)
        # A start that was just issued to the leader may not be reflected in the
        # (transient) device state yet, so treat the startup window as playing —
        # otherwise a (un)group command racing an in-flight start misreads the
        # group as idle and skips the resume. An explicit pause always wins:
        # PAUSED is deliberate user intent, never startup noise.
        was_playing = self.playback_state == PlaybackState.PLAYING or (
            self.playback_state != PlaybackState.PAUSED and self._playback_recently_started
        )

        # the requested members are staged, and recorded only once the leader's lock is
        # held: a change that cannot get it leaves the group as it was
        members = self._attr_group_members.copy()
        # handle additions
        final_players_to_add: list[str] = []
        can_group_with = self._can_group_with_in_group(sync_leader) if sync_leader else set()
        # A leader that still reports being slaved has no compatibility list yet (it is
        # empty while synced), so it can't tell us anything about the other joiners.
        # Accept them here and let the form drop the incompatible ones again once the
        # leader has settled and can be asked.
        leader_settling = bool(sync_leader and not can_group_with and sync_leader.synced_to)
        group_player_id = self._group_player.player_id
        for member_id in player_ids_to_add or []:
            if member_id == group_player_id:
                continue  # can not add self as member
            if not self._is_member_allowed(member_id):
                self.logger.warning(
                    "Player %s is not allowed to join group %s by the configured player filters, "
                    "skipping adding it as a member to the group",
                    member_id,
                    self.display_name,
                )
                continue
            member = self.mass.players.get_player(member_id)
            if member is None or not _is_online(member):
                continue
            if not sync_leader:
                # no leader yet (e.g. empty group) - just register the member
                # the leader and protocol selection happen on the next form/play
                if member_id not in members:
                    members.append(member_id)
                continue
            if (
                member_id != sync_leader.player_id
                and not leader_settling
                and member_id not in can_group_with
            ):
                # incompatible with the current leader's protocols - do NOT register
                # the member or it would sit in _attr_group_members, reported as part
                # of the group, without ever actually being synced.
                self.logger.debug(
                    "Cannot add %s to group %s since it's "
                    "not compatible with the (current) sync leader",
                    member.name,
                    self.display_name,
                )
                continue
            if member_id not in members:
                members.append(member_id)
            if member_id != sync_leader.player_id:
                final_players_to_add.append(member_id)

        # a member that drops off the network only leaves the playback: it stays in the group
        # until it is back. The user takes it out with a command, which holds the group's lock
        dropped_off = [
            x
            for x in player_ids_to_remove or []
            if x in members
            and not self.mass.players.holds_player_lock(group_player_id)
            and (member := self.mass.players.get_player(x))
            and not member.available
        ]
        # handle removals
        final_players_to_remove: list[str] = []
        leader_removed = False
        for member_id in player_ids_to_remove or []:
            if member_id not in members:
                # Fallback for a member that was grouped to the sync leader
                # outside of MA (e.g. via the Sonos app): it isn't part of our
                # tracked member list but does show up in group_members via the
                # leader's live state. Forward its removal to the sync leader
                # instead of silently skipping it.
                if (
                    self.sync_leader
                    and member_id != self.sync_leader.player_id
                    and member_id in self.sync_leader.group_members
                ):
                    final_players_to_remove.append(member_id)
                continue
            if member_id in self._attr_static_group_members:
                # static members can not be removed from the group
                raise PlayerCommandFailed(
                    f"Cannot remove {member_id} from group {self.display_name} "
                    "since it's a static member!"
                )
            if self.sync_leader and member_id == self.sync_leader.player_id:
                leader_removed = True
                continue
            if member_id == group_player_id:
                raise PlayerCommandFailed(
                    f"Cannot remove {self.display_name} from itself as a member!",
                    translation_key="remove_self",
                    translation_owner=self.translation_owner,
                    translation_args=[self.display_name],
                )
            if member_id not in dropped_off:
                members.remove(member_id)
            final_players_to_remove.append(member_id)

        # the members a leader switch released, with the new leader and its session protocol
        released: tuple[list[str], Player, PlayerProtocol] | None = None
        if (leader := self.sync_leader) is None:
            self._attr_group_members = members
            if self._reform_task is not None:
                if self._attr_group_members:
                    # leaderless with a debounced re-form pending: membership just changed,
                    # so re-arm the window — the re-form picks up the final member list.
                    self._schedule_reform_timer()
                else:
                    # nothing left to re-form for: dropping the pending re-form also
                    # ends the group's claim on the session
                    self._cancel_reform_timer()
                    await self._stop_queue()
        else:
            # use _handle_set_members directly to avoid the redirect loop
            # (cmd_set_members redirects sync-leader targets back to this syncgroup)
            async with self.mass.players.get_player_lock(
                leader.player_id, PlayerLockPurpose.PLAYBACK
            ):
                self._attr_group_members = members
                current_leader: Player | None = self.sync_leader
                if current_leader is not leader:
                    # the group dissolved or picked another leader while we waited for
                    # this one's lock, so the member change no longer applies to it.
                    # A (re-)form syncs the recorded member list, which covers the
                    # additions but not the removal of a member that was grouped to
                    # the leader outside of MA.
                    self.logger.debug(
                        "Sync leader of group %s changed from %s to %s while waiting for its "
                        "lock; leaving the member change to the (re-)form",
                        self.display_name,
                        leader.name,
                        current_leader.name if current_leader else None,
                    )
                    if (
                        current_leader is None
                        and self._reform_task is not None
                        and self._attr_group_members
                    ):
                        # a re-form only runs while the group is leaderless
                        self._schedule_reform_timer()
                elif leader_removed and self._attr_group_members:
                    # we removed the current sync leader, but we still have members in the group
                    old_leader_id = leader.player_id
                    session_protocol = self._active_session_protocol()
                    supports_handoff = (
                        session_protocol is not None and session_protocol.can_hand_over_session
                    )

                    try:
                        if was_playing and supports_handoff:
                            # protocol supports dynamic leader switching: try to remove
                            # only the departing leader and keep remaining members playing.
                            # _dynamic_leader_switch will fall back to dissolve+reform
                            # automatically if no remaining member is part of the live
                            # session (e.g. only freshly-added players are left).
                            released = await self._dynamic_leader_switch(
                                old_leader_id, final_players_to_remove
                            )
                        else:
                            # protocol doesn't support dynamic leader switching or not playing
                            await self._dissolve_and_reform(
                                old_leader_id, resume_playback=was_playing
                            )
                    finally:
                        if (
                            old_leader_id in dropped_off
                            and old_leader_id not in self._attr_group_members
                        ):
                            # it stays, behind the member that took over, if any
                            position = 0 if self.sync_leader is None else 1
                            self._attr_group_members.insert(position, old_leader_id)
                elif leader_removed or not self._attr_group_members:
                    # we removed the current sync leader, and we have no members left in the
                    # group or we just removed the last member from the group, so we dissolve
                    # the syncgroup. Use internal handler to stop the sync leader directly,
                    # bypassing group redirect that would loop back to this player.
                    await self._stop_and_dissolve(leader)
                    await self._stop_queue()
                else:
                    # just a regular member(s) added/removed action,
                    # we can simply update the syncgroup members on the sync leader.
                    # `active_protocol_domain` is derived from live state, so the
                    # group will naturally downshift once it re-forms if every
                    # remaining member can play on the leader's native protocol.
                    await self.mass.players._handle_set_members(
                        leader,
                        player_ids_to_add=final_players_to_add,
                        player_ids_to_remove=final_players_to_remove,
                    )
        if released is not None:
            # not under the old leader's lock, as a member may take a moment to be back
            await self._join_released_members(*released)
        # NOTE: If we weren't playing before, we don't need to do anything else,
        # since the syncing will be done once playback starts
        self.mass.players.trigger_player_update(group_player_id)

    def counts_in(self, player_id: str) -> bool:
        """
        Return whether a player belongs to the session of this group player.

        :param player_id: Id of the player.
        """
        return self.is_active_session and player_id in self._attr_group_members

    def lets_out_for_announcement(self, player_id: str) -> bool:
        """
        Return whether this group plays on without a member while that plays an announcement.

        It does for a member that follows its leader: the group keeps it, as a member that
        dropped off, and takes it back afterwards.

        :param player_id: Id of the member.
        """
        return (
            (leader := self.sync_leader) is not None
            and player_id != leader.player_id
            and player_id in leader.group_members
        )

    async def take_out_for_announcement(self, player_id: str) -> None:
        """
        Take a member off the sync leader, while the group plays on without it.

        :param player_id: Id of the member.
        """
        leader = self._require_sync_leader()
        async with self.mass.players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK):
            await self.mass.players._handle_set_members(leader, player_ids_to_remove=[player_id])

    async def take_back_after_announcement(self, player_id: str) -> None:
        """
        Add a member that was taken out for an announcement back to the sync leader.

        When this fails, the group takes the member back as any member that dropped off.

        :param player_id: Id of the member.
        """
        if (leader := self.sync_leader) is None or player_id in leader.group_members:
            return
        async with self.mass.players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK):
            await self.mass.players._handle_set_members(leader, player_ids_to_add=[player_id])

    def on_group_member_updated(
        self, member_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Handle callback when a group member of the group player is updated."""
        if member_player is self.sync_leader and ATTR_GROUP_MEMBERS in changed_values:
            self._take_joined_members(*changed_values[ATTR_GROUP_MEMBERS])
            self._note_left_members(*changed_values[ATTR_GROUP_MEMBERS])
        # A member can reconnect before we judge why it left the leader.
        if not _is_online(member_player):
            self._left_members.pop(member_player.player_id, None)
        self._update_attributes()
        super().on_group_member_updated(member_player, changed_values)
        if self.sync_leader is not None:
            self._schedule_rejoin_missing_members()

    async def on_session_leader_lost(self, leader: PlayerProtocol) -> bool:
        """
        Handle callback when the leader of the session of this group player lost its stream.

        Its player stays a member of the group.

        :param leader: The protocol that lost its stream.
        :return: Whether the session plays on, led by another member.
        """
        if (
            (sync_leader := self.sync_leader) is None
            or self._active_session_protocol() is not leader
            or not leader.can_hand_over_session
            or self.playback_state != PlaybackState.PLAYING
            or not await self._hand_over_lost_session(sync_leader, leader)
        ):
            return False
        # it plays nothing until it is back, so its volume is its own again
        self.mass.players.schedule_active_output_protocol_clear(sync_leader)
        return True

    async def on_session_moved(self, leader: PlayerProtocol, holder: PlayerProtocol) -> bool:
        """
        Handle callback when the leader of the session of this group player left it by itself.

        A dynamic group loses the player of that leader, and takes the player that holds
        the session as a member when it was none yet. A group with fixed members keeps the
        leader as a member, out of its playback until the group forms again, and only follows
        one of its members.

        :param leader: The protocol that led the session.
        :param holder: The protocol of the player that holds the session now.
        :return: Whether the group follows that player.
        """
        old_leader, new_leader = self.sync_leader, holder.player
        if (
            old_leader is None
            or new_leader is None
            or new_leader is old_leader
            or self._active_session_protocol() is not leader
        ):
            return False
        if new_leader.player_id not in self._attr_group_members:
            # it joined the leader outside Music Assistant, which this group did not see yet
            if not self.is_dynamic or not self._is_member_allowed(new_leader.player_id):
                return False
            self._attr_group_members.append(new_leader.player_id)
        self.logger.info(
            "Dynamic leader switch: %s left group %s by itself, remaining members keep "
            "playing, led by %s",
            old_leader.name,
            self.display_name,
            new_leader.name,
        )
        if not self.is_dynamic:
            self._kept_out_member_ids.add(old_leader.player_id)
        elif old_leader.player_id in self._attr_group_members:
            self._attr_group_members.remove(old_leader.player_id)
        domain = leader.provider.domain
        target = await self._lead_session(new_leader, domain)
        # the members the holder leads already; the leader that left is not one of them
        remaining_ids = self._session_member_ids(new_leader, domain, [old_leader.player_id])
        if remaining_ids and target is not None:
            await target.set_members(player_ids_to_add=remaining_ids)
        # it plays nothing anymore, so its own protocol is its output again
        self.mass.players.schedule_active_output_protocol_clear(old_leader)
        self._update_attributes()
        self.update_state()
        return True

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        self._cancel_idle_grace_timer()
        self._cancel_reform_timer()
        await super().on_detach()
        # the player is going away; make sure we don't leave the protocol-level
        # sync group standing with a now-nonexistent leader behind it.
        if self.sync_leader is not None:
            await self._dissolve_syncgroup()

    @property
    def active_protocol_domain(self) -> str | None:
        """
        Derive the active protocol domain for this sync group on the fly.

        Returns the domain of the protocol currently carrying the live stream
        session, EXCEPT when every remaining member can also play on the
        leader's native domain — in which case the group should downshift and
        this returns that native domain. Always computed from live state so it
        cannot drift from reality.

        Because of that downshift this is a hint for the next leader selection,
        not an address for the live session: use ``_active_session_protocol()``
        to reach the protocol that is carrying the stream right now.
        """
        session = self._active_session_protocol()
        if session is None or self.sync_leader is None:
            return None
        domain = session.provider.domain
        device = self.sync_leader.device_protocol
        native_domain = device.provider.domain if device else domain
        # Keep a non-native protocol "active" for leader-selection purposes unless
        # the whole group can be reached on the leader's native domain.
        if domain != native_domain and self._all_members_can_play_on_domain(native_domain):
            return native_domain
        return domain

    @property
    def _group_player(self) -> Player:
        """Return the player of this group, which it is attached to while it gets commands."""
        assert self.player is not None  # for type checking
        return self.player

    def _require_sync_leader(self) -> Player:
        """Return the sync leader, or raise when the group is not formed."""
        if not (leader := self.sync_leader):
            raise PlayerCommandFailed(f"{self.display_name} has no active sync leader")
        return leader

    def _require_leader_protocol(self) -> PlayerProtocol:
        """Return the protocol of the sync leader's device, or raise when the group is not formed."""
        if not (protocol := self._require_sync_leader().device_protocol):
            raise PlayerCommandFailed(f"{self.display_name} has no active sync leader")
        return protocol

    def _is_member_allowed(self, player_id: str) -> bool:
        """Return whether a player is allowed to join this group given the configured filter."""
        # preset members should always be allowed to re-join
        preset_members = cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []) or [])
        if player_id in preset_members:
            return True
        allowed_members = cast("list[str]", self.config.get_value(CONF_ALLOWED_MEMBERS, []) or [])
        return not allowed_members or player_id in allowed_members

    async def _form_syncgroup(  # noqa: PLR0915
        self, *, new_content: bool = False
    ) -> tuple[PlayerProtocol, object] | None:
        """
        Form syncgroup by syncing all (possible) members.

        :raises ResourceBusyError: When the leader stays busy; the group is then left as it was.
        :raises PlayerCommandFailed: When the leader refuses members; a group that was not
            formed yet is then dissolved again.
        """
        # select new sync leader if needed; pin the leader ref: a concurrent command (e.g. a
        # dissolve) may clear or replace self.sync_leader while we await below
        leader = self.sync_leader or self._selected_input_leader or self._select_sync_leader()
        if not leader:
            # we have no members in the group, so we can't form a syncgroup
            return None
        # the leader belongs to the group from the moment it is recorded, so its lock is
        # taken first: a command on the leader works out where it goes under that lock
        async with self.mass.players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK):
            if self.sync_leader not in (None, leader):
                # the group was re-led while we waited for this leader's lock
                return None
            # any in-flight grace or debounced re-form timer is moot now —
            # we're (re)forming the group
            self._cancel_idle_grace_timer()
            self._cancel_reform_timer()
            self.logger.debug(
                "Forming syncgroup %s, _attr_group_members=%s, sync_leader=%s",
                self.display_name,
                self._attr_group_members,
                leader.name,
            )
            leader_recorded = self.sync_leader is None
            if leader_recorded:
                # a new session takes back the members that left the last one by themselves
                self._left_members.clear()
                self._kept_out_member_ids.clear()
            previous_members = list(self._attr_group_members)
            self.sync_leader = leader

            # ensure the sync leader is first in the list
            self._attr_group_members = [
                leader.player_id,
                *[x for x in self._attr_group_members if x != leader.player_id],
            ]
            # If the leader still believes it's synced to a previous leader (e.g. we
            # just picked a new leader after dissolving the old session and the
            # protocol-level state hasn't propagated yet), wait for it to settle.
            # Without this, the subsequent play_media call hits the provider's
            # "I'm synced to another player" guard and gets rejected.
            if leader.synced_to is not None:
                self.logger.debug(
                    "Waiting for new leader %s to report synced_to=None before forming",
                    leader.name,
                )
                if not await self._wait_member_unsynced(leader.player_id):
                    # Leader is genuinely stuck — bail out before issuing play_media
                    # so we don't trigger the provider's "synced to another player"
                    # rejection. The caller (play / play_media) will surface this as
                    # a no-op form; the next user action can retry once the
                    # protocol layer has caught up.
                    self.logger.error(
                        "Aborting syncgroup form for %s: leader %s is stuck synced",
                        self.display_name,
                        leader.name,
                    )
                    self.sync_leader = None
                    return None
                if self.sync_leader is not leader:
                    # the group was dissolved or re-led while we waited —
                    # this form attempt is stale, abort
                    return None
            if leader_recorded:
                # whom it can group with follows what the other players report with a delay
                leader.refresh_state()
            # The leader is settled now, so its compatibility list is meaningful: drop the
            # members it can not play in sync with (e.g. one that joined while the leader
            # was still slaved and set_members had nothing to validate against). A leader
            # that still reports an empty list tells us nothing, so leave the members be.
            # The list only holds available players, so an offline member is missing from
            # it for that reason alone and stays in the group until it is back.
            if leader_can_group_with := _can_group_with_once_playing(leader):
                for member_id in list(self._attr_group_members):
                    if member_id == leader.player_id or member_id in leader_can_group_with:
                        continue
                    member = self.mass.players.get_player(member_id)
                    if member is None or not _is_online(member):
                        continue
                    self.logger.warning(
                        "Removing %s from group %s: it can not be grouped with %s",
                        member_id,
                        self.display_name,
                        leader.name,
                    )
                    self._attr_group_members.remove(member_id)
            handed_over = await self._take_over_from_other_groups()
            if self.sync_leader is not leader:
                # the group was dissolved or re-led while another group let go of its players
                return None
            # the leader may still list the players another group just took out of its session
            already_synced = set(leader.group_members) - handed_over
            # a member that plays an input of its own, such as a soundbar its TV, is left to
            # it: a dynamic group drops it as a member, a group with fixed members leaves it
            # out until it forms again
            on_input = {
                x
                for x in self._attr_group_members
                if x != leader.player_id
                and (member := self.mass.players.get_player(x))
                and _plays_own_input(member)
            }
            if self.is_dynamic:
                for member_id in on_input:
                    self.logger.info(
                        "Removing %s from group %s: it plays an input of its own",
                        member_id,
                        self.display_name,
                    )
                    self._attr_group_members.remove(member_id)
            else:
                self._kept_out_member_ids |= on_input
            members_to_sync = [
                x
                for x in self._attr_group_members
                if x != leader.player_id
                and x not in already_synced
                and x not in self._left_members
                and x not in self._kept_out_member_ids
            ]
            if members_to_sync:
                # If the sync leader is playing something independently, stop it first
                # to prevent protocol switching from trying to resume the previous playback
                # (we're about to start new playback on the syncgroup).
                # Wait for the leader to actually reach IDLE before adding members,
                # since some providers reject set_members while still playing.
                if leader.playback_state == PlaybackState.PLAYING:
                    async with self.mass.players.wait_for_player_update(
                        leader.player_id,
                        attribute_name="playback_state",
                        attribute_value=PlaybackState.IDLE,
                        timeout=5,
                    ):
                        await self.mass.players._handle_cmd_stop(leader.player_id)
                    if self.sync_leader is not leader:
                        # the group was dissolved or re-led while we waited —
                        # this form attempt is stale, abort
                        return None
                # use _handle_set_members directly to avoid the redirect loop
                # (cmd_set_members redirects sync-leader targets back to this syncgroup)
                try:
                    return await self.mass.players._handle_set_members(
                        leader, player_ids_to_add=members_to_sync, new_content=new_content
                    )
                except Exception:
                    if leader_recorded and self.sync_leader is leader:
                        # a leader that refuses members does not form the group: the ones it
                        # did take are released, and the next form selects a leader again
                        # from the members as they are then
                        self._attr_group_members = previous_members
                        await self._dissolve_syncgroup()
                    raise
            return None

    @asynccontextmanager
    async def _await_leader_playback(self) -> AsyncIterator[None]:
        """
        Wait for the sync leader to confirm playback for the command run in the body.

        Wrap the play/resume call that targets the leader in this context manager.
        The group's playback lock (held by the caller) then stays acquired until the
        leader actually reports playing, so a concurrent (un)group command cannot
        race a start that has not yet taken effect at the device. A no-op when there
        is no leader to wait on.
        """
        if (leader := self.sync_leader) is None:
            yield
            return
        # stamp the start: device state is unreliable while a start settles, so
        # group-command decisions treat this window as playing (see set_members)
        self._playback_start_at = time.monotonic()
        try:
            async with self.mass.players.wait_for_player_update(
                leader.player_id,
                attribute_name="playback_state",
                attribute_value=PlaybackState.PLAYING,
                timeout=PLAYBACK_START_TIMEOUT,
            ):
                yield
        finally:
            self._schedule_idle_grace_unless_playing()

    async def _dissolve_syncgroup(self, leader_to_stop: Player | None = None) -> None:
        """
        Dissolve the current syncgroup by ungrouping all members.

        :param leader_to_stop: The leader to stop once the members are ungrouped, if any.
        :raises ResourceBusyError: When the leader stays busy; the group then keeps its
            session as it was.
        """
        sync_leader = self.sync_leader
        # dissolve the temporary syncgroup from the player that holds the members:
        # ungrouping from a leader that no longer holds them is a no-op and would
        # leave the members grouped and streaming with no way back
        group_leader = self._protocol_group_leader(sync_leader) if sync_leader else None
        # the leader's lock comes before anything of the dissolve, so one that cannot get
        # it leaves the group with the session it can still dissolve later; a provider that
        # handed the members to another player has that one's lock taken as well
        async with (
            self.mass.players.get_player_lock(sync_leader.player_id, PlayerLockPurpose.PLAYBACK)
            if sync_leader
            else nullcontext(),
            self.mass.players.get_player_lock(group_leader.player_id, PlayerLockPurpose.PLAYBACK)
            if group_leader and group_leader is not sync_leader
            else nullcontext(),
        ):
            # a dissolve is happening now — any pending grace or re-form timer is no
            # longer needed (_dissolve_and_reform re-arms the re-form right after)
            # and the session whose start the marker tracked is gone
            self._cancel_idle_grace_timer()
            self._cancel_reform_timer()
            self._playback_start_at = float("-inf")
            if group_leader:
                sync_children = [
                    x for x in group_leader.group_members if x != group_leader.player_id
                ]
                if sync_children:
                    # a leader that dropped off the network can't ungroup its members; the
                    # provider (or a later form) releases them, so the dissolve carries on
                    try:
                        # wait for the leader's state to reflect the ungroup
                        # use _handle_set_members directly to avoid the redirect loop
                        # (cmd_set_members redirects sync-leader targets back to this syncgroup)
                        async with self.mass.players.wait_for_player_update(
                            group_leader.player_id,
                            attribute_name=ATTR_GROUP_MEMBERS,
                            # a state change holds the members as a tuple
                            attribute_value=(),
                            timeout=5,
                        ):
                            await self.mass.players._handle_set_members(
                                group_leader, player_ids_to_remove=sync_children
                            )
                    except Exception as err:  # noqa: BLE001 - the dissolve carries on either way
                        self.logger.log(
                            logging.WARNING if _is_online(group_leader) else logging.DEBUG,
                            "Could not ungroup the members of %s while dissolving group %s: %s",
                            group_leader.name,
                            self.display_name,
                            err,
                        )
                if group_leader is not sync_leader:
                    # our callers only ever stop the leader we track, so a provider-promoted
                    # one would keep streaming on its own once the members are released
                    await self._stop_departing_leader(group_leader, wait_for_update=False)
                    self.mass.players.schedule_active_output_protocol_clear(group_leader)
            if leader_to_stop:
                await self._stop_departing_leader(leader_to_stop)
            # the group sees its leader go idle, which schedules it again
            self._cancel_idle_grace_timer()
            # Clear the leader's active protocol once it stops playing; the controller's
            # clearing in _handle_cmd_stop is skipped for a still-grouped protocol player.
            if sync_leader:
                self.mass.players.schedule_active_output_protocol_clear(sync_leader)
            self.sync_leader = None
            self._update_attributes()
            self.update_state()
            # members derive active_group from our session; when the dissolve leaves our own
            # state unchanged (idle grace after the queue ended) no event would refresh them
            for member_id in self._attr_group_members:
                self.mass.players.trigger_player_update(member_id)

    def _release_session(self) -> None:
        """Forget the session of this group, leaving its players as they are."""
        self._cancel_idle_grace_timer()
        self._cancel_reform_timer()
        self._playback_start_at = float("-inf")
        self.sync_leader = None
        self._update_attributes()
        self.update_state()
        for member_id in self._attr_group_members:
            self.mass.players.trigger_player_update(member_id)

    async def _take_over_from_other_groups(self) -> set[str]:
        """Take this group's players from other sync groups whose leader it takes."""
        handed_over: set[str] = set()
        for group in self.provider.protocols:
            if (
                group is self
                or not isinstance(group, SyncGroupPlayer)
                or (other_leader := group.sync_leader) is None
                or other_leader.player_id not in self._attr_group_members
            ):
                continue
            taken = [x for x in group._attr_group_members if x in self._attr_group_members]
            others_play_on = any(
                x not in taken
                and (member := self.mass.players.get_player(x))
                and _is_online(member)
                for x in group._attr_group_members
            )
            if group.is_dynamic and others_play_on:
                # the players we leave it keep playing in that group, on a new leader
                self.logger.info(
                    "Taking %s from syncgroup %s into syncgroup %s, its other members play on",
                    taken,
                    group.display_name,
                    self.display_name,
                )
                try:
                    await group.set_members(player_ids_to_remove=taken)
                except Exception as err:  # noqa: BLE001 - it is released instead
                    self.logger.warning(
                        "Syncgroup %s could not hand over %s: %s", group.display_name, taken, err
                    )
                else:
                    handed_over.update(taken)
                    continue
            # its leader plays our session now: stopping or dissolving that group
            # would stop and ungroup this one
            self.logger.info(
                "Releasing syncgroup %s: its leader %s now plays in syncgroup %s",
                group.display_name,
                other_leader.name,
                self.display_name,
            )
            group._release_session()
        return handed_over

    def _select_sync_leader(
        self,
        new_members: list[str] | None = None,
        preferred_protocol_domain: str | None = None,
        preferred_member_ids: Collection[str] | None = None,
    ) -> Player | None:
        """
        Select a (new) sync leader, preferring session and protocol continuity.

        Among equally preferred members the first one leads, unless it is at rest and
        can group with none of the other members while a later one can.

        :param new_members: Optional list of newly added member ids to consider
            when no current/static members are available. They count as members
            the leader should be able to group with.
        :param preferred_protocol_domain: If provided, prefer members that
            support this protocol domain so playback keeps using the same
            protocol.
        :param preferred_member_ids: If provided, prefer members from this
            collection (e.g. the ones a live session already feeds). Outranks
            ``preferred_protocol_domain``.
        """
        if self.group_members and self.sync_leader and _is_online(self.sync_leader):
            # current leader is still available, no need to select a new one
            return self.sync_leader
        leader, reason = self._find_sync_leader(
            new_members, preferred_protocol_domain, preferred_member_ids
        )
        if leader:
            self.logger.debug(
                "Auto-selected %s as sync leader for group %s (%s)",
                leader.name,
                self.display_name,
                reason,
            )
        return leader

    def _input_leader(self) -> Player | None:
        """Return the member whose inputs the group offers: its leader, or the one to be."""
        if self.sync_leader or (selected := self._selected_input_leader) is None:
            return self.sync_leader or self._find_sync_leader()[0]
        # a member that is taken out of the group meanwhile takes its inputs with it
        return selected if selected.player_id in self._attr_group_members else None

    def _can_group_with_in_group(self, player: Player) -> set[str]:
        """Return the ids of the players a member, or the one that would lead, can group with."""
        if player is self.sync_leader:
            # a formed group hands new members to its leader, which takes only the ones in its
            # can_group_with, also while it plays a source of its own such as its TV input
            return player.can_group_with
        return _can_group_with_once_playing(player)

    def _find_sync_leader(
        self,
        new_members: list[str] | None = None,
        preferred_protocol_domain: str | None = None,
        preferred_member_ids: Collection[str] | None = None,
    ) -> tuple[Player | None, str]:
        """Return the member that would lead a new session, and why (see _select_sync_leader)."""
        # with selecting a new leader, we prioritize the static group members
        group_members = self.static_group_members or self.group_members or new_members or []
        # display, visualizer and lighting members can follow the group but never host it
        candidates = [
            member_player
            for member_id in group_members
            if (member_player := self.mass.players.get_player(member_id))
            and _is_online(member_player)
            and member_player.type in PLAYBACK_TARGET_TYPES
        ]
        # a member that plays an input of its own, such as a soundbar its TV, is left to it
        # while another one can lead
        if any(not _plays_own_input(x) for x in candidates):
            candidates = [x for x in candidates if not _plays_own_input(x)]
        preferred_ids = set(preferred_member_ids or ())
        member_ids = {*group_members, *(new_members or ())}

        def _can_lead(candidate: Player) -> bool:
            # the list forming the group goes by; it never holds the candidate itself
            return not member_ids.isdisjoint(_can_group_with_once_playing(candidate))

        # preference tiers, most specific first: a member that is already fed by the
        # live session can take it over without restarting playback, and one that
        # supports the active protocol at least keeps the session on that protocol
        for reason, matches in (
            (
                "takes part in the live session",
                [x for x in candidates if x.player_id in preferred_ids],
            ),
            (
                f"supports active protocol {preferred_protocol_domain}",
                [
                    x
                    for x in candidates
                    if preferred_protocol_domain
                    and self._member_supports_protocol_domain(x, preferred_protocol_domain)
                ],
            ),
            ("first available member", candidates),
        ):
            if not matches:
                continue
            leader = matches[0]
            # what a member can group with only shows in full while it is at rest: the
            # list is empty while it follows another player, and what it plays itself
            # can narrow it
            if (
                not leader.synced_to
                and leader.playback_state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                and not _can_lead(leader)
            ):
                # a member that leads players of its own is left to that
                leader = next(
                    (
                        x
                        for x in matches[1:]
                        if _can_lead(x) and not set(x.group_members) - {x.player_id}
                    ),
                    leader,
                )
            return leader, reason
        return None, "no available member"

    # -----------------------------------------------------------------------
    # Protocol awareness
    # -----------------------------------------------------------------------
    # A sync group can contain members from multiple protocol domains (e.g. a
    # Sonos that can play via either its native protocol or via AirPlay). The
    # group needs to:
    #   - track which protocol the live session is using (active_protocol_domain)
    #   - resolve which protocol actually owns the protocol-level session
    #     (_active_session_protocol) so leader/handoff bookkeeping is done on
    #     the right object
    #   - choose new leaders that keep protocol continuity
    #     (_member_supports_protocol_domain / _select_sync_leader)  # noqa: ERA001
    #   - downshift to the native protocol once every remaining member can play
    #     on it (_all_members_can_play_on_domain)
    #   - stay aligned with the protocol's own view of the group, both in member
    #     order (_align_members_with_session) and in who leads it
    #     (_protocol_group_leader, _session_holder)  # noqa: ERA001
    # The helpers below cover those needs. Composition decisions (which protocol
    # to use given the current member mix) intentionally live in the group:
    # individual protocol providers don't have visibility into the rest of the
    # group's members.

    def _to_player_ids(self, protocol_ids: list[str]) -> list[str]:
        """
        Translate the ids a protocol reports for its group to the ids of their players.

        An id that names no player passes through unchanged.

        :param protocol_ids: Ids of protocols (or players), as a protocol reports them.
        """
        result: list[str] = []
        for protocol_id in protocol_ids:
            player = self.mass.players.get_player_by_protocol(protocol_id)
            player_id = player.player_id if player else protocol_id
            if player_id not in result:
                result.append(player_id)
        return result

    def _member_supports_protocol_domain(self, player: Player, domain: str) -> bool:
        """
        Check if a player can be reached on the given protocol domain right now.

        :param player: The player to check.
        :param domain: The protocol domain string (e.g. "airplay", "sonos").
        """
        return domain in player.playback_domains

    def _all_members_can_play_on_domain(self, domain: str) -> bool:
        """
        Return True if every current member has a playback path on the given domain.

        Members that are unavailable or expose no playback path at all are
        ignored, so they never hold the group on a protocol.

        :param domain: The playback path domain to check (e.g. "airplay", "sonos").
        """
        for member_id in self._attr_group_members:
            member = self.mass.players.get_player(member_id)
            if member is None or not _is_online(member):
                continue
            paths = member.playback_domains
            if paths and domain not in paths:
                return False
        return True

    def _active_session_protocol(self) -> PlayerProtocol | None:
        """
        Return the protocol that owns the live sync session.

        That is the protocol of the sync leader's active output, else the protocol of
        its device. Returns ``None`` if there is no leader.
        """
        if not (leader := self.sync_leader):
            return None
        return leader.resolve_output_protocol() or leader.device_protocol

    def _align_members_with_session(self, session: PlayerProtocol | None) -> None:
        """
        Re-order the tracked members to match the live session's member order.

        Members that are not part of the live session keep their relative order at
        the end of the list.

        :param session: The protocol that owns the live sync session.
        """
        if session is None:
            return
        # the provider's own group_members, not the player's: the latter is
        # set-derived and loses the member order. Not live_session_members either:
        # that answers who is in the session, not in which order, and a provider may
        # derive it without preserving any.
        session_order = [
            x for x in self._to_player_ids(session.group_members) if x in self._attr_group_members
        ]
        if not session_order:
            return
        self._attr_group_members = [
            *session_order,
            *[x for x in self._attr_group_members if x not in session_order],
        ]

    def _protocol_group_leader(self, sync_leader: Player) -> Player:
        """
        Return the member that currently holds the protocol-level group.

        This is normally the sync leader itself, but a provider may have promoted a
        different member at the protocol level. Falls back to the sync leader when no
        member reports holding others.

        :param sync_leader: The sync leader tracked by this group.
        """
        if sync_leader.group_members:
            return sync_leader
        for member_id in self._attr_group_members:
            if member_id == sync_leader.player_id:
                continue
            member = self.mass.players.get_player(member_id)
            if member is None or not _is_online(member):
                continue
            # a leader always lists itself alongside its members; only adopt one that
            # holds members of this group, never a group formed outside of MA
            held = [x for x in member.group_members if x != member_id]
            if held and not set(held).isdisjoint(self._attr_group_members):
                self.logger.warning(
                    "Syncgroup %s tracks %s as leader but %s holds the group members",
                    self.display_name,
                    sync_leader.name,
                    member.name,
                )
                return member
        return sync_leader

    def _update_attributes(self) -> None:
        """Update dynamic attributes."""
        if self._session_changes_hands:
            # the member picked to lead the session reports for it once it does: the member
            # that holds it in the end can be another one
            return
        # NOTE on what reads the leader's final values vs its raw attributes below:
        # the current media and active source of a player that has
        # an ``active_group`` route through the active_group's state — so reading
        # ``sync_leader.current_media`` from inside the group would loop
        # back through our own state derivation (group → leader's state →
        # active_group=group → group). For those two we MUST use the leader's
        # raw attributes. ``playback_state`` / ``elapsed_time`` do not route via
        # active_group and are safe to read from the leader's final values; the leader
        # does show the pause of the group, which Player.set_fake_paused accounts for.
        if (sync_leader := self.sync_leader) is None:
            # no sync leader, reset playback-related attributes to default values
            self._attr_playback_state = PlaybackState.IDLE
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
            self._attr_current_media = None
            self._attr_active_source = None
            self._attr_poll_interval = 30
            return
        prev_state = self._attr_playback_state
        new_state = sync_leader.playback_state
        self._attr_playback_state = new_state
        self._attr_elapsed_time = sync_leader.elapsed_time
        self._attr_elapsed_time_last_updated = sync_leader.elapsed_time_last_updated
        # Don't use the leader's current_media here: active_group routes it back to this group.
        # Read raw media from the active session instead; the native leader may only
        # report its input (e.g. AirPlay), without the queue identity needed for updates.
        session = self._active_session_protocol()
        self._attr_current_media = session.current_media if session else None
        device = sync_leader.device_protocol
        self._attr_active_source = device.active_source if device else None
        self._attr_poll_interval = 1 if new_state == PlaybackState.PLAYING else 30
        # idle grace handling: schedule a debounced dissolve when the leader
        # naturally transitions from PLAYING/PAUSED to IDLE. The dissolve is
        # skipped if the user has pinned the group with Fake power control.
        if new_state == PlaybackState.IDLE and prev_state in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        ):
            if self._attr_powered is not True:
                self._schedule_idle_grace_timer()
        elif new_state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            # leader resumed playing, cancel any pending grace
            self._cancel_idle_grace_timer()

    async def _dissolve_and_reform(
        self,
        old_leader_id: str,
        leader_to_stop: Player | None = None,
        resume_playback: bool = True,
        preferred_protocol_domain: str | None = None,
    ) -> None:
        """
        Stop the current sync session, dissolve the syncgroup and schedule a re-form.

        Used when a seamless handoff isn't possible (e.g. the new leader is not
        part of the live session). The stop/dissolve happens immediately; the
        re-form (with resume) is debounced so cascaded unjoins coalesce into a
        single restart with the final member list.

        :param old_leader_id: The player_id of the departing leader.
        :param leader_to_stop: The player to stop. Defaults
            to ``self.sync_leader`` but callers should pass the old leader
            explicitly when ``self.sync_leader`` has already been cleared.
        :param resume_playback: If True, schedule the debounced re-form which
            restarts playback on the new leader. Pass False when the group was
            not actively playing (e.g. paused or idle).
        :param preferred_protocol_domain: Optional snapshot of the active
            protocol domain taken before the old leader was cleared, passed to
            :meth:`_select_sync_leader` so the new leader is chosen to keep the
            protocol session continuous where possible.
        """
        leader_to_stop = leader_to_stop or self.sync_leader
        if leader_to_stop:
            self.logger.info(
                "Dissolving syncgroup %s (leader %s) and re-forming with a new leader",
                self.display_name,
                leader_to_stop.name,
            )
            await self._stop_and_dissolve(leader_to_stop)
        else:
            await self._dissolve_syncgroup()
        if old_leader_id in self._attr_group_members:
            self._attr_group_members.remove(old_leader_id)
        if resume_playback and self._attr_group_members:
            self._reform_protocol_domain = preferred_protocol_domain
            self._schedule_reform_timer()
        elif not self._attr_group_members:
            await self._stop_queue()

    async def _stop_and_dissolve(self, leader: Player) -> None:
        """
        Stop a leader that leaves the group, and dissolve the group.

        :param leader: The leader to stop.
        """
        # A Sonos speaker that gets a group command while its AirPlay stream ends answers none
        # for some 40 seconds, so members it holds outside that stream are ungrouped first.
        # A session that plays on the protocol that holds the members stops first: some
        # providers refuse a group change while they play.
        if self._members_outside_session(leader):
            await self._dissolve_syncgroup(leader_to_stop=leader)
            return
        await self._stop_departing_leader(leader)
        await self._dissolve_syncgroup()

    async def _stop_queue(self) -> None:
        """Stop the queue of the group, once the group is dissolved without a member to play on."""
        # Stopping the devices leaves the session of the queue open, which keeps loading audio
        # (a track ahead, too). With the group dissolved, this stop reaches no device anymore.
        await self.mass.players._stop_player_or_its_queue(self._group_player)

    def _members_outside_session(self, leader: Player) -> list[str]:
        """
        Return the members a leader holds on another protocol than the one it plays on.

        :param leader: The leader.
        """
        session = leader.resolve_output_protocol() or leader.device_protocol
        session_members = self._to_player_ids(session.group_members) if session else []
        return [
            member_id
            for member_id in leader.group_members
            if member_id != leader.player_id and member_id not in session_members
        ]

    async def _stop_departing_leader(self, leader: Player, *, wait_for_update: bool = True) -> None:
        """
        Stop a leader that leaves the group, without raising when it can't be stopped.

        :param leader: The leader to stop.
        :param wait_for_update: Wait (up to 5 seconds) for the leader's state to reflect the stop.
        """
        # the leader leaves the group either way, so one that dropped off the network
        # (or fails to stop) must not abort the dissolve that follows
        try:
            # a silent leader, such as one held for a pause, reports nothing new on the stop
            output = leader.resolve_output_protocol() or leader.device_protocol
            if wait_for_update and output and output.playback_state != PlaybackState.IDLE:
                async with self.mass.players.wait_for_player_update(leader.player_id, timeout=5):
                    await self.mass.players._handle_cmd_stop(leader.player_id)
            else:
                await self.mass.players._handle_cmd_stop(leader.player_id)
        except Exception as err:  # noqa: BLE001 - the dissolve carries on either way
            self.logger.log(
                logging.WARNING if _is_online(leader) else logging.DEBUG,
                "Could not stop departing leader %s of group %s: %s",
                leader.name,
                self.display_name,
                err,
            )

    async def _wait_member_unsynced(
        self, member_id: str, timeout: float = 5.0, release_timeout: float = 2.0
    ) -> bool:
        """
        Wait until the given member reports as unsynced (synced_to is None).

        Returns ``True`` when the member is verified unsynced (downstream flows
        like leader selection / play_media on the leader are safe to proceed),
        or ``False`` when the player is genuinely stuck (the caller should
        abort rather than issue a play_media that will be rejected by the
        provider's "I'm synced to another player" guard). An unregistered or
        unavailable member also counts as unsynced since the form leaves it out.

        :param member_id: The player to wait on.
        :param timeout: Seconds to wait for the first state propagation.
        :param release_timeout: Seconds to wait once it was released from its stale parent.
        """
        member = self.mass.players.get_player(member_id)
        if member is None or not _is_online(member):
            # a member that is gone can neither report the unsync nor be released
            return True
        async with self.mass.players.wait_for_player_update(
            member_id,
            attribute_name="synced_to",
            attribute_value=None,
            timeout=timeout,
        ):
            pass
        member = self.mass.players.get_player(member_id)
        if member is None or member.synced_to is None:
            return True
        # The provider didn't propagate within the timeout. Kick the member from
        # its stale parent (or from its own side when that parent is gone or offline),
        # then wait again.
        # This rescues the common "Sonos UPnP event lag" case.
        # NOTE: not the public cmd_ungroup - it re-enters this syncgroup's set_members.
        self.logger.warning(
            "Player %s still reports synced_to=%s after %ss; "
            "releasing it from its stale parent and re-waiting",
            member.name,
            member.synced_to,
            timeout,
        )
        parent_lock = (
            self.mass.players.get_player_lock(stale_parent.player_id, PlayerLockPurpose.PLAYBACK)
            if (stale_parent_id := member.synced_to)
            and (stale_parent := self.mass.players.get_player(stale_parent_id))
            else nullcontext()
        )
        async with self.mass.players.wait_for_player_update(
            member_id,
            attribute_name="synced_to",
            attribute_value=None,
            timeout=release_timeout,
        ):
            try:
                async with parent_lock:
                    await self.mass.players._detach_member(member)
            except Exception as err:  # noqa: BLE001 - a busy parent can still let it go later
                self.logger.debug(
                    "stale-parent removal recovery for %s raised: %s", member.name, err
                )
        member = self.mass.players.get_player(member_id)
        if member is None or member.synced_to is None:
            return True
        self.logger.error(
            "Player %s is stuck synced_to=%s; aborting dissolve+reform path",
            member.name,
            member.synced_to,
        )
        return False

    async def _dynamic_leader_switch(
        self, old_leader_id: str, leaving_ids: list[str] | None = None
    ) -> tuple[list[str], Player, PlayerProtocol] | None:
        """
        Switch the sync leader without tearing down the stream session.

        Used when the protocol of the live session can hand it over (see
        `PlayerProtocol.can_hand_over_session`). The old leader is removed from the live
        session and the remaining members keep playing uninterrupted on a newly selected leader.
        Members it holds outside that session are released, for the caller to let them join
        the session (see `_join_released_members`).

        If no remaining member takes part in the live session (e.g. only
        freshly-added players are left), a seamless handoff isn't possible. In
        that case we fall back to dissolve + reform, accepting a brief audio gap.

        :param old_leader_id: The player_id of the leader being removed.
        :param leaving_ids: The player ids of other members that leave the group along with it.
        :return: The ids of the released members, the new leader and its protocol in the
            session; None when no member was released or the session was not handed over.
        """
        old_leader = self.sync_leader
        assert old_leader is not None

        self.logger.info(
            "Dynamic leader switch: removing %s from group %s, remaining members keep playing",
            old_leader.name,
            self.display_name,
        )
        if leaving_ids:
            # the handoff below only takes the old leader itself out of the session
            await self.mass.players._handle_set_members(
                old_leader, player_ids_to_remove=leaving_ids
            )

        # Snapshot the currently active protocol and session before clearing
        # the leader — we need both for new-leader selection and for the
        # handoff-eligibility check.
        preferred_domain = self.active_protocol_domain
        session = self._active_session_protocol()
        # The domain the live session actually runs on. It differs from
        # `preferred_domain` once the group is due to downshift to native, and
        # a seamless handoff must stay on the protocol carrying the stream.
        session_domain = session.provider.domain if session else None
        # The members the session feeds right now: only a member from this set can take
        # it over without a restart. Tracked membership is not enough — a member can be
        # dropped from the session (or never make it in) while still being listed.
        live_member_ids = self._to_player_ids(session.live_session_members) if session else []

        # The members the old leader holds outside the session are released before its stream
        # ends (see _stop_and_dissolve). Without a member to take the session over, the dissolve
        # below does so.
        outside_ids: list[str] = []
        if (
            session is not None
            and _is_online(old_leader)
            and any(x != old_leader_id and x in live_member_ids for x in self._attr_group_members)
            and (outside_ids := self._members_outside_session(old_leader))
        ):
            await self._release_members(old_leader, outside_ids)
            # that can take a while, so the session may have dropped members by now
            live_member_ids = self._to_player_ids(session.live_session_members)

        # Remove the old leader from our group members list
        if old_leader_id in self._attr_group_members:
            self._attr_group_members.remove(old_leader_id)

        # A provider may hand the live session to its own first remaining member, so our
        # member order has to match the session's before we pick from it — otherwise we
        # end up tracking a different leader than the one that inherits the session.
        self._align_members_with_session(session)

        # Pick a new leader, preferring one that is already fed by the live session
        # so the session continuation is seamless.
        self.sync_leader = None
        new_leader = self._select_sync_leader(
            preferred_protocol_domain=session_domain,
            preferred_member_ids=live_member_ids,
        )

        if not new_leader:
            # No remaining members to take over — stop the old leader's
            # session and dissolve the group entirely. Restore sync_leader
            # so _dissolve_syncgroup can properly ungroup protocol members.
            self.sync_leader = old_leader
            self.logger.info(
                "No remaining members for group %s after removing %s, stopping",
                self.display_name,
                old_leader.name,
            )
            await self._stop_and_dissolve(old_leader)
            await self._stop_queue()
            return None

        # A seamless handoff requires the new leader to already be a sync_client of
        # the live session. Selection prefers such a member, so reaching this means
        # no remaining member has a stream to inherit: fall back to dissolve + reform.
        if new_leader.player_id not in live_member_ids:
            self.logger.info(
                "New leader %s is not in the live session; dissolving and re-forming syncgroup %s",
                new_leader.name,
                self.display_name,
            )
            # Restore sync_leader so _dissolve_and_reform -> _dissolve_syncgroup
            # can properly ungroup protocol-level members. Forward the protocol
            # hint so the new form keeps protocol continuity when possible.
            self.sync_leader = old_leader
            await self._dissolve_and_reform(
                old_leader_id,
                leader_to_stop=old_leader,
                preferred_protocol_domain=preferred_domain,
            )
            return None

        self._session_changes_hands = True
        try:
            new_leader, new_target = await self._move_session(
                session, old_leader, new_leader, session_domain, outside_ids
            )
        finally:
            self._session_changes_hands = False

        self._update_attributes()
        self.update_state()

        # 3. The members the old leader released join the session that plays on, by the caller.
        if outside_ids and new_target is not None:
            return outside_ids, new_leader, new_target
        return None

    async def _move_session(
        self,
        session: PlayerProtocol | None,
        old_leader: Player,
        new_leader: Player,
        session_domain: str | None,
        outside_ids: list[str],
    ) -> tuple[Player, PlayerProtocol | None]:
        """
        Let the leader step out of the live session, which a member leads from then on.

        :param session: The protocol that owns the live session.
        :param old_leader: The leader that steps out.
        :param new_leader: The member picked to lead it.
        :param session_domain: The protocol domain of the session.
        :param outside_ids: Player ids of the members that are not in the session.
        :return: The member that leads the session, and its protocol in the session, if any.
        """
        # the output the member has that is picked, which it keeps unless it leads the session
        picked_output = new_leader.active_output_protocol
        new_target = await self._lead_session(new_leader, session_domain)
        self.logger.info(
            "Dynamic leader switch complete: %s is now leader of group %s",
            new_leader.name,
            self.display_name,
        )

        # Hand off at the protocol level. We already know:
        # - the old session protocol (the protocol that owns the live session)
        # - the domain that session runs on
        # - the new leader (a player whose protocol is in the session)
        # So we can talk to the protocols directly and skip the controller's
        # protocol-translation overhead in cmd_set_members.
        remaining_protocol_ids = self._session_member_ids(new_leader, session_domain, outside_ids)

        # 1. Old leader's session protocol steps out of the session.
        # Direct call (the controller's cmd_set_members would interpret this
        # self-removal as "dissolve the entire group"). The provider's set_members
        # keeps the live session running for the members that stay behind and releases
        # them, so they are briefly without a leader until step 2 picks them back up.
        if session is not None:
            await session.set_members(player_ids_to_remove=[session.protocol_id])
            # it plays nothing anymore, so its own protocol is its output again
            self.mass.players.schedule_active_output_protocol_clear(old_leader)
            # a provider may hand its session to a member of its own choice
            holder = self._session_holder(new_leader, session_domain)
            if holder is not new_leader:
                self.logger.info(
                    "%s holds the session of group %s, so it leads the group instead of %s",
                    holder.name,
                    self.display_name,
                    new_leader.name,
                )
                # the member that was picked follows the session as it did before
                new_leader.set_active_output_protocol(picked_output)
                new_leader = holder
                new_target = await self._lead_session(holder, session_domain)
                remaining_protocol_ids = self._session_member_ids(
                    holder, session_domain, outside_ids
                )

        # 2. New leader's protocol takes over ownership tracking of the
        # remaining members. The members are already in the live session at the
        # protocol level (sync_clients), this just transfers the bookkeeping so
        # the new leader's protocol reports them as its group members.
        if remaining_protocol_ids and new_target is not None:
            await new_target.set_members(player_ids_to_add=remaining_protocol_ids)
        return new_leader, new_target

    async def _release_members(self, leader: Player, member_ids: list[str]) -> None:
        """
        Let a leader release members and wait for their report, without raising when it can't.

        :param leader: The leader.
        :param member_ids: The player ids of the members to release.
        """

        async def _wait_released(member_id: str) -> None:
            async with self.mass.players.wait_for_player_update(
                member_id, attribute_name="synced_to", attribute_value=None, timeout=5
            ):
                pass

        try:
            await self.mass.players._handle_set_members(leader, player_ids_to_remove=member_ids)
            await asyncio.gather(*(_wait_released(member_id) for member_id in member_ids))
        except Exception as err:  # noqa: BLE001 - the handover carries on either way
            self.logger.warning(
                "Could not release %s from departing leader %s of group %s: %s",
                member_ids,
                leader.name,
                self.display_name,
                err,
            )

    async def _join_released_members(
        self, member_ids: list[str], leader: Player, target: PlayerProtocol
    ) -> None:
        """
        Let members that the previous leader released join the live session of the new one.

        A member that is not back on the protocol of the session within a few seconds leaves
        the group.

        :param member_ids: The player ids of the members.
        :param leader: The new leader.
        :param target: The protocol of the new leader in the session.
        """
        domain = target.provider.domain
        await asyncio.gather(
            *(self._wait_for_session_protocol(member_id, domain) for member_id in member_ids)
        )
        if self.sync_leader is not leader:
            # the session changed hands meanwhile; the members stay for the next formation
            return
        joining: dict[str, Player] = {}
        for member_id in member_ids:
            member = self.mass.players.get_player(member_id)
            if member is None or member_id not in self._attr_group_members:
                continue
            protocol = self._resolve_session_target(member, domain)
            if protocol is None or not self._member_supports_protocol_domain(member, domain):
                self.logger.warning(
                    "Removing %s from group %s: it can not be grouped with %s",
                    member.name,
                    self.display_name,
                    leader.name,
                )
                self._attr_group_members.remove(member_id)
            elif (
                member.synced_to is not None
                or member.active_group not in (None, self._group_player.player_id)
                or member.powered is False
                or member.playback_state == PlaybackState.PLAYING
            ):
                # not let go of, or the user took it for something else meanwhile
                self.logger.warning(
                    "%s is not free, so it does not play along with group %s for now",
                    member.name,
                    self.display_name,
                )
            else:
                joining[protocol.protocol_id] = member
        if not joining:
            return
        try:
            for protocol_id, member in joining.items():
                await self.mass.players._activate_output_protocol(member, protocol_id)
            await target.set_members(player_ids_to_add=list(joining))
        except Exception as err:  # noqa: BLE001 - the group plays on without them
            self.logger.warning(
                "Could not add %s to group %s: %s",
                ", ".join(member.name for member in joining.values()),
                self.display_name,
                err,
            )

    async def _wait_for_session_protocol(self, member_id: str, domain: str) -> None:
        """Wait a few seconds for a released member to be back on the protocol of the session."""
        deadline = time.monotonic() + RELEASED_MEMBER_RETURN_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            member = self.mass.players.get_player(member_id)
            # nothing to wait for once it plays on that protocol, never had it, or follows a leader
            if (
                member is None
                or member_id not in self._attr_group_members
                or member.synced_to is not None
                or member.get_output_protocol_by_domain(domain) is None
                or (
                    self._resolve_session_target(member, domain) is not None
                    and self._member_supports_protocol_domain(member, domain)
                )
            ):
                return
            async with self.mass.players.wait_for_player_update(
                member_id, attribute_name="output_protocols", timeout=remaining
            ):
                pass

    async def _hand_over_lost_session(self, old_leader: Player, session: PlayerProtocol) -> bool:
        """
        Hand the live session over to a member it still feeds, after its leader lost its stream.

        Without such a member the group keeps the leader it has.

        :param old_leader: The sync leader, which stays a member.
        :param session: The protocol of the leader, which lost its stream.
        :return: Whether the session was handed over.
        """
        domain = session.provider.domain
        # a set that lost one of its speakers is still fed on the others
        live_ids = [x for x in session.live_session_members if x != session.protocol_id]
        self._align_members_with_session(session)
        target = await self._elect_live_leader(old_leader, live_ids, domain)
        if target is None:
            return False
        # last in line to lead again
        self._attr_group_members.sort(key=lambda x: x == old_leader.player_id)
        await session.set_members(player_ids_to_remove=[session.protocol_id])
        # each step can take a while, and what cost the leader its stream may have hit more
        # members: go by who is fed now, and leave the others to their own return
        while target.protocol_id not in (live_ids := self._still_live(live_ids)):
            if target.player is not None:
                self.mass.players.schedule_active_output_protocol_clear(target.player)
            target = await self._elect_live_leader(old_leader, live_ids, domain)
            if target is None:
                return False
        if remaining_ids := [x for x in live_ids if x != target.protocol_id]:
            await target.set_members(player_ids_to_add=remaining_ids)
        self.logger.info(
            "Dynamic leader switch: %s lost its stream, remaining members of group %s "
            "keep playing, led by %s",
            old_leader.name,
            self.display_name,
            target.display_name,
        )
        self._update_attributes()
        self.update_state()
        return True

    async def _elect_live_leader(
        self, old_leader: Player, live_ids: list[str], domain: str
    ) -> PlayerProtocol | None:
        """
        Make a member that the live session feeds the sync leader.

        :param old_leader: The player that leads the group without such a member.
        :param live_ids: Ids of the protocols the session feeds.
        :param domain: The protocol domain of the session.
        :return: The protocol of the new leader in the session, if there is a new leader.
        """
        live_member_ids = self._to_player_ids(live_ids)
        self.sync_leader = None
        new_leader = self._select_sync_leader(
            preferred_protocol_domain=domain, preferred_member_ids=live_member_ids
        )
        if new_leader is None or new_leader.player_id not in live_member_ids:
            self.sync_leader = old_leader
            return None
        return await self._lead_session(new_leader, domain)

    async def _lead_session(self, leader: Player, domain: str | None) -> PlayerProtocol | None:
        """
        Make a member of the live session the sync leader.

        :param leader: The member.
        :param domain: The protocol domain of the session.
        :return: The protocol of the member that takes part in the session, if any.
        """
        self.sync_leader = leader
        # Ensure the new leader is first in the members list
        self._attr_group_members = [
            leader.player_id,
            *[x for x in self._attr_group_members if x != leader.player_id],
        ]
        target = self._resolve_session_target(leader, domain)
        if target is not None and (
            leader.active_output_protocol is None or leader.resolve_output_protocol() is not target
        ):
            # a member that was put back into the session does not have it as its output, and
            # neither does one that followed its leader on its own protocol: without an
            # active output, a pause of the group would stop it
            await self.mass.players._activate_output_protocol(leader, target.protocol_id)
        return target

    def _session_member_ids(
        self, leader: Player, domain: str | None, outside_ids: list[str]
    ) -> list[str]:
        """
        Return the ids of the protocols of the members that a leader leads in the live session.

        :param leader: The member that leads the session.
        :param domain: The protocol domain of the session.
        :param outside_ids: Player ids of the members that are not in the session.
        """
        protocol_ids: list[str] = []
        for member_id in self._attr_group_members:
            if member_id == leader.player_id or member_id in outside_ids:
                continue
            if (member := self.mass.players.get_player(member_id)) and _is_online(member):
                target = self._resolve_session_target(member, domain)
                # one that lost its stream is left to its own return, one that left stays out
                if (
                    target
                    and not target.rejoins_group(self._group_player.player_id)
                    and not self._left_by_itself(member_id, target)
                ):
                    protocol_ids.append(target.protocol_id)
        return protocol_ids

    def _take_joined_members(self, previous: list[str] | None, current: list[str] | None) -> None:
        """
        Make the players that joined the sync leader outside this group members of it.

        Only a group whose members can change takes them.

        :param previous: Ids of the players the sync leader held before.
        :param current: Ids of the players it holds now.
        """
        if not self.is_dynamic:
            return
        # a member this group added itself is listed before its leader holds it, and one it
        # removed is still held for a moment: only a player the leader gains counts
        for player_id in current or []:
            if (
                player_id not in (previous or [])
                and player_id not in self._attr_group_members
                and self._is_member_allowed(player_id)
            ):
                self.logger.debug(
                    "%s joined the leader of group %s outside Music Assistant, "
                    "taking it as a member",
                    player_id,
                    self.display_name,
                )
                self._attr_group_members.append(player_id)

    def _note_left_members(self, previous: list[str] | None, current: list[str] | None) -> None:
        """Note the members the sync leader let go of outside a command on the group."""
        if (leader := self.sync_leader) is None:
            return
        # a command on the group changes what its leader holds itself
        if self.mass.players.is_player_locked(self._group_player.player_id):
            return
        session = self._active_session_protocol()
        domain = session.provider.domain if session else None
        left = {
            player_id: self._resolve_session_target(member, domain)
            for player_id in previous or []
            if player_id not in (current or [])
            and player_id != leader.player_id
            and player_id in self._attr_group_members
            and (member := self.mass.players.get_player(player_id)) is not None
            and _is_online(member)
        }
        if left:
            self._left_members |= left
            self._schedule_drop_left_members()

    def _schedule_drop_left_members(self) -> None:
        """Debounce judging the members that left the sync leader."""
        self.mass.call_later(
            REFORM_DEBOUNCE_SECONDS,
            self._drop_left_members,
            task_id=f"sync_group_drop_left_{self.protocol_id}",
        )

    def _drop_left_members(self) -> None:
        """Judge the noted members that are still out of the leader's group and do not rejoin it."""
        # by the leader the group has by now
        if (leader := self.sync_leader) is None:
            return
        group_id = self._group_player.player_id
        if self.mass.players.is_player_locked(group_id):
            # a command works on the group: judge them once it is done
            self._schedule_drop_left_members()
            return
        session = self._active_session_protocol()
        domain = session.provider.domain if session else None
        left, self._left_members = self._left_members, {}
        dropped = False
        for member_id, protocol in left.items():
            if (
                member_id not in self._attr_group_members
                or member_id == leader.player_id
                or member_id in leader.group_members
            ):
                continue
            member = self.mass.players.get_player(member_id)
            if (
                member is None
                or not _is_online(member)
                or (protocol and protocol.player is not member)
            ):
                # a member that dropped off the network stays in the group until it is back
                continue
            if member.synced_to == leader.player_id:
                # it did not say itself that it left, as a speaker that restarted: judge it later
                self._left_members[member_id] = protocol
                self._schedule_drop_left_members()
                continue
            target = self._resolve_session_target(member, domain)
            if target and target.rejoins_group(group_id):
                continue
            if not self.is_dynamic:
                self.logger.debug(
                    "%s left the leader of group %s outside Music Assistant, leaving it out "
                    "until the group plays again",
                    member_id,
                    self.display_name,
                )
                self._kept_out_member_ids.add(member_id)
                continue
            self.logger.info(
                "%s left the leader of group %s outside Music Assistant, dropping it as a member",
                member_id,
                self.display_name,
            )
            self._attr_group_members.remove(member_id)
            dropped = True
        if dropped:
            self.update_state()

    def _session_holder(self, picked: Player, domain: str | None) -> Player:
        """
        Return the member that holds the live session once its leader stepped out of it.

        That is the member picked to lead it, unless the protocol of another member lists
        that one among the members of its group.

        :param picked: The member that was picked to lead the session.
        :param domain: The protocol domain of the session.
        """
        if (target := self._resolve_session_target(picked, domain)) is None:
            return picked
        for member_id in self._attr_group_members:
            if member_id == picked.player_id:
                continue
            if (member := self.mass.players.get_player(member_id)) is None:
                continue
            protocol = self._resolve_session_target(member, domain)
            if protocol is not None and target.protocol_id in protocol.group_members:
                return member
        return picked

    def _still_live(self, protocol_ids: list[str]) -> list[str]:
        """
        Return the ids of the protocols the live session feeds by now.

        :param protocol_ids: Ids of the protocols it fed before.
        """
        for protocol_id in protocol_ids:
            if (protocol := self.mass.players.get_protocol(protocol_id)) and protocol_id in (
                live_ids := protocol.live_session_members
            ):
                return live_ids
        return []

    def _schedule_idle_grace_timer(self) -> None:
        """Schedule a debounced dissolve after the leader becomes idle."""
        # any previously scheduled task is replaced so we don't end up with
        # two dissolves racing each other when the leader oscillates quickly
        self._cancel_idle_grace_timer()
        self.logger.debug(
            "Scheduling idle-grace dissolve for syncgroup %s in %ss",
            self.display_name,
            IDLE_GRACE_SECONDS,
        )
        self._idle_grace_task = self.mass.create_task(self._idle_grace_runner())

    def _schedule_idle_grace_unless_playing(self) -> None:
        """Schedule the debounced dissolve after a start the leader does not report as playing."""
        # a start that never reaches PLAYING has no PLAYING -> IDLE transition to
        # arm the idle-grace dissolve, leaving the group formed forever; arm it
        # here instead (a start that settles late cancels it again on PLAYING)
        if (
            self._attr_powered is not True
            and self.sync_leader is not None
            and self.sync_leader.playback_state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        ):
            self._schedule_idle_grace_timer()

    def _cancel_idle_grace_timer(self) -> None:
        """Cancel any pending idle-grace dissolve task."""
        if self._idle_grace_task is not None:
            if not self._idle_grace_task.done():
                self._idle_grace_task.cancel()
            self._idle_grace_task = None

    async def _idle_grace_runner(self) -> None:
        """Wait the grace window, then dissolve if the group is still idle."""
        try:
            await asyncio.sleep(IDLE_GRACE_SECONDS)
        except asyncio.CancelledError:
            return
        # serialize with (un)group and playback commands targeting this group.
        # A cancellation (playback resuming, an explicit stop or power command)
        # may still land while we wait for the lock and simply ends this task.
        async with self.mass.players.get_player_lock(
            self._group_player.player_id, PlayerLockPurpose.PLAYBACK
        ):
            # drop our own reference first: the dissolve cancels any pending grace task
            self._idle_grace_task = None
            # re-check state at fire time — playback may have resumed, the user
            # may have powered the group on, or another path may have dissolved
            # us already. Any of these means we should not dissolve here.
            if self.sync_leader is None:
                return
            if self._attr_powered is True:
                return
            if self.sync_leader.playback_state != PlaybackState.IDLE:
                return
            self.logger.info(
                "Idle-grace expired for syncgroup %s, dissolving",
                self.display_name,
            )
            await self._dissolve_syncgroup()

    @property
    def _playback_recently_started(self) -> bool:
        """Return whether a playback start was issued within the settle window."""
        return (time.monotonic() - self._playback_start_at) < PLAYBACK_START_TIMEOUT

    def _schedule_rejoin_missing_members(self) -> None:
        """Debounce a re-add of the members the live leader is not holding."""
        if self.sync_leader is not None and self._missing_members(self.sync_leader):
            # the leader reports every state change, so the next one is the retry
            self.mass.call_later(
                REFORM_DEBOUNCE_SECONDS,
                self._rejoin_members,
                task_id=f"sync_group_rejoin_{self.protocol_id}",
            )

    def _missing_members(self, leader: Player) -> list[str]:
        """
        Return the members the leader can group with but is not holding.

        :param leader: The group's live sync leader.
        """
        # a leader that switched to an input of its own (e.g. a soundbar to its TV input) has
        # left the group's playback, so the members its device let go stay out
        if any(source.is_input and source.id == self.active_source for source in self.source_list):
            return []
        grouped = set(leader.group_members)
        group_player_id = self._group_player.player_id
        session = self._active_session_protocol()
        domain = session.provider.domain if session else None
        return [
            member_id
            for member_id in self._attr_static_group_members or self._attr_group_members
            if member_id != leader.player_id
            and member_id not in grouped
            # the leader lists the available players it can group with, so a member
            # that is offline, or incompatible with it, is not on it
            and member_id in leader.can_group_with
            and (member := self.mass.players.get_player(member_id)) is not None
            # a member another group holds, or that leads a group of its own or plays
            # something of its own, is left alone: this is a background recovery, not a
            # play command
            and member.synced_to in (None, leader.player_id)
            and member.active_group in (None, group_player_id)
            and all(child_id == member_id for child_id in member.group_members)
            and not (
                member.playback_state == PlaybackState.PLAYING
                and member.synced_to is None
                and member.active_group is None
                # a snapclient that led the group plays its stream on by itself once it is back
                and member.active_source != self._group_player.active_source
            )
            # a member the user switched off stays off; a fixed group would have ended by that
            and (member.powered is not False or member_id in self._attr_static_group_members)
            # its protocol in the session can bring it back by itself, or it left by itself
            and not (
                (target := self._resolve_session_target(member, domain))
                and target.rejoins_group(group_player_id)
            )
            and not self._left_by_itself(member_id, target)
        ]

    def _left_by_itself(self, member_id: str, target: PlayerProtocol | None) -> bool:
        """Return whether a member left the group by itself, to stay out until it forms again."""
        return (
            member_id in self._left_members
            or member_id in self._kept_out_member_ids
            or bool(target and target.left_group_by_itself)
        )

    async def _rejoin_members(self) -> None:
        """
        Re-add the members that returned to the live leader, playback untouched.

        While a command works on the group nothing changes, and a member that is busy with a
        command of its own is left out: the next report of the leader tries again.
        """
        if (leader := self.sync_leader) is None:
            return
        try:
            async with AsyncExitStack() as locks:
                # a re-add changes the group, which may hand the leader's playback over to
                # another protocol, so it runs under the group's lock; nobody asked for it,
                # so it takes that lock only when it is free
                if not await locks.enter_async_context(
                    self.mass.players.get_player_lock_if_free(self._group_player.player_id)
                ):
                    return
                await locks.enter_async_context(
                    self.mass.players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK)
                )
                # judged again now rather than when scheduled: in the meantime a member may
                # have joined another group, which the controller's add would take it from,
                # or the group may have been saved without it
                if self.sync_leader is not leader:
                    return
                # nobody asked for this re-add, so it never takes a member a command is busy
                # with, and never waits for one under the leader's lock: each member's lock
                # is taken only when it is free, and held until the member is added
                member_ids = [
                    member_id
                    for member_id in self._missing_members(leader)
                    if await locks.enter_async_context(
                        self.mass.players.get_player_lock_if_free(member_id)
                    )
                ]
                if not member_ids:
                    return
                self.logger.info("Re-adding %s to syncgroup %s", member_ids, self.display_name)
                await self.mass.players._handle_set_members(leader, player_ids_to_add=member_ids)
                # a form drops a member the leader can not group with at the time, and this
                # add goes past set_members: track the member again so the next formation
                # includes it. The leader may report the join only later, so this does not
                # wait for it; a member the controller passed over is dropped by that form
                for member_id in member_ids:
                    if member_id not in self._attr_group_members:
                        self._attr_group_members.append(member_id)
        except (PlayerCommandFailed, ResourceBusyError) as err:
            # the members are still missing, so the leader's next report tries again
            self.logger.warning(
                "Could not re-add members to syncgroup %s: %s", self.display_name, err
            )

    def _schedule_reform_timer(self) -> None:
        """(Re)schedule the debounced re-form after the sync leader was removed."""
        # any previously scheduled task is replaced so cascaded unjoins coalesce
        # into a single re-form with the final member list
        self._cancel_reform_timer()
        self.logger.debug(
            "Scheduling debounced re-form for syncgroup %s in %ss",
            self.display_name,
            REFORM_DEBOUNCE_SECONDS,
        )
        self._reform_task = self.mass.create_task(self._reform_runner())

    def _cancel_reform_timer(self) -> None:
        """Cancel any pending debounced re-form task."""
        if (task := self._reform_task) is None:
            return
        self._reform_task = None
        # never cancel ourselves: the runner ends up here via play() -> _form_syncgroup
        if task is not asyncio.current_task() and not task.done():
            self.logger.debug("Cancelling pending re-form of syncgroup %s", self.display_name)
            task.cancel()

    async def _reform_runner(self) -> None:
        """Wait the debounce window, then re-form the group and resume playback."""
        try:
            await asyncio.sleep(REFORM_DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            return
        try:
            # Wait for the remaining members to report as unsynced before
            # re-forming. Providers like Sonos propagate group state
            # asynchronously — the children can still report synced_to for
            # a few seconds after the leader's ungroup command returns. Not under
            # the group's lock: a member a busy leader holds on to can take long, and
            # a play or a member change in the meantime cancels or re-arms this task.
            members = list(self._attr_group_members)
            unsync_results = await asyncio.gather(
                *(
                    self._wait_member_unsynced(m, release_timeout=STUCK_MEMBER_TIMEOUT)
                    for m in members
                ),
                return_exceptions=True,
            )
            stuck_members = [
                members[i] for i, result in enumerate(unsync_results) if result is False
            ]
            if stuck_members:
                self.logger.error(
                    "Members of group %s still report synced_to after recovery attempts: "
                    "%s; aborting re-form (no playback will resume on this call)",
                    self.display_name,
                    stuck_members,
                )
                await self._stop_queue()
                return
            # serialize with (un)group and playback commands targeting this group.
            # A cancellation (another unjoin re-arming the window, an explicit
            # stop) may still land while we wait for the lock.
            async with self.mass.players.get_player_lock(
                self._group_player.player_id, PlayerLockPurpose.PLAYBACK
            ):
                # re-check state at execution time — an explicit play may have
                # re-formed the group already and all members may have been
                # removed meanwhile
                if self.sync_leader is not None or not self._attr_group_members:
                    self.logger.debug(
                        "Skipping debounced re-form of syncgroup %s: %s",
                        self.display_name,
                        "the group was re-formed meanwhile"
                        if self.sync_leader is not None
                        else "no members left",
                    )
                    return
                # a re-form needs a member that can lead; the members stay recorded
                # so a later play forms the group once one of them is back
                new_leader = self._select_sync_leader(
                    preferred_protocol_domain=self._reform_protocol_domain
                )
                if new_leader is None:
                    self.logger.info(
                        "Not re-forming syncgroup %s: none of its members can lead right now",
                        self.display_name,
                    )
                    await self._stop_queue()
                    return
                self.logger.info(
                    "Re-forming syncgroup %s with %s member(s) and resuming playback",
                    self.display_name,
                    len(self._attr_group_members),
                )
                # Preselect the new leader with the protocol hint so the form
                # picks a member compatible with the previous session's protocol
                # (e.g. keep AirPlay if the session was AirPlay).
                if self._reform_protocol_domain is not None:
                    self.sync_leader = new_leader
                await self.play()
        finally:
            # normal completion detaches us via play() -> _form_syncgroup already;
            # this covers the early-return paths so is_active_session settles
            if self._reform_task is asyncio.current_task():
                self._reform_task = None
                self.update_state()

    def _resolve_session_target(self, player: Player, domain: str | None) -> PlayerProtocol | None:
        """
        Resolve the protocol of a player that participates in the live session for ``domain``.

        Returns ``None`` when the player has no protocol of that domain.

        :param player: The player to resolve.
        :param domain: The protocol domain string of the active session
            (e.g. "airplay"). May be None, in which case the protocol of the
            player's device is returned.
        """
        if domain is None:
            return player.device_protocol
        return next(
            (
                protocol
                for protocol in player.attached_protocols.values()
                if protocol.provider.domain == domain
            ),
            None,
        )
