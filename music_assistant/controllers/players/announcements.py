"""
Announcements Mixin for the Player Controller.

Handles playback of announcements (such as TTS messages) on a player: preparing the
player, handing it the announcement, waiting for it to finish and restoring whatever
the player was doing before.

This module provides the AnnouncementsMixin class which is inherited by
PlayerController to add announcement capabilities. The audio itself is rendered and
served by the streams controller (see controllers/streams/announcements.py).
"""

from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from math import ceil
from typing import TYPE_CHECKING, cast

from music_assistant_models.auth import Scope
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import (
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
)
from music_assistant_models.errors import PlayerCommandFailed, ResourceBusyError
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    ANNOUNCE_ALERT_FILE,
    ATTR_ANNOUNCEMENT_HELD_QUEUE,
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    ATTR_IDLE_SINCE,
    CONF_ANNOUNCE_TTS_ENGINE,
    CONF_ENTRY_ANNOUNCE_VOLUME,
    CONF_ENTRY_ANNOUNCE_VOLUME_MAX,
    CONF_ENTRY_ANNOUNCE_VOLUME_MIN,
    CONF_ENTRY_ANNOUNCE_VOLUME_STRATEGY,
    CONF_ENTRY_TTS_PRE_ANNOUNCE,
    CONF_PRE_ANNOUNCE_CHIME_URL,
)
from music_assistant.controllers.streams.announcements import MAX_CLIP_SECONDS
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.api import api_command
from music_assistant.helpers.plugin_engines import (
    engine_display_name,
    get_tts_engines,
    resolve_tts_engine,
    resolve_tts_engine_setting,
)
from music_assistant.helpers.tts import (
    query_tts_engine_with_language_fallback,
    resolve_tts_stream_path,
)
from music_assistant.helpers.util import TaskManager, validate_announcement_chime_url
from music_assistant.models.player import Player
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    NativeAnnouncementUnavailable,
    PlayerProtocol,
)

from .base import _PlayerControllerBase
from .constants import PlayerLockPurpose, SwitchedOffAction
from .helpers import AnnounceData, handle_player_command

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence

    from music_assistant.controllers.streams.announcements import AnnouncementRender

# the caller waits for this command and it holds the player's playback lock while it runs,
# so a wedged engine must give up well before the generic (background) engine timeout
ANNOUNCEMENT_TTS_TIMEOUT = 30
# how long the announcement of a group waits for a member to stop what it plays: a receiver on
# an input may never report a stop, which must not keep the clip from the other members
MEMBER_STOP_TIMEOUT = 3


@dataclass(frozen=True, slots=True)
class _RestorePoint:
    """The state of a player before the default implementation plays an announcement on it."""

    state: PlaybackState
    # whether the player was powered, always True for a player without power control
    power: bool
    # player id of the sync leader the player was synced to
    synced_to: str | None
    # the group player the player was a member of
    group: Player | None
    # the protocol of the group player that plays on without the player and keeps it
    lending_group: PlayerProtocol | None
    # player ids of the members the player leads, which leave it for the clip
    members: list[str]
    source: str | None
    media: PlayerMedia | None
    # name of the media the player was playing (for logging)
    media_name: str | None
    # whether playback is resumed after the clip
    restore_playback: bool
    source_session_id: str | None = None
    # filled while the players are unmuted and the temporary volume is applied: the
    # previous volume level per player id and the ids of the players that were muted
    volumes: dict[str, int] = field(default_factory=dict)
    muted: set[str] = field(default_factory=set)


class AnnouncementsMixin(_PlayerControllerBase):
    """
    Mixin class providing announcement playback for PlayerController.

    Handles:
    - Resolving the pre-announce chime and announcement volume from configuration
    - Forwarding a group announcement to its individual members, when they can start it together
    - Native announcement support (on the own protocol of a player or an audio protocol)
    - The fallback implementation for players without native support
    """

    @api_command("players/cmd/play_announcement", required_scope=Scope.PLAYERS_CONTROL)
    @handle_player_command(switched_off=SwitchedOffAction.RUN)
    async def play_announcement(
        self,
        player_id: str,
        url: str | None = None,
        pre_announce: bool | None = None,
        volume_level: int | None = None,
        pre_announce_url: str | None = None,
        message: str | None = None,
        tts_engine: str | None = None,
        language: str | None = None,
    ) -> None:
        """
        Handle playback of an announcement on given player.

        Provide either a url to play or a message to speak, not both.

        :param player_id: Player ID of the player to handle the command.
        :param url: URL of the announcement to play.
        :param pre_announce: Optional bool if pre-announce should be used.
        :param volume_level: Optional volume level to set for the announcement.
        :param pre_announce_url: Optional custom URL to use for the pre-announce chime.
        :param message: Text to speak as the announcement, rendered by a TTS engine.
        :param tts_engine: Optional uid of the TTS engine to speak the message,
            defaults to the engine configured on the player controller.
        :param language: Optional language code to speak the message in (e.g. 'nl-NL'),
            omit to let the engine speak in the language it is configured for.
        """
        player = self.get_player(player_id, True)
        assert player is not None  # for type checking
        if not url and not message:
            raise PlayerCommandFailed("Either a url or a message is required.")
        if url and message:
            raise PlayerCommandFailed("Provide either a url or a message, not both.")
        if tts_engine and not message:
            raise PlayerCommandFailed("A tts_engine can only be used to speak a message.")
        if language and not message:
            raise PlayerCommandFailed("A language can only be used to speak a message.")
        if url and not url.startswith("http"):
            raise PlayerCommandFailed("Only URLs are supported for announcements")
        if pre_announce_url and not validate_announcement_chime_url(pre_announce_url):
            raise PlayerCommandFailed("Invalid pre-announce chime URL specified.")
        # a player switched off at its power control is powered on for the announcement (and
        # then stays on), before the lock is taken: waiting for it to start up takes far
        # longer than other commands wait for the lock
        player = await self._power_on_switched_off_player(player.player_id)
        announce_data: AnnounceData | None = None
        build_announce_data = partial(
            self._build_announce_data,
            player_id,
            url,
            message,
            tts_engine,
            language,
            pre_announce,
            pre_announce_url,
        )
        skip_native = False
        renderer = self.mass.streams.announcement_renderer
        # the audio of an announcement that was first tried in place
        tried_render: AnnouncementRender | None = None
        try:
            if self._announces_in_place(player, volume_level):
                # A player that plays the clip in place stays in its group, so it takes its
                # own lock alone and announcements to several members of one group play
                # together. A spoken message is rendered under the lock, which keeps
                # announcements to one player in the order requested.
                async with self.get_player_lock(player.player_id, PlayerLockPurpose.PLAYBACK):
                    announce_data = await build_announce_data()
                    # kept, so the path below plays the audio that is rendered already
                    tried_render = renderer.acquire(announce_data)
                    try:
                        if await self._run_announcement(
                            player, announce_data, volume_level, native_only=True
                        ):
                            return
                    except NativeAnnouncementUnavailable as err:
                        self.logger.info(
                            "Announcement to player %s - %s, using the default implementation",
                            player.name,
                            err,
                        )
                        skip_native = True
                # it lost that route while the audio was prepared, so it is played below,
                # with the group's lock taken before its own again
            # A member's announcement detaches it from its (sync)group and joins it back
            # afterwards, which takes the group's lock - so that one is taken before the
            # member's own (see get_group_and_player_lock). A spoken message is rendered
            # under the lock as well, which keeps announcements to one player in the order
            # requested.
            async with (
                self._announcement_locks(player),
                self._announcement_playback_locks(player),
            ):
                if announce_data is None:
                    announce_data = await build_announce_data()
                await self._run_announcement(
                    player, announce_data, volume_level, skip_native=skip_native
                )
        finally:
            if tried_render is not None:
                await renderer.release(tried_render)

    @api_command("players/tts_engines", required_scope=Scope.PLAYERS_CONTROL)
    async def get_announcement_tts_engines(self) -> list[dict[str, str]]:
        """Return the TTS engines that can speak an announcement."""
        return [
            {"uid": engine.uid, "name": engine_display_name(engine)}
            for engine in await get_tts_engines(self.mass)
        ]

    def get_announcement_volume(self, player_id: str, volume_override: int | None) -> int | None:
        """
        Get the (player specific) volume for a announcement.

        :param player_id: The player the announcement is played on.
        :param volume_override: Volume level that overrides the configured strategy.
        """
        player = self.get_player(player_id)
        volume_strategy = self.mass.config.get_player_value(
            player_id,
            CONF_ENTRY_ANNOUNCE_VOLUME_STRATEGY.key,
            None,
        )
        if volume_strategy is None and player is not None:
            volume_strategy = self.get_default_announcement_volume_strategy(player)
        volume_strategy_volume = self.mass.config.get_player_value(
            player_id,
            CONF_ENTRY_ANNOUNCE_VOLUME.key,
            CONF_ENTRY_ANNOUNCE_VOLUME.default_value,
        )
        volume_level = volume_override
        if volume_strategy == "none" and volume_override is None:
            # an explicit override is honoured even under 'none', so a per-announcement
            # level still applies
            return None
        if volume_level is None and volume_strategy == "absolute":
            volume_level = int(cast("float", volume_strategy_volume))
        elif volume_level is None and volume_strategy == "relative":
            if player and player.volume_level is not None:
                volume_level = int(player.volume_level + cast("float", volume_strategy_volume))
        elif volume_level is None and volume_strategy == "percentual":
            if player and player.volume_level is not None:
                percentual = (player.volume_level / 100) * cast("float", volume_strategy_volume)
                volume_level = int(player.volume_level + percentual)
        if volume_level is not None:
            announce_volume_min = cast(
                "float",
                self.mass.config.get_player_value(
                    player_id,
                    CONF_ENTRY_ANNOUNCE_VOLUME_MIN.key,
                    CONF_ENTRY_ANNOUNCE_VOLUME_MIN.default_value,
                ),
            )
            volume_level = max(int(announce_volume_min), volume_level)
            announce_volume_max = cast(
                "float",
                self.mass.config.get_player_value(
                    player_id,
                    CONF_ENTRY_ANNOUNCE_VOLUME_MAX.key,
                    CONF_ENTRY_ANNOUNCE_VOLUME_MAX.default_value,
                ),
            )
            volume_level = min(int(announce_volume_max), volume_level)
        return None if volume_level is None else int(volume_level)

    def get_default_announcement_volume_strategy(self, player: Player) -> str:
        """
        Return the announcement volume strategy a player uses when none is configured.

        :param player: The player an announcement would be played on.
        """
        if self.announce_output_supports_volume(player):
            return cast("str", CONF_ENTRY_ANNOUNCE_VOLUME_STRATEGY.default_value)
        # the announcement route ignores the level, so no adjustment by default: the
        # player never gets an untunable bump
        return "none"

    def announce_output_supports_volume(self, player: Player) -> bool:
        """
        Return True if the player's announcement route can apply a requested volume.

        Resolves the output that would announce for the player: its own native handler, an
        active linked output, or the builtin fallback when nothing announces natively. The
        fallback always applies the level via the device volume.

        :param player: The player an announcement would be played on.
        """
        announce_player = self._resolve_announce_player(player)
        if announce_player is None:
            return True
        return self._native_route_takes_volume(player, announce_player)

    async def _run_announcement(
        self,
        player: Player,
        announce_data: AnnounceData,
        volume_level: int | None,
        *,
        native_only: bool = False,
        skip_native: bool = False,
        announce_through: PlayerProtocol | None = None,
    ) -> bool:
        """
        Play an announcement on a player whose playback lock the caller holds.

        :param player: The player the announcement is played on.
        :param announce_data: The announcement to play.
        :param volume_level: Optional volume level override for the announcement.
        :param native_only: Skip the announcement instead of using the default implementation
            when the player does not announce in place (any more), see _announces_in_place.
            Set when the caller holds the player's lock without its group's, which the default
            implementation needs first.
        :param announce_through: The protocol of the player that plays the announcement
            natively, as its group picked it for an announcement of the group. Without it,
            the player picks the protocol itself (see _resolve_announce_player).
        :param skip_native: Use the default implementation, also when the player announces
            natively. Set when the player could not play this announcement natively.
        :return: Whether the announcement played; False only when native_only skipped it.
        :raises NativeAnnouncementUnavailable: When native_only is set and the player could
            not play the announcement natively after all.
        """
        # Register right away, so the audio is (nearly always fully) rendered by the time
        # the player is ready for it. The render is shared by everything that consumes
        # this announcement, including all members of a group.
        render = self.mass.streams.announcement_renderer.register(player.player_id, announce_data)
        try:
            # mark announcement_in_progress on player
            player.extra_data[ATTR_ANNOUNCEMENT_IN_PROGRESS] = True
            if player.type == PlayerType.GROUP:
                # the output that announces for a member is resolved once the audio is
                # there, so the decision below is taken on the state the members act on
                await self._wait_for_announcement_audio(render)
                # a group announcement is only handed to the individual members when the output
                # that would announce for each member can line up its start with the others.
                # Members that cannot would be heard out of step, so such a group plays the clip
                # through its own (synchronized) stream instead.
                members = self._members_announcing_in_step(player, volume_level)
                if members is not None:
                    if await self._announce_through_members(
                        player, members, announce_data, volume_level
                    ):
                        return True
                    # no member played it after all, so the group plays it through its
                    # own stream
                    self.logger.info(
                        "Announcement to player %s - none of its members played it, "
                        "using the default implementation",
                        player.name,
                    )
                    skip_native = True
            url = announce_data["announcement_url"]
            self.logger.info(
                "Playback announcement to player %s (with pre-announce: %s): %s",
                player.name,
                announce_data["pre_announce"],
                url,
            )
            announce_player = (
                None
                if skip_native
                else await self._resolve_ready_announce_player(
                    player, render, volume_level, announce_through
                )
            )
            if native_only and (
                announce_player is None
                or AnnouncementFeature.COORDINATES_START
                not in announce_player.announcement_features
            ):
                # the player was judged on the state it had before its own lock was
                # taken, so a native route it lost meanwhile is not made up for here
                return False
            # create a PlayerMedia object for the announcement so
            # we can send a regular play-media call downstream
            announce_data["announce_player_id"] = (
                announce_player.protocol_id if announce_player else None
            )
            announcement = PlayerMedia(
                uri=self.mass.streams.get_announcement_url(player.player_id),
                media_type=MediaType.ANNOUNCEMENT,
                title="Announcement",
                custom_data=dict(announce_data),
            )
            # handle native announce support (the own protocol or an audio protocol)
            if announce_player is not None:
                try:
                    await self._play_native_announcement(
                        player, announce_player, announcement, volume_level
                    )
                except NativeAnnouncementUnavailable as err:
                    if native_only:
                        # the default implementation needs the group's lock first
                        raise
                    self.logger.info(
                        "Announcement to player %s - %s, using the default implementation",
                        player.name,
                        err,
                    )
                    # the player itself fetches the clip now
                    announce_data["announce_player_id"] = None
                    announcement.custom_data = dict(announce_data)
                else:
                    return True
            # use fallback/default implementation. The other group or leader that its members
            # play with, or a player that plays through one of them, is held as well, so a stop of
            # that one during the clip comes after its music plays again, and is not undone by it
            async with (
                self.get_playback_locks(player.player_id, *held_ids)
                if (held_ids := self._ids_to_hold_for_members(player))
                else nullcontext()
            ):
                await self._play_announcement(player, announcement, volume_level)
            return True
        finally:
            await self._end_announcement(player, render)

    async def _announce_through_members(
        self,
        group_player: Player,
        members: list[tuple[Player, PlayerProtocol]],
        announce_data: AnnounceData,
        volume_level: int | None,
    ) -> bool:
        """
        Play a group's announcement on each of its members, through the protocol picked for it.

        :param group_player: The group player the announcement is played on.
        :param members: The members with the protocol each plays the announcement through,
            see _members_announcing_in_step.
        :param announce_data: The announcement to play.
        :param volume_level: Optional volume level override for the announcement.
        :return: Whether a member played it; False when none did, so the group still has to.
        """
        # forward the request to each individual player, with the output that
        # was picked for it
        member_data = announce_data.copy()
        member_data["group_player_id"] = group_player.player_id
        skipped: set[str] = set()
        async with TaskManager(self.mass) as tg:
            for member, member_announce_player in members:
                tg.create_task(
                    self._run_member_announcement(
                        member,
                        member_announce_player,
                        member_data.copy(),
                        volume_level,
                        skipped,
                    )
                )
        return not members or len(skipped) < len(members)

    async def _end_announcement(self, player: Player, render: AnnouncementRender) -> None:
        """Release what an announcement held on the player, also when it failed."""
        self._release_announced_player(
            player, player.extra_data.pop(ATTR_ANNOUNCEMENT_HELD_QUEUE, None)
        )
        await self.mass.streams.announcement_renderer.unregister(player.player_id, render)

    def _release_announced_player(self, player: Player, held_queue_id: str | None = None) -> None:
        """
        Let a player and its queue go on after an announcement.

        :param player: The player that played the announcement.
        :param held_queue_id: The queue the player was published as playing for, if any.
        """
        # Cleared after restore finishes: a resume during the announcement still needs the
        # position the queue was stopped at while this is set.
        player.extra_data[ATTR_ANNOUNCEMENT_IN_PROGRESS] = False
        if held_queue_id is not None:
            self._release_held_queue(player, held_queue_id)
        if held_queue_id != self.mass.player_queues.queue_id_for(player.player_id):
            # the queue of the player followed its player again too, held or not
            self.mass.player_queues.release_after_announcement(
                self.mass.player_queues.queue_id_for(player.player_id)
            )
        # the idle power off counts from here, also after a native announcement that
        # leaves the playback state as it was
        player.extra_data.pop(ATTR_IDLE_SINCE, None)

    async def _run_member_announcement(
        self,
        member: Player,
        announce_player: PlayerProtocol,
        announce_data: AnnounceData,
        volume_level: int | None,
        skipped: set[str],
    ) -> None:
        """
        Play a group's announcement on one of its members, under the member's own lock.

        The group's lock is held by the announcement fanning out to its members and is not
        re-entrant in the task this runs in, so only the member's own lock is taken here.

        :param member: The group member the announcement is played on.
        :param announce_player: The protocol of the member the group picked to play it.
        :param announce_data: The announcement to play.
        :param volume_level: Optional volume level override for the announcement.
        :param skipped: Set that is filled in-place with the id of the member when it did
            not play the announcement: it no longer announces natively, or could not after
            all.
        """
        async with self.get_player_lock(member.player_id, PlayerLockPurpose.PLAYBACK):
            try:
                if await self._run_announcement(
                    member,
                    announce_data,
                    volume_level,
                    native_only=True,
                    announce_through=announce_player,
                ):
                    return
                reason = "the player no longer announces natively"
            except NativeAnnouncementUnavailable as err:
                reason = str(err)
            skipped.add(member.player_id)
            self.logger.warning("Announcement to player %s - %s, skipping it", member.name, reason)

    def _leaves_native_route_for_volume(
        self, player: Player, announce_player: PlayerProtocol, volume_level: int | None
    ) -> bool:
        """
        Return True if the builtin path should apply a requested volume the native route drops.

        Only reports True when the builtin path can actually apply the level: leaving the
        native route (which at least ducks) is pointless when the volume cannot be set and
        restored anyway.

        :param player: The player the announcement is played on.
        :param announce_player: The protocol of the player that announces natively.
        :param volume_level: Optional volume level override for the announcement.
        """
        if AnnouncementFeature.SUPPORTS_VOLUME in announce_player.announcement_features:
            return False
        if self.get_announcement_volume(player.player_id, volume_level) is None:
            return False
        return player.volume_control != PLAYER_CONTROL_NONE and player.volume_level is not None

    def _resolve_announce_player(self, player: Player) -> PlayerProtocol | None:
        """
        Return the protocol of a player that plays an announcement on it natively.

        Returns None when nothing in the chain announces natively, so the caller has to
        fall back to the default implementation.

        :param player: The player the announcement is played on.
        """
        return next(self._announcing_protocols(player), None)

    def _announcing_protocols(self, player: Player) -> Iterator[PlayerProtocol]:
        """
        Yield the protocols of a player that play an announcement natively, the preferred first.

        An announcement on the player itself goes to the first one. That of its group goes
        to one that lines up its start with the other members, see
        _members_announcing_in_step.

        :param player: The player the announcement is played on.
        """
        own = player.own_protocol
        if own is not None and PlayerFeature.PLAY_ANNOUNCEMENT in own.supported_features:
            # The device's own announcement handler is built for exactly this and
            # overlays the clip on whatever the speaker is playing - including the
            # stream an audio protocol renders into it (e.g. Sonos audioClip while
            # the Sonos plays through its AirPlay protocol), so it wins for an
            # announcement on the player itself.
            yield own
        if announce_player := self._get_control_target(
            player,
            required_feature=PlayerFeature.PLAY_ANNOUNCEMENT,
            require_active=True,
        ):
            # Without a native handler the output that is ACTIVELY rendering announces:
            # the announcement rides the same audio path as the music (mixed into
            # that live stream, in sync with the rest of the group) instead of a
            # second mechanism firing beside the playback.
            yield announce_player
        if (
            (output := player.resolve_output_protocol())
            and (underlying_id := output.underlying_protocol_id)
            and (underlying := player.attached_protocols.get(underlying_id))
            and PlayerFeature.PLAY_ANNOUNCEMENT in underlying.supported_features
        ):
            # The active output is a bridge (e.g. Sendspin over AirPlay) that streams
            # through the output it rides on, so that output mixes the clip into it.
            yield underlying
        if player.playback_state != PlaybackState.PLAYING:
            # An idle player may announce through any audio protocol. A
            # PLAYING player deliberately gets no such fallback: routing to
            # an idle audio protocol (e.g. the AirPlay protocol of a WiiM
            # playing natively) would seize the device from the active
            # output, with nothing restoring that playback afterwards.
            # The pick is deliberately not published as the active output
            # protocol: the player would then mirror that protocol's playback
            # state, report PLAYING for the length of the clip and so fail
            # the check above on the next announcement.
            idle_announce_player = self._get_control_target(
                player,
                required_feature=PlayerFeature.PLAY_ANNOUNCEMENT,
                require_active=False,
            )
            if idle_announce_player is not None:
                yield idle_announce_player

    async def _resolve_ready_announce_player(
        self,
        player: Player,
        render: AnnouncementRender,
        volume_level: int | None,
        announce_player: PlayerProtocol | None = None,
    ) -> PlayerProtocol | None:
        """
        Return the protocol that plays the announcement natively, once its audio is ready.

        Returns None when nothing in the chain announces natively (any more), so the
        caller has to fall back to the default implementation.

        :param player: The player the announcement is played on.
        :param render: The announcement audio being rendered.
        :param volume_level: Optional volume level override for the announcement.
        :param announce_player: The protocol the group of the player picked to play the
            announcement of the group, None for the one the player picks itself.
        :raises PlayerCommandFailed: When the announcement has no audio to play.
        """
        if announce_player is None:
            announce_player = self._resolve_announce_player(player)
        if announce_player is None:
            return None
        # hand the url to the player as soon as there is audio to serve from;
        # its exact length is resolved further downstream, while it plays
        await self._wait_for_announcement_audio(render)
        if PlayerFeature.PLAY_ANNOUNCEMENT not in announce_player.supported_features:
            # Rendering the audio can take a while. An output that announces by mixing
            # the clip into what it is already playing stops offering the feature once
            # that playback ended, and the default implementation takes over.
            return None
        if self._leaves_native_route_for_volume(player, announce_player, volume_level):
            # the native route ignores a requested volume, so use the builtin path
            # instead, which applies the level through the device volume
            return None
        return announce_player

    async def _build_announce_data(
        self,
        player_id: str,
        url: str | None,
        message: str | None,
        tts_engine: str | None,
        language: str | None,
        pre_announce: bool | None,
        pre_announce_url: str | None,
    ) -> AnnounceData:
        """
        Return the announcement to play on a player, with a message spoken into audio.

        :param player_id: The player the announcement is played on.
        :param url: URL of the announcement to play, None when a message is spoken.
        :param message: Text to speak as the announcement, None when a url is played.
        :param tts_engine: Optional uid of the TTS engine to speak the message.
        :param language: Optional language code to speak the message in.
        :param pre_announce: Optional bool if pre-announce should be used, defaults to the
            player config for speech.
        :param pre_announce_url: Optional custom URL to use for the pre-announce chime,
            defaults to the one of the player config or the global one.
        """
        # a spoken message is rendered up front so everything below - including each
        # member of a group - plays the resulting audio instead of speaking the text again
        is_speech = bool(message)
        if message:
            url = await self._render_announcement_message(message, tts_engine, language)
        assert url is not None  # for type checking
        # determine pre-announce from (group)player config
        if pre_announce is None and (is_speech or "tts" in url):
            conf_pre_announce = self.mass.config.get_player_value(
                player_id,
                CONF_ENTRY_TTS_PRE_ANNOUNCE.key,
                CONF_ENTRY_TTS_PRE_ANNOUNCE.default_value,
            )
            pre_announce = cast("bool", conf_pre_announce)
        if pre_announce_url is None:
            if conf_pre_announce_url := self.mass.config.get_player_value(
                player_id,
                CONF_PRE_ANNOUNCE_CHIME_URL,
            ):
                # player default custom chime url
                pre_announce_url = cast("str", conf_pre_announce_url)
            else:
                # use global default chime url
                pre_announce_url = ANNOUNCE_ALERT_FILE
        return AnnounceData(
            announcement_url=url,
            pre_announce=bool(pre_announce),
            pre_announce_url=pre_announce_url,
            # filled in once the player that fetches the stream is known
            announce_player_id=None,
        )

    async def _render_announcement_message(
        self, message: str, tts_engine: str | None, language: str | None
    ) -> str:
        """
        Speak a message through a TTS engine and return the url of the resulting audio.

        :param message: The text to speak.
        :param tts_engine: Optional uid of the engine to use, defaults to the configured one.
        :param language: Optional language to speak the message in, omit to let the
            engine speak in the language it is configured for.
        """
        if tts_engine:
            engine = await resolve_tts_engine(self.mass, tts_engine)
            if engine is None:
                raise PlayerCommandFailed(
                    f"TTS engine '{tts_engine}' is not available.",
                    translation_key="tts_engine_unavailable",
                    translation_owner=self.translation_owner,
                )
        else:
            engine = await resolve_tts_engine_setting(
                self.mass,
                self.mass.config.get_raw_core_config_value(self.domain, CONF_ANNOUNCE_TTS_ENGINE),
            )
            if engine is None:
                raise PlayerCommandFailed(
                    "No text-to-speech engine is available.",
                    translation_key="tts_engine_unavailable",
                    translation_owner=self.translation_owner,
                )
        stream_details = await query_tts_engine_with_language_fallback(
            engine,
            message,
            language,
            timeout=ANNOUNCEMENT_TTS_TIMEOUT,
            logger=self.logger,
        )
        path, _ = await resolve_tts_stream_path(engine, stream_details)
        if not path.startswith("http"):
            # a group announcement is forwarded to each member through this same command,
            # whose url guard only accepts http - so a clip rendered to disk never gets past it
            raise PlayerCommandFailed(
                f"TTS engine '{engine.uid}' rendered the message to a local file. "
                "Announcements need an engine that serves its audio over http."
            )
        return path

    async def _play_native_announcement(
        self,
        player: Player,
        announce_player: PlayerProtocol,
        announcement: PlayerMedia,
        volume_level: int | None,
    ) -> None:
        """
        Hand an announcement to a player that plays it natively.

        :param player: The player the announcement is played on.
        :param announce_player: The protocol of the player that plays the announcement.
        :param announcement: The announcement to play.
        :param volume_level: Optional volume level override for the announcement.
        """
        # an announcement is always meant to be heard, so a deliberate mute is lifted for
        # its duration. this happens before the announcement volume is resolved below,
        # since a fake mute control parks the player at volume 0 to mute it.
        # in case of a group player, this covers all its members; a player that leads
        # others only announces on itself.
        muted_players = [
            muted_player
            for member_id in self._announcement_audience(player)
            if (muted_player := self.get_player(member_id)) and muted_player.volume_muted
        ]
        try:
            async with TaskManager(self.mass) as tg:
                for muted_player in muted_players:
                    tg.create_task(self._set_announcement_mute(muted_player, False))
            announcement_volume = self.get_announcement_volume(player.player_id, volume_level)
            if announcement_volume is not None and not self._native_route_takes_volume(
                player, announce_player
            ):
                # the player's volume control is left alone: it may serve other sources besides
                # this player (such as a receiver a TV plays through)
                self.logger.info(
                    "Announcement to player %s - its volume can not be adjusted for the "
                    "announcement, ignoring volume %s",
                    player.name,
                    announcement_volume,
                )
                announcement_volume = None
            await announce_player.play_announcement(announcement, announcement_volume)
        finally:
            # the provider only returns once the announcement finished playing
            async with TaskManager(self.mass) as tg:
                for muted_player in muted_players:
                    tg.create_task(self._set_announcement_mute(muted_player, True))

    async def _play_announcement(
        self,
        player: Player,
        announcement: PlayerMedia,
        volume_level: int | None = None,
    ) -> None:
        """
        Handle (default/fallback) implementation of the play announcement feature.

        This default implementation will;
        - stop playback of the current media (if needed)
        - power on the player (if needed)
        - raise the volume a bit
        - play the announcement (from given url)
        - wait for the player to finish playing
        - restore the previous power and volume
        - restore playback (if needed and if possible)

        The members of a group that plays nothing get back what they played on their own.

        This default implementation is used when the player (provider) has no native
        support for the PLAY_ANNOUNCEMENT feature, or when its native route ignores a
        requested volume (see AnnouncementFeature.SUPPORTS_VOLUME) and a level is wanted.
        """
        restore_point = self._capture_restore_point(player)
        # the players that were stopped to end what the members of the group played
        freed_members: list[tuple[Player, _RestorePoint]] = []
        # everything from here on alters the player state, so the restore in the finally
        # block must run even when the announcement itself fails halfway through
        try:
            if player.type == PlayerType.GROUP and not restore_point.restore_playback:
                # a group that plays on after the clip takes its members along. The user of the
                # group may lack access to its members, whose own music is not left stopped
                with system_auth_context():
                    await self._free_members_for_announcement(player, freed_members)
            await self._prepare_for_announcement(player, restore_point, volume_level)
            # play the announcement
            self.logger.debug(
                "Announcement to player %s - playing the announcement on the player...",
                player.name,
            )
            render = (
                self.mass.streams.announcement_renderer.get(
                    cast("AnnounceData", announcement.custom_data)
                )
                if announcement.custom_data
                else None
            )
            if render is not None:
                # the render has been filling while the player was prepared above; an
                # announcement without audio fails here, and the restore below still runs
                await self._wait_for_announcement_audio(render)
            await self._handle_play_media(player.player_id, announcement)
            # wait for the player(s) to play
            await self._wait_for_playback_state(player, PlaybackState.PLAYING, 10, minimal_time=0.1)
            playback_started = time.time()
            # wait for the player to stop playing
            duration = float(announcement.duration) if announcement.duration else None
            if duration is None and render is not None:
                # the render knows the exact length of the audio it produced
                duration = await render.wait_finished()
                if duration:
                    announcement.duration = ceil(duration)
            if duration is None:
                # length unknown (e.g. the source stalled): wait for the player to report it
                # finished, bounded by the longest clip an announcement can produce
                await self._wait_for_playback_state(
                    player, PlaybackState.IDLE, timeout=MAX_CLIP_SECONDS + 10
                )
            else:
                # waiting for the length above already consumed part of the announcement
                elapsed = time.time() - playback_started
                await self._wait_for_playback_state(
                    player,
                    PlaybackState.IDLE,
                    timeout=max(duration + 10 - elapsed, 1),
                    minimal_time=max(duration + 2 - elapsed, 0),
                )
        finally:
            try:
                await self._restore_after_announcement(player, restore_point)
                if freed_members:
                    with system_auth_context():
                        await self._restore_members_after_announcement(player, freed_members)
            finally:
                for member, _ in freed_members:
                    self._release_announced_player(member)

    def _capture_restore_point(self, player: Player) -> _RestorePoint:
        """Return the state of the player that is restored after an announcement."""
        prev_state = player.playback_state
        # A player without power control has no power state to restore, so it counts as
        # powered here - otherwise the restore below would be skipped altogether for it,
        # leaving the player ungrouped from its (sync)group.
        prev_power = (
            player.power_control == PLAYER_CONTROL_NONE
            or bool(player.powered)
            or prev_state != PlaybackState.IDLE
        )
        prev_synced_to = player.synced_to
        prev_group = self.get_player(player.active_group) if player.active_group else None
        if prev_group and player.player_id not in prev_group.group_members:
            # it fell out of the playback of the group, which plays on without it
            prev_group = None
        # a group with fixed members may play on without the player for the clip, and keep it
        lending_group = (
            group_protocol
            if prev_group
            and player.player_id in prev_group.static_group_members
            and (group_protocol := prev_group.own_protocol)
            and group_protocol.lets_out_for_announcement(player.player_id)
            else None
        )
        # a player that leads others plays the announcement alone: its members leave it
        # for the clip and join it again afterwards
        prev_members = (
            [member_id for member_id in player.group_members if member_id != player.player_id]
            if player.type != PlayerType.GROUP and not (prev_synced_to or prev_group)
            else []
        )
        prev_source = player.active_source
        session = self.audio_sources.get(player.player_id)
        prev_media = player.current_media
        prev_media_name = prev_media.title or prev_media.uri if prev_media else None
        # An announcement is transient: a player that is still busy with an earlier
        # announcement holds no user content, so there is nothing to restore for it.
        # The raw media attribute is read here (instead of player.current_media, which
        # reports the active queue item) since it tells what the device is playing.
        device_media = (
            output_protocol.current_media
            if (output_protocol := player.resolve_output_protocol())
            else None
        )
        restore_playback = prev_state == PlaybackState.PLAYING and not (
            device_media is not None and device_media.media_type == MediaType.ANNOUNCEMENT
        )
        return _RestorePoint(
            state=prev_state,
            power=prev_power,
            synced_to=prev_synced_to,
            group=prev_group,
            lending_group=lending_group,
            members=prev_members,
            source=prev_source,
            source_session_id=session.playback_session_id if session else None,
            media=prev_media,
            media_name=prev_media_name,
            restore_playback=restore_playback,
        )

    async def _free_for_announcement(
        self, player: Player, restore_point: _RestorePoint, *, for_group: bool = False
    ) -> None:
        """
        Stop what a player plays and take it out of its group, for an announcement.

        :param player: The player to free up.
        :param restore_point: The state of the player before the announcement.
        :param for_group: Whether the player plays the announcement as a member of a group
            player, which needs to see the player stop.
        """
        if restore_point.lending_group is not None:
            self.logger.debug(
                "Announcement to player %s - taking it out of the playback of group player %s...",
                player.name,
                restore_point.lending_group.display_name,
            )
            await restore_point.lending_group.take_out_for_announcement(player.player_id)
        elif restore_point.synced_to:
            # ungroup player if its currently synced
            self.logger.debug(
                "Announcement to player %s - ungrouping player from %s...",
                player.name,
                restore_point.synced_to,
            )
            await self.cmd_ungroup(player.player_id)
        elif restore_point.group:
            # if the player is part of a group player, we need to ungroup it
            if PlayerFeature.SET_MEMBERS in restore_point.group.supported_features:
                self.logger.debug(
                    "Announcement to player %s - ungrouping from group player %s...",
                    player.name,
                    restore_point.group.name,
                )
                await self.cmd_set_members(
                    restore_point.group.player_id, player_ids_to_remove=[player.player_id]
                )
            else:
                # if the player is part of a group player that does not support ungrouping,
                # we need to power off the groupplayer instead
                self.logger.debug(
                    "Announcement to player %s - turning off group player %s...",
                    player.name,
                    restore_point.group.name,
                )
                await self._handle_cmd_power(restore_point.group.player_id, False)
        elif restore_point.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            # normal/standalone player: stop player if its currently playing
            self.logger.debug(
                "Announcement to player %s - stop existing content (%s)...",
                player.name,
                restore_point.media_name,
            )
            # Stop the queue (not just the device) so resume_pos is saved.
            # _handle_stop skips the user permission check on this internal path.
            if active_queue := self.get_active_queue(player):
                if restore_point.state == PlaybackState.PLAYING and not for_group:
                    # set before the stop, so the player never publishes the stop of the device
                    player.extra_data[ATTR_ANNOUNCEMENT_HELD_QUEUE] = active_queue.queue_id
                await self.mass.player_queues._handle_stop(active_queue.queue_id)
                held = self.mass.player_queues.hold_for_announcement(active_queue.queue_id)
                if held and not for_group:
                    player.extra_data[ATTR_ANNOUNCEMENT_HELD_QUEUE] = active_queue.queue_id
                    player.update_state(force_update=True)
                elif player.extra_data.pop(ATTR_ANNOUNCEMENT_HELD_QUEUE, None) is not None:
                    player.update_state(force_update=True)
            else:
                if restore_point.restore_playback and restore_point.source_session_id:
                    await self._pause_source_for_announcement(player)
                await self._handle_cmd_stop(player.player_id)
            # wait for the player to stop
            await self._wait_for_playback_state(
                player, PlaybackState.IDLE, MEMBER_STOP_TIMEOUT if for_group else 10, 0.4
            )
        if restore_point.members:
            # members play what their leader plays, so they leave it for the clip - after
            # the stop above, which stopped the whole group at once
            self.logger.debug(
                "Announcement to player %s - ungrouping its members %s...",
                player.name,
                restore_point.members,
            )
            await self.cmd_set_members(player.player_id, player_ids_to_remove=restore_point.members)

    async def _prepare_for_announcement(
        self, player: Player, restore_point: _RestorePoint, volume_level: int | None
    ) -> None:
        """
        Free up the player for an announcement and apply the temporary announcement volume.

        :param player: The player the announcement will be played on.
        :param restore_point: The state of the player before the announcement. Its volumes
            and muted are filled in-place, so the caller can restore them even if this call
            fails.
        :param volume_level: Optional volume level override for the announcement.
        """
        await self._free_for_announcement(player, restore_point)
        # unmute and adjust volume if needed
        # in case of a group player, we need to do this for all its members
        async with TaskManager(self.mass) as tg:
            for volume_player_id in self._announcement_audience(player):
                if not (volume_player := self.get_player(volume_player_id)):
                    continue
                if volume_player.offline_by_power_control:
                    # a member that is switched off does not play the announcement
                    continue
                # catch any players that have a different source active
                if (
                    volume_player.active_source
                    not in (
                        player.active_source,
                        volume_player.player_id,
                        self.mass.player_queues.queue_id_for(volume_player.player_id),
                        None,
                    )
                    and volume_player.playback_state == PlaybackState.PLAYING
                ):
                    self.logger.warning(
                        "Detected announcement to playergroup %s while group member %s is playing "
                        "other content, this may lead to unexpected behavior.",
                        player.name,
                        volume_player.name,
                    )
                    tg.create_task(self._handle_cmd_stop(volume_player.player_id))
                tg.create_task(
                    self._unmute_and_set_announcement_volume(
                        volume_player, volume_level, restore_point.volumes, restore_point.muted
                    )
                )

    @asynccontextmanager
    async def _announcement_locks(self, player: Player) -> AsyncIterator[None]:
        """
        Wait for other announcements on a player or its members, and hold off later ones.

        Enter it before taking any playback lock.

        :param player: The player the announcement is played on.
        """
        player_ids = {player.player_id, *(x.player_id for x in self.iter_group_members(player))}
        async with AsyncExitStack() as stack:
            # in a fixed order, so two announcements never wait for each other
            for player_id in sorted(player_ids):
                await stack.enter_async_context(
                    self.get_player_lock(player_id, PlayerLockPurpose.ANNOUNCEMENT)
                )
            yield

    @asynccontextmanager
    async def _announcement_playback_locks(self, player: Player) -> AsyncIterator[None]:
        """
        Hold the playback locks for an announcement that does not play in place.

        Those are the locks of the player and of the group holding it, and that of another player
        that plays through it. The queue of that one resumes after the clip, so a stop of it comes
        after its music plays again, and is not undone by it.

        :param player: The player the announcement is played on.
        """
        async with self.get_group_and_player_lock(player.player_id):
            queue_player = self._get_queue_player(player)
            if queue_player in (None, player, self.get_playback_owner(player)):
                yield
                return
        # let go of the player first: a command on the other one holds its own lock and may wait
        # for that of the player
        async with self.get_playback_locks(player.player_id, queue_player.player_id):
            yield

    def _get_queue_player(self, player: Player) -> Player | None:
        """Return the player whose queue a player plays, None when it plays no queue."""
        if (queue := self.get_active_queue(player)) is None:
            return None
        return self.get_player(self.mass.player_queues.player_id_for(queue.queue_id))

    def _ids_to_hold_for_members(self, player: Player) -> set[str]:
        """
        Return the players to hold besides a group, for what its members play on their own.

        Those are the other group or sync leader a member plays with, and a player outside the
        group that plays through a member, together with that member.

        :param player: The group player or sync leader; a player without members has none.
        """
        members = list(self.iter_group_members(player))
        inside = {player.player_id, *(member.player_id for member in members)}
        player_ids: set[str] = set()
        for member in members:
            owner = self.get_playback_owner(member)
            queue_player = self._get_queue_player(member) or owner
            involved = {owner.player_id, queue_player.player_id}
            if not involved <= inside:
                # both, as a command on the owner holds its lock while it waits for that of the
                # player whose queue plays
                player_ids |= involved
        return player_ids

    def _playing_on_members(self, group_player: Player) -> list[Player]:
        """
        Return the players to stop to end what the members of an idle group play.

        Those are the members themselves, or the group or sync leader they play with when that
        can not play on without them.

        :param group_player: The idle group player.
        """
        members = list(self.iter_group_members(group_player))
        member_ids = {member.player_id for member in members}
        playing: dict[Player, list[Player]] = {}
        for member in members:
            if member.playback_state == PlaybackState.PLAYING:
                playing.setdefault(self.get_playback_owner(member), []).append(member)
        playing.pop(group_player, None)
        players: list[Player] = []
        for owner, owned in playing.items():
            if owner.type == PlayerType.GROUP:
                protocol = owner.own_protocol
                plays_on = (
                    protocol is not None
                    and all(protocol.lets_out_for_announcement(x.player_id) for x in owned)
                    and any(
                        x.playback_state == PlaybackState.PLAYING
                        for x in self.iter_group_members(owner)
                        if x.player_id not in member_ids
                    )
                )
            else:
                plays_on = owner.player_id not in member_ids
            players.extend(owned if plays_on else [owner])
        return players

    async def _free_members_for_announcement(
        self, group_player: Player, freed: list[tuple[Player, _RestorePoint]]
    ) -> None:
        """
        Free up the members of a group that play something of their own, for its announcement.

        :param group_player: The group player the announcement is played on.
        :param freed: List that is filled in-place with each player that was stopped and its state
            before that, so the caller can restore them even if this call fails.
        """
        for player in self._playing_on_members(group_player):
            try:
                async with self.get_group_and_player_lock(player.player_id):
                    restore_point = self._capture_restore_point(player)
                    freed.append((player, restore_point))
                    player.extra_data[ATTR_ANNOUNCEMENT_IN_PROGRESS] = True
                    await self._free_for_announcement(player, restore_point, for_group=True)
            except Exception as err:  # noqa: BLE001 - the clip must still play
                self.logger.warning(
                    "Announcement to player %s - could not free up %s: %s",
                    group_player.name,
                    player.name,
                    err,
                )

    async def _restore_after_announcement(
        self, player: Player, restore_point: _RestorePoint
    ) -> None:
        """
        Restore the player state that was captured before an announcement was played.

        This also runs when the announcement failed halfway through, so a failing restore
        step is logged instead of raised: it may never mask the error that caused it.

        :param player: The player the announcement was played on.
        :param restore_point: The state of the player before the announcement.
        """
        self.logger.debug("Announcement to player %s - restore previous state...", player.name)
        # restore volume
        async with TaskManager(self.mass) as tg:
            for volume_player_id, prev_volume in restore_point.volumes.items():
                tg.create_task(self._handle_cmd_volume_set(volume_player_id, prev_volume))
        # restore mute after the volume: a fake mute is simulated with the volume itself,
        # so it only sticks once the level it hides behind is back in place
        async with TaskManager(self.mass) as tg:
            for muted_player_id in restore_point.muted:
                if not (muted_player := self.get_player(muted_player_id)):
                    continue
                tg.create_task(self._set_announcement_mute(muted_player, True))
        await asyncio.sleep(0.2)
        try:
            # either power off the player or resume playing
            if not restore_point.power:
                # restore_point.power is always True for a player without power control,
                # so there is an actual power control to switch off here
                self.logger.debug(
                    "Announcement to player %s - turning player off again...", player.name
                )
                await self._handle_cmd_power(player.player_id, False)
                return
            if restore_point.lending_group is not None:
                self.logger.debug(
                    "Announcement to player %s - taking it back into group player %s...",
                    player.name,
                    restore_point.lending_group.display_name,
                )
                await restore_point.lending_group.take_back_after_announcement(player.player_id)
            elif restore_point.synced_to:
                self.logger.debug(
                    "Announcement to player %s - syncing back to %s...",
                    player.name,
                    restore_point.synced_to,
                )
                await self.cmd_set_members(
                    restore_point.synced_to, player_ids_to_add=[player.player_id]
                )
            elif restore_point.group:
                if PlayerFeature.SET_MEMBERS in restore_point.group.supported_features:
                    self.logger.debug(
                        "Announcement to player %s - grouping back to group player %s...",
                        player.name,
                        restore_point.group.name,
                    )
                    await self.cmd_set_members(
                        restore_point.group.player_id, player_ids_to_add=[player.player_id]
                    )
                elif restore_point.restore_playback:
                    # if the player is part of a group player that does not support set_members,
                    # we need to restart the groupplayer
                    self.logger.debug(
                        "Announcement to player %s - restarting playback on group player %s...",
                        player.name,
                        restore_point.group.name,
                    )
                    # restarted by the server itself, so it takes no other player's stream
                    with self.without_member_power_on():
                        await self.cmd_play(restore_point.group.player_id)
            else:
                if restore_point.members:
                    # grouped back before the resume below, so the group plays on as a whole
                    self.logger.debug(
                        "Announcement to player %s - grouping its members back...", player.name
                    )
                    await self.cmd_set_members(
                        player.player_id, player_ids_to_add=restore_point.members
                    )
                if restore_point.restore_playback:
                    if restore_point.source_session_id:
                        await self._restore_live_source(player, restore_point.source_session_id)
                        return
                    # resumed by the server itself, so it takes no other player's stream
                    with self.without_member_power_on():
                        await self._handle_cmd_resume(
                            player.player_id, restore_point.source, restore_point.media
                        )
        except Exception as err:  # noqa: BLE001 - see the comment below
            # deliberately broad: set_members is a raw provider call that is not wrapped
            # into a MusicAssistantError, so it can surface anything its client library
            # raises. CancelledError is a BaseException and still propagates.
            self.logger.warning(
                "Announcement to player %s - restoring the previous state failed: %s",
                player.name,
                err,
            )

    async def _restore_members_after_announcement(
        self, group_player: Player, freed: list[tuple[Player, _RestorePoint]]
    ) -> None:
        """
        Give the members of a group back what they played before its announcement.

        :param group_player: The group player the announcement was played on.
        :param freed: The players that were stopped and their state before that.
        """
        try:
            # the group holds its members for a while after it played, unless it is stopped
            await self._handle_cmd_stop(group_player.player_id)
        except Exception as err:  # noqa: BLE001 - the members play on either way
            self.logger.warning(
                "Announcement to player %s - releasing its members failed: %s",
                group_player.name,
                err,
            )
        for member in self.iter_group_members(group_player):
            # it notices with a delay that the group let it go, and its commands go there until then
            member.update_state()
            if member.state.active_group == group_player.player_id:
                # a Cast group lets go of its members once it reports that it is off
                async with self.wait_for_player_update(member.player_id, "active_group"):
                    pass
        for player, restore_point in freed:
            # a member that followed a player or a group is restored by a command on that one
            owner_id = restore_point.synced_to or (
                restore_point.group.player_id if restore_point.group else player.player_id
            )
            try:
                async with self.get_group_and_player_lock(owner_id):
                    await self._restore_after_announcement(player, restore_point)
            except ResourceBusyError as err:
                self.logger.warning(
                    "Announcement to player %s - restoring %s failed: %s",
                    group_player.name,
                    player.name,
                    err,
                )

    async def _pause_source_for_announcement(self, player: Player) -> None:
        """Give a live source a chance to pause before its output stops."""
        if not (active := self._get_active_audio_source(player)):
            return
        source, provider = active
        if source.can_play_pause:
            try:
                await provider.pause_for_announcement(source.item_id, player.player_id)
            except Exception as err:  # noqa: BLE001 - the clip must still play
                self.logger.warning("Could not pause %s: %s", source.name, err)

    async def _restore_live_source(self, player: Player, source_session_id: str) -> None:
        """Restore only the live source selection interrupted by this announcement."""
        session = self.audio_sources.get(player.player_id)
        if not session or session.playback_session_id != source_session_id:
            return
        if not (active := self._get_active_audio_source(player)):
            return
        source, provider = active
        if await provider.resume_after_announcement(source.item_id, player.player_id):
            # Until the provider reselects the source, Stop has no stream to close.
            if session.playback_session_id == source_session_id:
                session.paused = True
            return
        await self.select_source(player.player_id, session.active_source)

    async def _unmute_and_set_announcement_volume(
        self,
        volume_player: Player,
        volume_level: int | None,
        prev_volumes: dict[str, int],
        prev_muted: set[str],
    ) -> None:
        """
        Make a single player ready to be heard: unmute it and set the announcement volume.

        :param volume_player: The player to prepare.
        :param volume_level: Optional volume level override for the announcement.
        :param prev_volumes: Mapping that is filled in-place with the previous volume level
            per player id.
        :param prev_muted: Set that is filled in-place with the ids of the players that
            were muted.
        """
        if volume_player.volume_muted:
            # an announcement is always meant to be heard, so a deliberate mute is lifted
            # for its duration. this happens before the volume is read below, since a
            # fake mute control parks the player at volume 0 to mute it.
            prev_muted.add(volume_player.player_id)
            await self._set_announcement_mute(volume_player, False)
        if volume_player.volume_control == PLAYER_CONTROL_NONE:
            return
        if (prev_volume := volume_player.volume_level) is None:
            return
        announcement_volume = self.get_announcement_volume(volume_player.player_id, volume_level)
        # get_announcement_volume already returns None when the volume must be left
        # alone, so any number it does return is the volume to announce at - including
        # 0, which must not be mistaken for 'no volume configured'
        if announcement_volume is None or announcement_volume == prev_volume:
            return
        prev_volumes[volume_player.player_id] = prev_volume
        self.logger.debug(
            "Announcement to player %s - setting temporary volume (%s)...",
            volume_player.name,
            announcement_volume,
        )
        await self._handle_cmd_volume_set(volume_player.player_id, announcement_volume)

    def _native_route_takes_volume(self, player: Player, announce_player: PlayerProtocol) -> bool:
        """
        Return True if a protocol that announces natively plays the clip at a requested volume.

        Only one that handles the volume of the player itself does, and not on a device with a
        static volume (such as a fixed line-out): any other plays it at the level it plays at.

        :param player: The player the announcement is played on.
        :param announce_player: The protocol of the player that plays the announcement.
        """
        features = announce_player.announcement_features
        if AnnouncementFeature.APPLIES_VOLUME in features:
            return True
        return (
            AnnouncementFeature.SUPPORTS_VOLUME in features
            and PlayerFeature.VOLUME_SET in announce_player.supported_features
            # the level is resolved on the scale of the control that owns the player's volume
            and player.output_owns_volume(announce_player.protocol_id)
        )

    async def _set_announcement_mute(self, player: Player, muted: bool) -> None:
        """
        Mute or unmute a player for the duration of an announcement.

        :param player: The player to mute or unmute.
        :param muted: bool if the player should be muted.
        """
        # the internal handler is used instead of cmd_volume_mute so the player keeps the
        # mute lock it earned as a group member: the public command clears that lock on
        # unmute and the player may well be ungrouped by the time it is muted back.
        mute_control = player.mute_control
        if mute_control == PLAYER_CONTROL_NONE:
            return
        await self._handle_cmd_volume_mute(player, mute_control, muted)

    def _release_held_queue(self, player: Player, queue_id: str) -> None:
        """
        Publish the player again and release the queue an announcement held.

        :param player: The player the announcement was played on.
        :param queue_id: The queue the announcement held.
        """
        try:
            try:
                player.update_state(force_update=True)
            finally:
                self.mass.player_queues.release_after_announcement(queue_id)
        except Exception:
            # deliberately broad: a failing publish or release must not replace the error of
            # the announcement itself or skip the cleanup that follows
            self.logger.exception("Failed to release queue %s after announcement", queue_id)

    async def _wait_for_announcement_audio(self, render: AnnouncementRender) -> None:
        """Wait for the audio of an announcement, failing the announcement when it has none."""
        if await render.wait_ready():
            return
        if render.failure is None:
            raise PlayerCommandFailed(
                f"No audio was received from {render.announcement_url} for the announcement",
                translation_key="announcement_no_audio",
                translation_owner=self.translation_owner,
                translation_args=[render.announcement_url],
            )
        url, error = render.failure
        raise PlayerCommandFailed(
            f"Could not load the announcement from {url}: {error}",
            translation_key="announcement_source_failed",
            translation_owner=self.translation_owner,
            translation_args=[url, error],
        )

    def _members_announcing_in_step(
        self, group_player: Player, volume_level: int | None
    ) -> list[tuple[Player, PlayerProtocol]] | None:
        """
        Return the members of a group with the protocol each plays its announcement through.

        None unless every member announces natively and in step with the others. A player
        only lines up its start with the members announcing through the same provider, so
        the protocols all belong to one provider instance: the first one, in the order the
        first member prefers its protocols, that every member can play the announcement in
        place through (see _plays_in_place). A member that would leave its native route to
        apply a wanted volume (see _leaves_native_route_for_volume) has none.

        The start in step comes first: a member can so play the announcement of its group
        through another protocol than one on the member itself (its own protocol, when not
        all members have one of that provider).

        :param group_player: The group player the announcement is played on.
        :param volume_level: Optional volume level override for the announcement.
        """
        members = list(self.iter_group_members(group_player))
        # per member, by provider instance: the protocol that plays it in place
        in_place: list[dict[str, PlayerProtocol]] = []
        for member in members:
            by_instance: dict[str, PlayerProtocol] = {}
            for protocol in self._announcing_protocols(member):
                if self._plays_in_place(member, protocol, volume_level):
                    by_instance.setdefault(protocol.provider.instance_id, protocol)
            # a member left to the default implementation is freed from the group, which
            # needs the group's lock that the fan-out holds for the whole announcement
            if not by_instance:
                return None
            in_place.append(by_instance)
        if not members:
            return []
        for instance_id in in_place[0]:
            if all(instance_id in by_instance for by_instance in in_place):
                return [
                    (member, by_instance[instance_id])
                    for member, by_instance in zip(members, in_place, strict=True)
                ]
        return None

    def _announces_in_place(
        self, player: Player, volume_level: int | None
    ) -> PlayerProtocol | None:
        """
        Return the protocol that plays an announcement on the player in place, if there is one.

        Such a protocol plays the clip natively, lines up its start with other players and
        leaves the player in its group (see AnnouncementFeature.COORDINATES_START), so the
        announcement needs no lock but the player's own.

        :param player: The player the announcement is played on.
        :param volume_level: Optional volume level override for the announcement.
        """
        announce_player = self._resolve_announce_player(player)
        if announce_player is None or not self._plays_in_place(
            player, announce_player, volume_level
        ):
            return None
        return announce_player

    def _plays_in_place(
        self, player: Player, announce_player: PlayerProtocol, volume_level: int | None
    ) -> bool:
        """
        Return True if a protocol plays an announcement on the player in place.

        :param player: The player the announcement is played on.
        :param announce_player: The protocol of the player that announces natively.
        :param volume_level: Optional volume level override for the announcement.
        """
        return (
            AnnouncementFeature.COORDINATES_START in announce_player.announcement_features
            and not self._leaves_native_route_for_volume(player, announce_player, volume_level)
        )

    @staticmethod
    def _announcement_audience(player: Player) -> Sequence[str]:
        """
        Return the ids of the players that play an announcement on the player.

        Every member of a group player, else the player alone, also when it leads others.

        :param player: The player the announcement is played on.
        """
        if player.type == PlayerType.GROUP and player.group_members:
            return player.group_members
        return (player.player_id,)
