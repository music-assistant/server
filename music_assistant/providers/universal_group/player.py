"""Group Player implementation."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
from time import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlparse

from aiohttp import web
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.constants import PLAYER_CONTROL_FAKE, PLAYER_CONTROL_NONE
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import (
    AudioError,
    PlayerUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import AudioFormat
from propcache import under_cached_property as cached_property

from music_assistant.constants import (
    CONF_DYNAMIC_GROUP_MEMBERS,
    CONF_GROUP_MEMBERS,
    CONF_POWER_CONTROL,
    DEFAULT_STREAM_HEADERS,
    DLNA_CONTENT_FEATURES_REALTIME,
    PlaybackMethod,
)
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.streams.audio_processing import get_media_session_id
from music_assistant.controllers.streams.constants import pacing_profile
from music_assistant.helpers.audio import get_mime_type
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.helpers.util import TaskManager
from music_assistant.models.player import DeviceInfo, PlayerMedia
from music_assistant.models.player_protocol import (
    Delivery,
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
)

from .constants import (
    CONFIG_ENTRY_UGP_NOTE,
    EXTRA_FEATURES_FROM_MEMBERS,
    IDLE_GRACE_SECONDS,
    UGP_SAMPLE_RATE,
    UGP_STREAM_CODECS,
)
from .ugp_stream import UGPStream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from music_assistant.models.player import Player

    from .provider import UniversalGroupProvider

# The features the group carries on its own. Everything else is resolved per read in
# the supported_features property: POWER when the user assigns 'Fake power control',
# SET_MEMBERS for dynamic groups, and EXTRA_FEATURES_FROM_MEMBERS from the members.
# PlayerFeature.POWER is intentionally not a base feature: the lifecycle (form on
# play, dissolve on stop, debounced idle deform) governs whether the group captures
# its members.
BASE_FEATURES = {
    PlayerFeature.PLAY_MEDIA,
    PlayerFeature.MULTI_DEVICE_DSP,
}


def is_eligible_member(player: Player) -> bool:
    """Return whether a player can be added as a universal group member."""
    if player.type in (PlayerType.GROUP, PlayerType.UNKNOWN, PlayerType.SOURCE):
        return False
    return not (player.own_protocol is not None and player.own_protocol.grouping_locked)


class UniversalGroupPlayer(PlayerProtocol):
    """Universal Group Player implementation."""

    _attr_type: PlayerType = PlayerType.GROUP
    _attr_role = ProtocolRole.VIRTUAL

    def __init__(self, provider: UniversalGroupProvider, protocol_id: str) -> None:
        """
        Initialize UniversalGroupPlayer instance.

        :param provider: The universal group provider.
        :param protocol_id: Id of the protocol of the group, whose config is stored.
        """
        super().__init__(provider, protocol_id)
        self.stream: UGPStream | None = None
        # the default name, not the custom one: the player's name already prefers the
        # custom name, while update_state persists this one as the default name
        self._attr_name = self.config.default_name or f"Universal Group {protocol_id}"
        self._attr_available = True
        # See SyncGroupPlayer: groups have no opinion on power by default; the
        # session lifecycle is what governs activity. Fake power control is the
        # opt-in mechanism for explicit on/off semantics.
        self._attr_powered = None
        self._attr_device_info = DeviceInfo(model="Universal Group", manufacturer=provider.name)
        self._attr_needs_poll = True
        self._attr_poll_interval = 30
        # task that releases members after the idle grace window expires
        self._idle_grace_task: asyncio.Task[None] | None = None
        # whether a start is still handing the stream to the members
        self._starting = False
        # unregister callbacks of the stream routes, which exist while the group is attached
        self._route_unregisters: list[Callable[[], None]] = []
        # the members as configured, which are only a preset when the group is dynamic
        self._preset_members: list[str] = []
        # who is in the group when it is dynamic, also the members that can not play right now
        self._dynamic_members: list[str] = []
        self._set_attributes()

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return WAV, FLAC and MP3 in the one format the group shares with its members."""
        # the group plays the one rate it shares with its members (see UGP_SAMPLE_RATE)
        return [
            PlayableFormat(codec, (UGP_SAMPLE_RATE,), (16,))
            for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
        ]

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the playable formats hold the sample rates the group plays."""
        return True

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: its members get one stream."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        features = {*BASE_FEATURES}
        # The raw config value is read here to avoid recursion via the power_control
        # property (which itself may inspect supported features). It is a setting of
        # the player, not of this protocol.
        if (player := self.player) and self.mass.config.get_player_value(
            player.player_id, CONF_POWER_CONTROL
        ) == PLAYER_CONTROL_FAKE:
            features.add(PlayerFeature.POWER)
        if self.is_dynamic:
            features.add(PlayerFeature.SET_MEMBERS)
        # derive the fanned-out features from all (configured) members, so volume and
        # mute are advertised whether or not the group currently has a live session.
        for member_id in self._attr_group_members:
            member_player = self.mass.players.get_player(member_id)
            if (
                member_player
                and member_player.available
                and not member_player.offline_by_power_control
            ):
                for feature in EXTRA_FEATURES_FROM_MEMBERS:
                    if feature in member_player.supported_features:
                        features.add(feature)
        return features

    @property
    def synced_to(self) -> str | None:
        """Return the id of the player this player is synced to (sync leader)."""
        # groups can't be synced
        return None

    @property
    def is_active_session(self) -> bool:
        """
        Return whether this group currently has captured members.

        The session is considered active while the multicast stream is live or
        while the idle grace timer is still pending. The state derivation
        reads this to decide whether the configured members should be marked
        as ``active_group`` for this group.
        """
        if self.stream is not None and not self.stream.done:
            return True
        return self._idle_grace_task is not None

    @property
    def can_group_with(self) -> set[str]:
        """Return the id's of players this player can group with."""
        if not self.is_dynamic:
            # in case of static members,
            # we can only group with the players defined in the config, so we return those directly
            return set(self._attr_static_group_members)
        # allow grouping with all providers, except the ugp provider itself
        return {
            x.instance_id
            for x in self.mass.players.providers
            if x.instance_id != self.provider.instance_id
        }

    async def on_config_updated(self) -> None:
        """Handle logic when the PlayerConfig is first loaded or updated."""
        preset_members = cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []))
        self._attr_static_group_members = [] if self.is_dynamic else preset_members.copy()
        if not self.is_active_session or preset_members != self._preset_members:
            # a change of the configured members applies at the next start of a group that plays
            self._dynamic_members = preset_members.copy()
        self._preset_members = preset_members.copy()
        if not self.is_active_session:
            # only realign members to the configured set when the group
            # is dormant — otherwise we would lose any dynamic adds mid-session.
            self._attr_group_members = preset_members.copy()

    @cached_property
    def is_dynamic(self) -> bool:
        """Return if the player is a dynamic group player."""
        return bool(self.config.get_value(CONF_DYNAMIC_GROUP_MEMBERS, False))

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the given player (if any)."""
        # keep saved player ids so the UI can show their names and let users remove them
        saved_ids = set(cast("list[str]", self.config.get_value(CONF_GROUP_MEMBERS, []) or []))
        return [
            # add universal group specific entries
            CONFIG_ENTRY_UGP_NOTE,
            ConfigEntry(
                key=CONF_GROUP_MEMBERS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                default_value=[],
                required=False,  # needed for dynamic members (which allows empty members list)
                options=[
                    ConfigValueOption(x.player_id, title=x.name)
                    for x in self.mass.players.all_players(True, False)
                    if x.player_id in saved_ids or is_eligible_member(x)
                ],
            ),
            ConfigEntry(
                key=CONF_DYNAMIC_GROUP_MEMBERS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
            ),
        ]

    async def stop(self) -> None:
        """
        Handle STOP command.

        Stops the members and releases them at once, so they return to individual control.
        A group pinned with Fake power control keeps its members until it is powered off.
        """
        # an explicit stop overrides any pending idle-grace release
        self._cancel_idle_grace_timer()
        members = self._stream_members()
        # the stream goes first: a member that reports while it stops finds the group idle
        stream, self.stream = self.stream, None
        async with TaskManager(self.mass) as tg:
            for member in members:
                # Use internal handler to get protocol selection and avoid redirect
                tg.create_task(self.mass.players._handle_cmd_stop(member.player_id))
        if stream and not stream.done:
            await stream.stop()
        self._release_members()
        # a member can go on reporting playing for a moment after it was told to stop,
        # which must not keep the stopped group playing
        self._attr_playback_state = PlaybackState.IDLE
        self.update_state()

    async def power(self, powered: bool) -> None:
        """
        Handle POWER command to group player.

        Only called when the user has assigned a power control (native or fake)
        to the group. Powering ON prepares the members so the group is
        considered 'active' immediately (matching the legacy behaviour for
        users who opt in). Powering OFF stops any playback and releases the
        captured members.

        :param powered: True to power on (capture members), False to power off (release).
        """
        # any pending idle-grace release is moot — we're on an explicit transition
        self._cancel_idle_grace_timer()

        # always stop at power off
        if not powered and self._attr_playback_state in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        ):
            await self.stop()

        prev_power = self._attr_powered
        self._attr_powered = powered

        # a configured member that left is back once the group is switched off and on. It is
        # listed from the switch off on: a power on of the group first switches on the members
        # it lists that are off at their power control
        self._dynamic_members = list(dict.fromkeys((*self._preset_members, *self._dynamic_members)))
        if powered:
            await self._capture_members()
        elif prev_power:
            # handle TURN_OFF of the group player by turning off all members
            for member in self.mass.players.iter_group_members(
                self._group_player, only_powered=True, active_only=True
            ):
                if member.powered and member.power_control != PLAYER_CONTROL_NONE:
                    with suppress(PlayerUnavailableError):
                        async with self.mass.players.get_group_and_player_lock(member.player_id):
                            # once the member no longer reports this group, its power off does
                            # not release the group again; the internal handler needs no access
                            # to the member
                            member.refresh_state()
                            await self.mass.players._handle_cmd_power(member.player_id, False)

        if not powered:
            # list all members again when powered off
            self._attr_group_members = self._all_member_ids.copy()
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """
        Handle PLAY MEDIA on given player.

        :param media: The media to play.
        :raises PlayerUnavailableError: When none of the members can play right now.
        """
        # a display or lighting member follows the playback of the group but cannot play it
        if not any(member.type in PLAYBACK_TARGET_TYPES for member in self._playable_members()):
            raise PlayerUnavailableError(
                f"None of the members of {self.display_name} can play right now",
                translation_key="no_member_can_play",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )
        # form on play: cancel any pending idle-grace release, then capture the
        # members and free them of any conflicting prior allegiance.
        self._cancel_idle_grace_timer()
        await self._capture_members()

        if self.stream and not self.stream.done:
            # stop any existing stream first
            await self.stream.stop()

        # internal PCM pivot for the multiplexer: F32 at the rate of the group, which each
        # member's encoder converts to that member's own format
        pivot_format = AudioFormat(
            content_type=ContentType.PCM_F32LE,
            sample_rate=UGP_SAMPLE_RATE,
            bit_depth=32,
            channels=2,
        )
        audio_source = self.mass.streams.get_stream(media, pivot_format, self.protocol_id)
        self.stream = UGPStream(
            audio_source=audio_source,
            audio_format=pivot_format,
            base_pcm_format=pivot_format,
            queue_id=media.source_id,
            session_id=get_media_session_id(media),
            pacing=pacing_profile(media.media_type),
            announcement=media.media_type == MediaType.ANNOUNCEMENT,
        )

        # set the state optimistically
        self._attr_current_media = deepcopy(media)
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time() - 1
        self._attr_playback_state = PlaybackState.PLAYING
        # the group plays from here on, while its members get the stream and start it
        self._starting = True
        self.update_state()

        # forward to downstream play_media commands
        held_members: list[tuple[str, PlayerMedia]] = []
        try:
            async with TaskManager(self.mass) as tg:
                for member in self.mass.players.iter_group_members(
                    self._group_player, only_powered=True
                ):
                    member_media = self._member_media(member)
                    if self.mass.players.holds_player_lock(member.player_id):
                        # the command that plays the group holds this member (a play action
                        # on the member's own queue): a task of its own would wait for that
                        # lock
                        held_members.append((member.player_id, member_media))
                        continue
                    # Use internal handler to get protocol selection and avoid redirect
                    tg.create_task(self._play_media_on_member(member.player_id, member_media))
                for member_id, member_media in held_members:
                    try:
                        await self._play_media_on_member(member_id, member_media)
                    except Exception as err:  # noqa: BLE001 - see the comment below
                        # like a member played in a task of its own: one that fails does not
                        # stop the others
                        self.logger.warning(
                            "Could not play %s on member %s: %s",
                            self.display_name,
                            member_id,
                            err,
                        )
        finally:
            self._starting = False
            # the members have the stream now, however long that took them. They get the idle
            # grace to start playing it, and a start that none of them picks up is released.
            if self._members_playback_state(self._stream_members()) == PlaybackState.IDLE:
                self._schedule_idle_grace_timer()

    def get_shared_stream(
        self, media: PlayerMedia, pcm_format: AudioFormat
    ) -> AsyncGenerator[bytes] | None:
        """
        Return the audio of the stream of this group, for the media it handed a member.

        :param media: The media a member was asked to play.
        :param pcm_format: The PCM format the member wants the audio in.
        :return: The audio, or None for other media, such as the queue of the group itself.
        :raises AudioError: If the stream of the group has no more audio for the member.
        """
        if not media.uri or f"/ugp/{self.protocol_id}." not in media.uri:
            return None
        player_id = dict(parse_qsl(urlparse(media.uri).query)).get("player_id")
        if not self.stream or not self.stream.has_audio_for(player_id):
            raise AudioError(f"There is no active stream for {self.display_name}")
        member = self._member_name(player_id)
        if self.stream.base_pcm_format == pcm_format:
            # no conversion needed
            return self.stream.subscribe_raw(member, player_id)
        return self.stream.get_stream(output_format=pcm_format, member=member, player_id=player_id)

    def get_shared_stream_url(self, media: PlayerMedia, protocol: PlayerProtocol) -> str | None:
        """
        Return the url of the stream of this group in the codec of a member's playback quality.

        A member that takes that codec only in other ways than a stream without a length, as
        a Sonos speaker takes FLAC only as HLS, gets the stream uncompressed.

        :param media: The media a member was asked to play.
        :param protocol: The protocol of the member that plays the media.
        :return: The url, or None for other media, such as the queue of the group itself.
        """
        route = f"/ugp/{self.protocol_id}."
        if not media.uri or route not in media.uri:
            return None
        # the stream of the group is one response without a length
        codec = protocol.deliverable_codec(protocol.output_codec, (Delivery.STREAM,))
        if codec not in UGP_STREAM_CODECS:
            # a codec the group has no route for, such as ALAC
            return media.uri
        url = urlparse(media.uri)
        return url._replace(path=f"{route}{codec.value}").geturl()

    def plays_shared_stream(self, media: PlayerMedia) -> bool:
        """
        Return whether this group still plays the stream it handed a member as this media.

        :param media: The media a member was asked to play.
        :return: Whether the stream the media belongs to still plays, with the member it was
            handed to still in the group; False for any other media.
        """
        return self._shared_stream_member(media) is not None

    def leave_shared_stream(self, media: PlayerMedia) -> None:
        """
        Play on without the member this group handed this media.

        It has left a dynamic group. A fixed group takes it back once it plays anew. Nothing
        is sent to the member. Media of another stream than the one the group plays now
        changes nothing.

        :param media: The media a member was asked to play.
        """
        if (member_id := self._shared_stream_member(media)) is None:
            return
        self._attr_group_members.remove(member_id)
        self._dynamic_members = [x for x in self._dynamic_members if x != member_id]
        # publishing the member list frees the member and leaves it out of the stream members
        self.update_state()
        if member := self.mass.players.get_player(member_id):
            # the member would go on showing the group as what it plays
            member.set_active_mass_source(None)
        self._set_attributes()

    async def set_members(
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
                translation_key="group_not_dynamic",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )
        group_player_id = self._group_player.player_id
        # handle additions
        for player_id in player_ids_to_add or []:
            if player_id in self._attr_group_members:
                continue
            if player_id == group_player_id:
                raise UnsupportedFeaturedException(
                    f"Cannot add {self.display_name} to itself as a member!",
                    translation_key="cannot_add_group_to_itself",
                    translation_owner=self.translation_owner,
                    translation_args=[self.display_name],
                )
            child_player = self.mass.players.get_player(player_id, True)
            assert child_player  # for type checking
            if child_player.synced_to:
                # This is player is part of a syncgroup - ungroup it first
                await self.mass.players._detach_member(child_player)
            self._attr_group_members.append(player_id)
            if player_id not in self._dynamic_members:
                self._dynamic_members.append(player_id)
            # let the newly added member join the stream if it's still live —
            # the `self.powered` gate that used to guard this is gone with the
            # session-lifecycle refactor (groups now have `_attr_powered=None`
            # unless the user assigned Fake control).
            if self.stream and not self.stream.done:
                # Use internal handler to get protocol selection and avoid redirect
                await self._play_media_on_member(player_id, self._member_media(child_player))
        # handle removals
        for player_id in player_ids_to_remove or []:
            if player_id not in self._attr_group_members:
                continue
            if player_id == group_player_id:
                raise UnsupportedFeaturedException(
                    f"Cannot remove {self.display_name} from itself as a member!",
                    translation_key=(
                        "provider.universal_group.errors.cannot_remove_group_from_itself"
                    ),
                    translation_args=[self.display_name],
                )
            self._attr_group_members.remove(player_id)
            child_player = self.mass.players.get_player(player_id)
            # a member that drops off while the group holds it stays in the group, which plays
            # on it again at a later start, once it is back
            dropped_off = child_player not in self._playable_members() and (
                self.is_active_session or self._attr_powered is True
            )
            if not dropped_off:
                self._dynamic_members = [x for x in self._dynamic_members if x != player_id]
            # a member that can not be reached is only taken off the list
            if (
                self.stream is not None
                and child_player is not None
                and child_player.available
                and child_player.playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            ):
                # if the child player is playing the group stream, stop it
                # Use internal handler to get protocol selection and avoid redirect
                await self.mass.players._handle_cmd_stop(player_id)
        self.update_state()

    def lets_out_for_announcement(self, player_id: str) -> bool:
        """
        Return whether this group plays on without a member while that plays an announcement.

        It does while another member plays its stream: the group keeps the member, and plays
        its stream on it again afterwards.

        :param player_id: Id of the member.
        """
        return (
            self.stream is not None
            and not self.stream.done
            and player_id in self._attr_group_members
            and any(
                member.player_id != player_id and member.playback_state == PlaybackState.PLAYING
                for member in self._stream_members()
            )
        )

    async def take_out_for_announcement(self, player_id: str) -> None:
        """
        Stop the stream of this group on a member, while the other members play on.

        :param player_id: Id of the member.
        """
        # Use internal handler to get protocol selection and avoid redirect
        await self.mass.players._handle_cmd_stop(player_id)

    async def take_back_after_announcement(self, player_id: str) -> None:
        """
        Play the stream of this group on a member again after its announcement.

        :param player_id: Id of the member.
        """
        if (
            self.stream is None
            or self.stream.done
            or player_id not in self._attr_group_members
            or (member := self.mass.players.get_player(player_id)) is None
        ):
            return
        await self._play_media_on_member(player_id, self._member_media(member))

    async def poll(self) -> None:
        """Poll player for state updates."""
        self._set_attributes()

    def on_group_member_updated(
        self, member_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Handle callback when a group member of the group player is updated."""
        self._set_attributes()
        super().on_group_member_updated(member_player, changed_values)

    async def on_attach(self, player: Player) -> None:
        """
        Handle logic when the protocol is attached to its player.

        :param player: The player of the group.
        """
        for codec in UGP_STREAM_CODECS:
            self._route_unregisters.append(
                self.mass.streams.register_dynamic_route(
                    f"/ugp/{self.protocol_id}.{codec.value}", self._serve_ugp_stream
                )
            )

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        self._cancel_idle_grace_timer()
        await super().on_detach()
        while self._route_unregisters:
            self._route_unregisters.pop()()
        if self.is_active_session or self._attr_powered is True:
            # tear down any in-flight session before detaching: without its player the
            # group holds no members, and those still playing its stream see it end
            if self.stream and not self.stream.done:
                await self.stream.stop()
            self.stream = None
            self._attr_powered = False

    def _member_media(self, member: Player) -> PlayerMedia:
        """
        Return the media that plays the stream of the group on a member.

        The url asks for MP3. The protocol that plays it gets the url in the codec of its own
        playback quality once it is picked (see `get_shared_stream_url`).

        :param member: The member to play the stream on.
        """
        assert self.stream is not None  # for type checking
        group_player_id = self._group_player.player_id
        return PlayerMedia(
            uri=(
                f"{self.mass.streams.base_url}/ugp/{self.protocol_id}.{ContentType.MP3.value}"
                f"?player_id={member.player_id}"
            ),
            media_type=MediaType.FLOW_STREAM,
            title=self.display_name,
            source_id=self.mass.player_queues.queue_id_for(group_player_id),
            queue_session_id=self.stream.session_id,
            custom_data={
                "ugp_player_id": group_player_id,
            },
        )

    def _shared_stream_member(self, media: PlayerMedia) -> str | None:
        """
        Return the member this group handed this media, while it plays that stream with it.

        :param media: The media a member was asked to play.
        :return: The player id of the member, or None for media of another stream, or of a
            member that is no longer in the group.
        """
        if not media.uri or f"/ugp/{self.protocol_id}." not in media.uri:
            return None
        if (
            self.stream is None
            or self.stream.done
            or self.stream.session_id != media.queue_session_id
        ):
            return None
        member_id = dict(parse_qsl(urlparse(media.uri).query)).get("player_id")
        return member_id if member_id in self._attr_group_members else None

    def _member_name(self, player_id: str | None) -> str | None:
        """
        Return the name of a member, to tell the members of the stream apart in the log.

        :param player_id: The player id a member asks for the stream with, if any.
        """
        if player_id and (member := self.mass.players.get_player(player_id)):
            return member.name
        return player_id

    async def _play_media_on_member(self, player_id: str, media: PlayerMedia) -> None:
        """Play media directly on a group member under its playback lock."""
        async with self.mass.players.get_player_lock(player_id, PlayerLockPurpose.PLAYBACK):
            await self.mass.players._handle_play_media(player_id, media)

    async def _capture_members(self) -> None:
        """
        Resolve collisions and prepare the members for grouping.

        Rebuilds the effective member list from the members that can play,
        powers on each member that has a power control, releases members
        that are currently captured by another group / sync session, and
        leaves the group ready for playback. Idempotent: safe to call on an
        already-prepared group.
        """
        # rebuild the effective member list, without the members that can not play right now
        self._attr_group_members = [member.player_id for member in self._playable_members()]
        # the members below are those the group player publishes, which may still lack one
        # the group let go of during its last play
        self.update_state()
        # ensure each member is free of any prior group/sync allegiance and ready to play
        group_player = self._group_player
        for member in self.mass.players.iter_group_members(
            group_player, only_powered=False, active_only=False
        ):
            if (
                member.playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                and member.active_source != self.active_source
            ):
                # Use internal handler to get protocol selection and avoid redirect
                await self.mass.players._handle_cmd_stop(member.player_id)
            if member.active_group is not None and member.active_group != group_player.player_id:
                # collision: child is currently captured by a different group
                if other_group := self.mass.players.get_player(member.active_group):
                    if (
                        PlayerFeature.SET_MEMBERS in other_group.supported_features
                        and member.player_id not in other_group.static_group_members
                        # a group that would be left without members is stopped, and keeps them
                        and not set(self._attr_group_members).issuperset(other_group.group_members)
                    ):
                        async with self.mass.players.wait_for_player_update(
                            member.player_id, timeout=5
                        ):
                            await self.mass.players._handle_set_members(
                                other_group, player_ids_to_remove=[member.player_id]
                            )
                    # the other group can't release this member dynamically — stop
                    # it entirely so the member is freed. Route power-off through
                    # the controller so a FAKE-power group also gets its extra_data
                    # updated; calling other_group.power() directly would only set
                    # _attr_powered and leave the cached fake state out of sync.
                    elif other_group.power_control != PLAYER_CONTROL_NONE:
                        async with self.mass.players.wait_for_player_update(
                            member.player_id, timeout=5
                        ):
                            await self.mass.players._handle_cmd_power(other_group.player_id, False)
                    else:
                        async with self.mass.players.wait_for_player_update(
                            member.player_id, timeout=5
                        ):
                            await self.mass.players._handle_cmd_stop(other_group.player_id)
            if member.synced_to:
                # member is part of a syncgroup — release it first
                await self.mass.players._detach_member(member)
            if not member.powered and member.power_control != PLAYER_CONTROL_NONE:
                with suppress(PlayerUnavailableError):
                    await self.mass.players.cmd_power(member.player_id, True)

    @property
    def _all_member_ids(self) -> list[str]:
        """Return the ids of all members of the group, also those that can not play right now."""
        return self._dynamic_members if self.is_dynamic else self._attr_static_group_members

    def _playable_members(self) -> list[Player]:
        """Return the members that can be played to right now."""
        return [
            member
            for member_id in self._all_member_ids
            if (member := self.mass.players.get_player(member_id))
            and member.available
            and not member.offline_by_power_control
        ]

    def _set_attributes(self) -> None:
        """
        Set the attributes of the group player from those of the members of its stream.

        While its stream runs, the group plays while any member plays. With none playing,
        it is paused while any member is paused, and idle otherwise. Once its stream has
        ended, it plays while a member still plays the end of it. Without a stream it is idle.
        """
        prev_state = self._attr_playback_state
        members = self._stream_members()
        playback_state = self._members_playback_state(members)
        if playback_state != PlaybackState.IDLE:
            self._cancel_idle_grace_timer()
        elif self._starting or self._idle_grace_task is not None:
            # the members get until the idle grace expires to start or resume
            playback_state = prev_state
        elif self.stream is not None and self.stream.done:
            # no member plays the end of the stream any more
            self.stream = None
            self._release_members()
        elif (
            prev_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            and self.stream is not None
            and self._attr_powered is not True
        ):
            # a live stream that no member plays is ended once the idle grace expires,
            # unless the user has pinned the group with Fake power control
            self._schedule_idle_grace_timer()
        self._attr_playback_state = playback_state
        # a position is only meaningful together with the timestamp it was taken at,
        # so the pair is adopted as a whole or not at all. Position 0 is a valid
        # position: members that anchor the group stream once report a fixed 0 and
        # let the timestamp carry both the progression and their own buffer delay.
        # A member that left the stream and came back reports its position from where
        # it came back, so the position comes from the member furthest into the stream.
        if positioned_members := [
            member
            for member in members
            if member.playback_state == self._attr_playback_state
            and member.corrected_elapsed_time is not None
        ]:
            furthest = max(
                positioned_members, key=lambda member: cast("float", member.corrected_elapsed_time)
            )
            self._attr_elapsed_time = furthest.elapsed_time
            self._attr_elapsed_time_last_updated = furthest.elapsed_time_last_updated
        self.update_state()

    def _stream_members(self) -> list[Player]:
        """Return the members that play the stream of the group, or have it to play."""
        if self.stream is None or (group_player := self.player) is None:
            return []
        group_player_id = group_player.player_id
        group_queue_id = self.mass.player_queues.queue_id_for(group_player_id)
        # use state properties (not raw attributes) to account for protocol propagation.
        # The group no longer holds a member once its stream has ended, but a member that
        # still plays the end of it still has the group as its source.
        return [
            member
            for member in self.mass.players.iter_group_members(group_player)
            if member.active_group == group_player_id or member.active_source == group_queue_id
        ]

    def _members_playback_state(self, members: list[Player]) -> PlaybackState:
        """
        Return the playback state of the group that follows from that of its members.

        :param members: The members of the stream of the group.
        """
        member_states = {member.playback_state for member in members}
        # a stream that has ended can not be resumed, so a paused member no longer counts
        counted_states = (
            (PlaybackState.PLAYING, PlaybackState.PAUSED)
            if self.stream is not None and not self.stream.done
            else (PlaybackState.PLAYING,)
        )
        return next(
            (state for state in counted_states if state in member_states), PlaybackState.IDLE
        )

    def _release_members(self) -> None:
        """Release the members once the group's stream is gone, unless Fake power pins them."""
        released_member_ids = self._attr_group_members
        if self._attr_powered is not True:
            # list all members again, also those that were left out of the session
            self._attr_group_members = self._all_member_ids.copy()
        # a member derives its active group from the session of this group, which no state
        # change of the group needs to tell it about
        for member_id in released_member_ids:
            self.mass.players.trigger_player_update(member_id)

    @property
    def _group_player(self) -> Player:
        """Return the player of this group, which it is attached to while it gets commands."""
        assert self.player is not None  # for type checking
        return self.player

    def _schedule_idle_grace_timer(self) -> None:
        """Schedule the idle grace, after which a stream that no member plays is ended."""
        self._cancel_idle_grace_timer()
        self.logger.debug(
            "Scheduling idle-grace release for universal group %s in %ss",
            self.display_name,
            IDLE_GRACE_SECONDS,
        )
        self._idle_grace_task = self.mass.create_task(self._idle_grace_runner())

    def _cancel_idle_grace_timer(self) -> None:
        """Cancel any pending idle-grace release task."""
        if self._idle_grace_task is not None:
            if not self._idle_grace_task.done():
                self._idle_grace_task.cancel()
            self._idle_grace_task = None

    async def _idle_grace_runner(self) -> None:
        """Wait the grace window, then end the stream and release members if none plays."""
        try:
            await asyncio.sleep(IDLE_GRACE_SECONDS)
        except asyncio.CancelledError:
            return
        # re-check state at fire time — a new play may have arrived, the user
        # may have powered the group on, or another path may have torn down
        # the session already.
        self._idle_grace_task = None
        if (
            self._attr_powered is not True
            and self._members_playback_state(self._stream_members()) == PlaybackState.IDLE
        ):
            self.logger.info(
                "Idle-grace expired for universal group %s, releasing members",
                self.display_name,
            )
            stream, self.stream = self.stream, None
            if stream and not stream.done:
                await stream.stop()
            self._release_members()
        self._set_attributes()

    async def _serve_ugp_stream(self, request: web.Request) -> web.StreamResponse:
        """Serve the UGP (multi-client) flow stream audio to a player."""
        ugp_player_id = request.path.rsplit(".")[0].rsplit("/")[-1]
        # the codec comes from the url, the rest of the format from the member
        output_format_str = request.path.rsplit(".", 1)[-1]
        child_player_id = request.query.get("player_id")

        if not (ugp_player := self.provider.get_protocol(ugp_player_id)):
            raise web.HTTPNotFound(reason=f"Unknown UGP player: {ugp_player_id}")
        # the group lets go of its stream once no member plays the end of it any more
        stream = self.stream
        if not stream or not stream.has_audio_for(child_player_id):
            raise web.HTTPNotFound(body=f"There is no active UGP stream for {ugp_player_id}!")

        # ask the player that actually renders the audio
        # (the member's active protocol player when it outputs via a protocol);
        # child player_id may be stale/invalid, then the stream gets the format of the
        # group and no fixed content length is sent
        child_player = self.mass.players.get_player(child_player_id) if child_player_id else None
        output_protocol = child_player.resolve_output_protocol() if child_player else None
        output_format = await self.mass.streams.audio.get_output_format(
            output_format_str=output_format_str,
            player=output_protocol or self,
            content_sample_rate=stream.base_pcm_format.sample_rate,
            content_bit_depth=stream.base_pcm_format.bit_depth,
            media_type=MediaType.FLOW_STREAM,
        )
        headers = {
            **DEFAULT_STREAM_HEADERS,
            "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
            "Content-Type": get_mime_type(output_format.output_format_str),
        }
        resp = web.StreamResponse(status=200, reason="OK", headers=headers)
        if (
            output_protocol
            and PlaybackQuirk.REQUIRES_CONTENT_LENGTH in output_protocol.playback_quirks
        ):
            # some clients refuse to play unless they see a Content-Length header up front
            resp.content_length = 4294967296
        await resp.prepare(request)

        # return early if this is not a GET request
        if request.method != "GET":
            return resp

        self.logger.debug(
            "Start serving UGP flow audio stream for UGP-player %s to %s",
            ugp_player.display_name,
            child_player_id or request.remote,
        )

        # Generate filter params for the player specific DSP settings
        output_plan = None
        if output_protocol:
            output_plan = self.mass.streams.audio.get_player_output_plan(
                output_protocol.protocol_id,
                stream.input_format,
                output_format,
                queue_id=stream.queue_id,
                session_id=stream.session_id,
            )

        # the stream may have no audio ahead of what plays: with a live source, or a member
        # that reads at playback speed
        head_start = (
            output_protocol.live_stream_head_start(output_format.content_type)
            if output_protocol
            else 0
        )
        async for chunk in stream.get_stream(
            output_format,
            filter_params=output_plan.filter_params if output_plan else None,
            head_start_s=head_start,
            member=self._member_name(child_player_id),
            player_id=child_player_id,
            zero_wav_data_size=bool(
                output_protocol
                and PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE in output_protocol.playback_quirks
            ),
        ):
            try:
                await resp.write(chunk)
            except ConnectionError, ConnectionResetError:
                break

        return resp
