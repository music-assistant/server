"""Snapcast Player."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, TypedDict, cast

from music_assistant_models.enums import ContentType, IdentifierType, PlaybackState, PlayerFeature
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.player import DeviceInfo, PlayerMedia
from propcache import under_cached_property as cached_property

from music_assistant.constants import OUTPUT_PROTOCOL_NATIVE, PlaybackMethod, PlaybackQuality
from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol
from music_assistant.providers.snapcast.constants import (
    SNAPCLIENT_LIVENESS_POLL_INTERVAL,
    SNAPCLIENT_STALE_THRESHOLD,
    SNAPSERVER_CODEC_CONTENT_TYPES,
)
from music_assistant.providers.snapcast.ma_stream import SnapcastMAStream

if TYPE_CHECKING:
    from music_assistant.models.player import Player
    from music_assistant.providers.snapcast.provider import SnapCastProvider
    from music_assistant.providers.snapcast.snap_cntrl_proto import (
        SnapclientProto,
        SnapgroupProto,
        SnapstreamProto,
    )


class TrackedPlayerState(TypedDict, total=False):
    """
    Tracked state for the Snapcast MA player.

    It is used for change detection and state synchronization, and may be
    partially populated depending on which information is
    currently available.

    Keys prefixed with ``_attr_`` are exposed as player attributes, while the
    remaining keys represent internal Snapcast grouping and connection state.
    """

    # Player attribute fields
    _attr_name: str
    _attr_volume_level: float
    _attr_volume_muted: bool
    _attr_available: bool
    _attr_elapsed_time: float | None
    _attr_elapsed_time_last_updated: float | None

    # snapclient fields
    connected: bool
    stream_id: str
    stream_status: str | None
    grp_name: str
    grp_member_ids: list[str]
    grp_member_avail: list[bool]


class SnapCastPlayer(PlayerProtocol):
    """SnapCastPlayer."""

    def __init__(
        self,
        provider: SnapCastProvider,
        protocol_id: str,
        snap_client: SnapclientProto,
    ) -> None:
        """Init."""
        self.snap_client = snap_client
        super().__init__(provider, protocol_id)

        self._snap_ma_stream: SnapcastMAStream | None = None
        self._announcement_clip_playing = False

        self._update_worker: asyncio.Task[None] | None = None
        self._poke_evt = asyncio.Event()
        self._state_update_lock = asyncio.Lock()
        self._last_tracked_state: TrackedPlayerState | None = None
        # raw lastSeen value + monotonic time it last advanced (skew-proof liveness)
        self._last_seen_raw: tuple[int, int] | None = None
        self._last_seen_changed: float = 0.0

    @property
    def snap_provider(self) -> SnapCastProvider:
        """Return the Snapcast provider instance."""
        return cast("SnapCastProvider", self.provider)

    @property
    def can_hand_over_session(self) -> bool:
        """Return True: the Snapcast group plays on for its members when its leader leaves."""
        return True

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """
        Return the codec of the built-in Snapserver, in the format of the stream it is sent.

        The codec is a setting of the Snapcast provider. With an external Snapserver, Music
        Assistant does not know it, so there are no playback quality levels.
        """
        codec = SNAPSERVER_CODEC_CONTENT_TYPES.get(
            self.snap_provider.transport_codec or "", ContentType.UNKNOWN
        )
        # the stream format is fixed for a provider instance (from advanced settings)
        stream_format = self.snap_provider.stream_audio_format
        return [PlayableFormat(codec, (stream_format.sample_rate,), (stream_format.bit_depth,))]

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the player plays the format of the stream."""
        return True

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level of the codec of the built-in Snapserver."""
        return next(iter(self.playback_quality_codecs), super().default_playback_quality)

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: the audio is one stream."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio is fed to the Snapcast server stream."""
        return False

    @property
    def synced_to(self) -> str | None:
        """Return the id of the protocol this player is synced to (sync leader)."""
        grp_name = self.snap_group_name
        if grp_name == self.protocol_id:
            # is group leader
            return None

        grp_player_ids = self._get_player_ids_of_curr_group()
        if len(grp_player_ids) < 2 or grp_name not in grp_player_ids:
            return None

        if leader_player := self.provider.get_protocol(grp_name):
            return grp_name if leader_player.available else None

        return None

    @cached_property
    def group_members(self) -> list[str]:
        """Return the group members of the player."""
        if not self._attr_available:
            return []

        grp_name = self.snap_group_name
        if grp_name != self.protocol_id:
            # only group leaders can have members
            return []

        player_ids = self._get_player_ids_of_curr_group()
        if self.protocol_id not in player_ids:
            # should not happen, unless the current
            # state repr is invalid
            return []

        player_ids.remove(self.protocol_id)
        connected = [
            player_id
            for player_id in player_ids
            if (client := self.snap_provider.get_snap_client(player_id=player_id))
            and client.connected
        ]
        if connected:
            return [self.protocol_id, *connected]

        return []

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        player = self.player
        # asked of the attached protocols: the state of the player is derived from this
        if (
            player is not None
            and (output := player.resolve_output_protocol()) is not None
            and output is not player.own_protocol
        ):
            # native volume only affects the snapclient's own stream, not whatever
            # protocol is actually driving the output right now (support#6468)
            return self._attr_supported_features - {
                PlayerFeature.VOLUME_SET,
                PlayerFeature.VOLUME_MUTE,
            }
        return self._attr_supported_features

    @property
    def playback_state(self) -> PlaybackState:
        """Return the current playback state of the player."""
        snap_stream = self._get_active_snapstream()
        if snap_stream is None:
            return PlaybackState.IDLE

        if snap_stream.identifier == "default" or snap_stream.status == "idle":
            return PlaybackState.IDLE

        return PlaybackState.PLAYING

    @property
    def active_snap_ma_stream(self) -> SnapcastMAStream | None:
        """Return the MA stream source of the active group."""
        grp = self.snap_client.group
        if grp is None or grp.stream is None:
            return None

        if grp.stream == "default":
            return None

        return self.snap_provider.get_snap_ma_stream(grp.stream)

    @property
    def snap_group_name(self) -> str:
        """Return the name of the active group."""
        snap_group = self.snap_client.group
        if snap_group is None:
            return ""
        return snap_group.name

    @property
    def current_media(self) -> PlayerMedia | None:
        """Return the current media being played by the player."""
        if snap_ma_stream := self.active_snap_ma_stream:
            return snap_ma_stream.media
        return None

    @property
    def active_source(self) -> str | None:
        """Return the (id of) the active source of the player."""
        grp = self.snap_client.group
        if grp is None or grp.stream is None:
            return None

        if grp.stream == "default":
            return None

        if ma_stream := self.snap_provider.get_snap_ma_stream(grp.stream):
            return ma_stream.source_id

        # external snapcast stream
        return grp.stream or None

    def setup(self) -> None:
        """Set up player."""
        self._attr_name = self.snap_client.friendly_name
        self._attr_available = self.snap_client.connected

        host_dict = self.snap_client._client.get("host", {})
        os, arch, ip, mac = (host_dict.get(key, "") for key in ["os", "arch", "ip", "mac"])
        self._attr_device_info = DeviceInfo(
            model=os,
            manufacturer=arch,
        )
        if ip and (host := self.snap_client._client.get("host")):
            self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, host.get("ip"))
        # Only add MAC address if it's valid (not 00:00:00:00:00:00)
        if mac and is_valid_mac_address(mac):
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac)
        # several snapclient instances on one host share its IP and MAC, and each has a
        # client id of its own (the host id, with the instance number from the second one)
        self._attr_device_info.add_identifier(IdentifierType.UUID, self.snap_client.identifier)
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.SET_MEMBERS,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PLAY_ANNOUNCEMENT,
        }
        self._attr_can_group_with = {self.snap_provider.instance_id}
        # poll to detect abruptly powered-off clients (see _is_alive)
        self._attr_needs_poll = True
        self._attr_poll_interval = SNAPCLIENT_LIVENESS_POLL_INTERVAL

    async def on_attach(self, player: Player) -> None:
        """Start processing the state updates of the snapclient."""
        if not self._update_worker:
            self._update_worker = self.mass.create_task(self._player_update_worker())

    async def on_detach(self) -> None:
        """Stop processing the state updates of the snapclient."""
        await super().on_detach()
        self._cancel_return_to_stream()
        if self._update_worker:
            self._update_worker.cancel()
            self._update_worker = None

    async def poll(self) -> None:
        """Poll the snapserver so abruptly powered-off clients are detected."""
        await self.snap_provider.refresh_server_status()
        self.poke_player_update()

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to given player."""
        # Use optimistic server state for now
        # not guaranteed that the client respects it
        await self.snap_client.set_volume(volume_level)

    async def stop(self) -> None:
        """Send STOP command to given player."""
        player_group = await self.snap_provider.ensure_player_owned_group(self.protocol_id)
        assert player_group is not None  # for type checking
        ma_stream = self.active_snap_ma_stream
        await player_group.set_stream("default")
        if ma_stream:
            # a stream other groups still play (e.g. a universal group) stops once unused
            if not any(
                grp.stream == ma_stream.stream_id for grp in self.snap_provider._snapserver.groups
            ):
                ma_stream.request_stop_stream()
                if ma_stream.has_control_script:
                    self.mass.create_task(
                        self._return_to_stream(ma_stream),
                        task_id=self._return_to_stream_task_id,
                        abort_existing=True,
                    )
            return

        self.poke_player_update()

    async def volume_mute(self, muted: bool) -> None:
        """Send MUTE command to given player."""
        # Use optimistic server state for now
        # not guaranteed that the client respects it
        # TODO: move this to the snapcast python library
        vol = self.snap_client._client["config"]["volume"]
        vol["muted"] = muted
        res = await self.snap_provider._snapserver.client_volume(self.snap_client.identifier, vol)
        if res and "muted" in res:
            self.snap_client._client["config"]["volume"] = res
            self.snap_client.callback()

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        A leader that removes itself goes to a group of its own on the default stream, and so
        does every other client it removes. The clients that stay keep playing its stream,
        each in a group of its own, until a member takes them over.
        """
        # get the group owned by this player (identified by the group name)
        player_group = await self.snap_provider.ensure_player_owned_group(self.protocol_id)

        if player_group is None:
            return

        player_group.set_callback(None)

        curr_ma_player_ids = [
            ma_id
            for cli_id in player_group.clients
            if (ma_id := self.snap_provider._get_ma_id(cli_id))
        ]

        curr_stream_id = player_group.stream
        if self.protocol_id in (player_ids_to_remove or []):
            # remove others first
            for id_to_remove in player_ids_to_remove or []:
                if id_to_remove == self.protocol_id:
                    continue
                if id_to_remove in curr_ma_player_ids:
                    await self.snap_provider.isolate_player_to_dedicated_group(
                        id_to_remove, target_stream_id="default"
                    )

            # split remaining group into individual groups,
            # keeps the current stream, set this group to default stream
            await self.snap_provider.isolate_player_to_dedicated_group(
                target_player_id=self.protocol_id,
                target_stream_id="default",
                others_stream_id=curr_stream_id,
            )
        else:
            for player_id in player_ids_to_remove or []:
                if player_id not in curr_ma_player_ids:
                    continue
                await self.snap_provider.isolate_player_to_dedicated_group(
                    player_id, target_stream_id="default"
                )
                curr_ma_player_ids.remove(player_id)

        for ma_id in player_ids_to_add or []:
            if (
                snap_id := self.snap_provider._get_snapclient_id(ma_id)
            ) and ma_id not in curr_ma_player_ids:
                await player_group.add_client(snap_id)

        # some caller require instant state updates before returning
        async with self._state_update_lock:
            was_available = self._attr_available
            call_update = await self._process_snapcast_client_state()
        if call_update:
            await self._publish_state(was_available)

        self.snap_provider._update_group_callbacks(poke=True)

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on given player."""
        if self.synced_to:
            msg = "A synced player cannot receive play commands directly"
            raise RuntimeError(msg)

        self._cancel_return_to_stream()
        ma_stream = await self.snap_provider.get_snapcast_media_stream(
            media, filter_settings_owner=self.protocol_id
        )

        if ma_stream is None or ma_stream.stream_id is None:
            return

        self._snap_ma_stream = ma_stream
        # the members of a leader play on in groups of their own during its announcement
        if ma_stream.is_queue_stream and not self._announcement_clip_playing:
            await self._detach_other_groups(ma_stream)

        # e.g. DSP settings require a restart
        await self._snap_ma_stream.start_stream(allow_restart=True)

        player_group = await self.snap_provider.ensure_player_owned_group(self.protocol_id)
        assert player_group is not None  # for type checking
        if player_group.stream == ma_stream.stream_id:
            # leaving the stream drops the old audio the clients still have buffered
            await player_group.set_stream("default")
            await ma_stream.wait_for_started(timeout_sec=5)

        # if no announcement is playing we activate the stream now, otherwise it
        # will be activated by play_announcement when the announcement is over.
        if not self._announcement_clip_playing:
            await player_group.set_stream(ma_stream.stream_id)

        self.poke_player_update()

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """
        Handle (provider native) playback of an announcement on given player.

        The announcement plays on the player alone, also when it leads others: its members
        play on meanwhile and join it again afterwards.
        """
        was_synced_to: str | None = self.synced_to
        orig_volume_level: int | None = self.volume_level

        prev_stream = self.active_snap_ma_stream
        prev_snap_stream_id = self.snap_client.group.stream if self.snap_client.group else None
        # a leader plays the clip alone: its members play on in groups of their own meanwhile
        member_client_ids = (
            [client_id for client_id in group.clients if client_id != self.snap_client.identifier]
            if (group := self.snap_client.group) is not None and group.name == self.protocol_id
            else []
        )
        # the music keeps streaming unheard while the player plays the clip, so the queue
        # restarts where the clip began instead of rejoining the live stream. The members of
        # a leader hear it meanwhile, so the leader rejoins them on the live stream instead.
        resume_queue = (
            None
            if was_synced_to or member_client_ids or self.player is None
            else self.mass.player_queues.get(
                self.mass.player_queues.queue_id_for(self.player.player_id)
            )
        )
        resume_item = (
            resume_queue.current_item
            if resume_queue and resume_queue.active and resume_queue.state == PlaybackState.PLAYING
            else None
        )
        resume_pos = int(resume_queue.corrected_elapsed_time) if resume_queue else 0
        # a position past the item's end means the queue has not caught up with the next track
        if resume_item and not (
            (details := resume_item.streamdetails)
            and details.allow_seek
            and details.duration
            and resume_pos < details.duration
        ):
            resume_item = None
        # pin the music stream, else the idle timer stops it before the announcement ends
        if prev_stream:
            prev_stream.pin(self.protocol_id)

        isolated_group: SnapgroupProto | None = None
        try:
            ma_stream = await self.snap_provider.get_snapcast_media_stream(
                announcement, filter_settings_owner=self.protocol_id
            )
            player_group = await self.snap_provider.ensure_player_owned_group(self.protocol_id)

            if ma_stream is None or ma_stream.stream_id is None or player_group is None:
                return

            if member_client_ids:
                isolated_group = player_group
                await self.snap_provider.isolate_player_to_dedicated_group(
                    self.protocol_id, others_stream_id=prev_snap_stream_id
                )

            self._announcement_clip_playing = True
            await player_group.set_stream(ma_stream.stream_id)

            await asyncio.sleep(self.snap_provider._snapcast_server_buffer_size / 1000.0)

            if volume_level is not None:
                await self.volume_set(volume_level)

            await ma_stream.start_stream()
            await ma_stream.wait_for_stopped()
            self._announcement_clip_playing = False

            if self.volume_level == volume_level and orig_volume_level is not None:
                await self.volume_set(orig_volume_level)

            if was_synced_to:
                if (
                    leader_group := await self.snap_provider.ensure_player_owned_group(
                        was_synced_to
                    )
                ) is None:
                    return
                await leader_group.add_client(self.snap_client.identifier)
            elif (
                resume_queue
                and resume_item
                and self.mass.player_queues.index_by_id(
                    resume_queue.queue_id, resume_item.queue_item_id
                )
                is not None
            ):
                # resumed by the server itself, so it takes no other player's stream
                with self.mass.players.without_member_power_on():
                    await self.mass.player_queues.play_index(
                        resume_queue.queue_id, resume_item.queue_item_id, resume_pos
                    )
            else:
                await self._restore_snap_stream(player_group, prev_snap_stream_id)
        finally:
            self._announcement_clip_playing = False
            if isolated_group is not None:
                await self._rejoin_members(isolated_group, member_client_ids, prev_snap_stream_id)
            if prev_stream:
                prev_stream.unpin(self.protocol_id)
                self.snap_provider.update_stream_usage()

    async def on_remove(self) -> None:
        """Remove the client from the snapserver when it is deleted."""
        await self.snap_provider.remove_client(self.protocol_id)

    def poke_player_update(self) -> None:
        """Signal that a player state update should be processed."""
        self._poke_evt.set()

    @property
    def _return_to_stream_task_id(self) -> str:
        """Return the id of the task that puts the group back on its stream after a stop."""
        return f"snapcast_return_to_stream_{self.protocol_id}"

    def _cancel_return_to_stream(self) -> None:
        """Keep the group where it is, also when a stop was about to put it back."""
        self.mass.cancel_task(self._return_to_stream_task_id)

    async def _return_to_stream(self, ma_stream: SnapcastMAStream) -> None:
        """
        Put the group back on the stream it was stopped on, once that stream is idle.

        A Snapcast client only has the controls and the title of the stream its group is on.

        :param ma_stream: The stream of the queue the group was stopped on.
        """
        queue_id = ma_stream.source_id
        assert queue_id is not None  # for type checking
        queue_player_id = self.mass.player_queues.player_id_for(queue_id)
        await ma_stream.wait_until_idle()
        group = self.snap_client.group
        stream_id = ma_stream.stream_id
        if (
            group is None
            or stream_id is None
            or group.name != self.protocol_id
            or group.stream != "default"
            or self.snap_provider.get_snap_ma_stream(stream_id) is not ma_stream
            # a move of the queue stops this player first, and the clients of this group
            # would then control the player that holds the queue by now
            or self.mass.player_queues.player_id_for(queue_id) != queue_player_id
            # another player plays the queue by now
            or ma_stream.filter_settings_owner != self.protocol_id
        ):
            return
        await group.set_stream(stream_id)
        self.poke_player_update()

    async def _detach_other_groups(self, ma_stream: SnapcastMAStream) -> None:
        """
        Move the groups of other players off the stream of a queue this player starts.

        :param ma_stream: The stream of the queue.
        """
        for group in self.snap_provider._snapserver.groups:
            if group.stream == ma_stream.stream_id and group.name != self.protocol_id:
                await group.set_stream("default")

    def _handle_player_update(self, snap_client: SnapclientProto) -> None:
        """Forward snap_client updates."""
        self.poke_player_update()

    async def _player_update_worker(self) -> None:
        """Aggregate and process player state update requests."""
        while True:
            await self._poke_evt.wait()
            self._poke_evt.clear()
            while True:
                call_update: bool = False
                try:
                    async with self._state_update_lock:
                        was_available = self._attr_available
                        call_update = await self._process_snapcast_client_state()
                    if call_update:
                        await self._publish_state(was_available)
                except KeyError, AttributeError, TypeError, ValueError:
                    # a failed update must not kill this worker (state would freeze)
                    self.logger.exception(
                        "Error while processing state update for player %s", self.protocol_id
                    )
                    break
                if self._poke_evt.is_set():
                    self._poke_evt.clear()
                    continue
                break

    async def _process_snapcast_client_state(self) -> bool:
        """
        Process the latest Snapcast client state and apply changes to this player.

        Returns:
        True if changes were applied and a state update should be emitted via
        ``update_state()``; False if no update is necessary (or if required data
        is temporarily unavailable and the update should be retried later).
        """
        snap_group = self.snap_client.group
        if snap_group is None:
            # some data syncing error, a client is always a group member
            # retry again later, don't call update now
            return False

        stream_id = snap_group.stream
        snap_stream: SnapstreamProto | None = None
        with suppress(KeyError):
            snap_stream = self.snap_provider._snapserver.stream(stream_id)

        members = list(snap_group.clients)  # snapshot

        # flow mode: elapsed time is estimated upstream from the last updated timestamp,
        # which only moves on playback starts
        elapsed_time: float | None = None
        elapsed_time_last_updated: float | None = None
        if self._announcement_clip_playing:
            # the music stream keeps playing under the clip, so its anchor stays valid
            elapsed_time = self._attr_elapsed_time
            elapsed_time_last_updated = self._attr_elapsed_time_last_updated
        elif snap_ma_stream := self.active_snap_ma_stream:
            elapsed_time = 0
            elapsed_time_last_updated = snap_ma_stream.playback_started_at

        curr_state: TrackedPlayerState = {
            "_attr_name": self.snap_client.friendly_name,
            "_attr_volume_level": self.snap_client.volume,
            "_attr_volume_muted": self.snap_client.muted,
            "_attr_available": self._is_alive(),
            "_attr_elapsed_time": elapsed_time,
            "_attr_elapsed_time_last_updated": elapsed_time_last_updated,
            "connected": self.snap_client.connected,
            "stream_id": snap_group.stream,
            "stream_status": snap_stream.status if snap_stream is not None else None,
            "grp_name": snap_group.name,
            "grp_member_ids": members,
            "grp_member_avail": [
                pl.available
                for cl_id in members
                if (pl_id := self.snap_provider._get_ma_id(cl_id))
                and (pl := self.provider.get_protocol(pl_id))
            ],
        }

        prev_state: TrackedPlayerState = (
            self._last_tracked_state if self._last_tracked_state is not None else {}
        )
        self._last_tracked_state = curr_state

        # change detection for simple attrs
        changed_attrs = {
            k: v for k, v in curr_state.items() if k.startswith("_attr_") and prev_state.get(k) != v
        }

        prev_connected = prev_state.get("connected", False)
        now_connected = curr_state.get("connected", False)
        connection_changed = prev_connected != now_connected

        prev_stream_id = prev_state.get("stream_id")
        curr_stream_id = curr_state["stream_id"]
        prev_stream_status = prev_state.get("stream_status")
        curr_stream_status = curr_state.get("stream_status")

        stream_changed = (
            prev_stream_id != curr_stream_id or prev_stream_status != curr_stream_status
        )

        grouping_changed = any(
            prev_state.get(k) != curr_state.get(k)
            for k in ("grp_name", "grp_member_ids", "grp_member_avail")
        )

        needs_processing = bool(
            changed_attrs or grouping_changed or stream_changed or connection_changed
        )
        if not needs_processing:
            return False

        if connection_changed or grouping_changed:
            self.snap_provider.poke_group_members(snap_group)

        # help cleaning up unused streams
        if curr_stream_id == "default" or (
            (my_stream := self._snap_ma_stream)
            and my_stream.stream_id in {prev_stream_id, curr_stream_id}
        ):
            self.snap_provider.update_stream_usage()

        # apply changed attrs
        for key, value in changed_attrs.items():
            setattr(self, key, value)

        # finally notify state update once
        return True

    def _is_alive(self) -> bool:
        """
        Return whether the snapclient is connected and recently seen.

        The snapserver advances lastSeen on every Time message a client sends
        (~1/s while alive), but never marks an abruptly powered-off client
        disconnected. We treat a connected client whose lastSeen has been frozen
        longer than the threshold as gone.
        """
        now = self.mass.loop.time()
        last_seen = self.snap_client._client.get("lastSeen")
        ls = (last_seen["sec"], last_seen["usec"]) if last_seen else None
        if ls != self._last_seen_raw:
            self._last_seen_raw = ls
            self._last_seen_changed = now
        if not self.snap_client.connected:
            return False
        return (now - self._last_seen_changed) < SNAPCLIENT_STALE_THRESHOLD

    def _get_active_snapstream(self) -> SnapstreamProto | None:
        """Get active stream for given player_id."""
        if group := self.snap_client.group:
            with suppress(KeyError):
                return self.snap_provider._snapserver.stream(group.stream)
        return None

    def _get_player_ids_of_curr_group(self) -> list[str]:
        snap_group = self.snap_client.group
        if snap_group is None:
            return []
        return [
            ma_id
            for client_id in snap_group.clients
            if (ma_id := self.snap_provider._get_ma_id(client_id))
        ]

    def _get_players_of_curr_group(self) -> list[PlayerProtocol]:
        return [
            ma_player
            for ma_id in self._get_player_ids_of_curr_group()
            if (ma_player := self.provider.get_protocol(ma_id))
        ]

    async def _publish_state(self, was_available: bool) -> None:
        """
        Publish the processed state, stopping the queue first if the client dropped.

        :param was_available: Whether the client was available before the processed state.
        """
        if was_available and not self._attr_available:
            # stopped before publishing, as an unavailable player rejects it
            await self._stop_playing_queue()
        self.update_state()

    async def _stop_playing_queue(self) -> None:
        """Stop this player's own queue if it plays on the snapclient."""
        # the snapserver keeps an MA stream playing without clients, unlike other outputs
        if self.player is None or self.player.active_output_protocol not in (
            None,
            OUTPUT_PROTOCOL_NATIVE,
        ):
            return
        queue = self.mass.player_queues.get(
            self.mass.player_queues.queue_id_for(self.player.player_id)
        )
        if not queue or not queue.active or queue.state != PlaybackState.PLAYING:
            return
        try:
            await self.mass.player_queues.stop(queue.queue_id)
        except MusicAssistantError as err:
            # an error escaping here would end the player's state update worker
            self.logger.warning("Failed to stop the queue of %s: %s", self.display_name, err)

    async def _restore_snap_stream(self, group: SnapgroupProto, stream_id: str | None) -> None:
        """Put the group back on the given stream, else on 'default' when the server has one."""
        server_streams = {stream.identifier for stream in self.snap_provider._snapserver.streams}
        for candidate in (stream_id, "default"):
            if candidate in server_streams:
                await group.set_stream(candidate)
                return
        self.logger.warning(
            "Cannot restore stream %s of %s after the announcement, it no longer exists",
            stream_id,
            self.display_name,
        )

    async def _rejoin_members(
        self, group: SnapgroupProto, client_ids: list[str], stream_id: str | None
    ) -> None:
        """
        Put the group back on the stream its members played on, and let them join it again.

        :param group: The group the player leads.
        :param client_ids: The snapclients of its members before the announcement.
        :param stream_id: The stream the members played on meanwhile.
        """
        # after a failed announcement the group may still be on the clip
        if group.stream != stream_id:
            await self._restore_snap_stream(group, stream_id)
        for client_id in client_ids:
            if client_id not in group.clients:
                await group.add_client(client_id)
        # the isolation took the callback off the group
        self.snap_provider._update_group_callbacks(poke=True)
