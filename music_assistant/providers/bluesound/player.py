"""Bluesound Player implementation."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ContentType, IdentifierType, PlaybackState
from music_assistant_models.errors import PlayerCommandFailed
from pyblu import Player as BluosPlayer
from pyblu import Status, SyncStatus
from pyblu.entities import Input, PairedPlayer, Preset
from pyblu.errors import PlayerUnexpectedResponseError, PlayerUnreachableError

from music_assistant.constants import (
    MAIN_ZONE,
    PlaybackMethod,
    PlaybackQuality,
    create_sample_rates_config_entry,
)
from music_assistant.helpers.player import served_duration
from music_assistant.helpers.util import format_ip_for_url, is_valid_mac_address
from music_assistant.models.player import DeviceInfo, PlayerMedia, PlayerSource
from music_assistant.models.player_protocol import (
    Delivery,
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
)
from music_assistant.providers.bluesound.const import (
    END_OF_TRACK_POLL_INTERVAL,
    IDLE_POLL_INTERVAL,
    INPUT_URL_PREFIXES,
    MAX_CONNECTING_POLLS,
    PLAYBACK_POLL_INTERVAL,
    PLAYBACK_STATE_MAP,
    PLAYER_FEATURES_BASE,
    PLAYER_SOURCE_MAP,
    POLL_STATE_DYNAMIC,
    POLL_STATE_STATIC,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from .provider import BluesoundDiscoveryInfo, BluesoundPlayerProvider


class BluesoundPlayer(PlayerProtocol):
    """Holds the details of the (discovered) BluOS player."""

    _attr_trusts_reported_source = True

    def __init__(
        self,
        provider: BluesoundPlayerProvider,
        protocol_id: str,
        discovery_info: BluesoundDiscoveryInfo,
        name: str,
        ip_address: str,
        port: int,
    ) -> None:
        """Initialize the BluOS Player."""
        super().__init__(provider, protocol_id)
        self.port = port
        self.discovery_info = discovery_info
        self.ip_address = ip_address
        self.connected: bool = True
        self.client = BluosPlayer(
            format_ip_for_url(self.ip_address), self.port, self.mass.http_session
        )
        # None until the player first answers a status call
        self.sync_status: SyncStatus | None = None
        self.status: Status
        self.poll_state = POLL_STATE_STATIC
        self.dynamic_poll_count: int = 0
        self._connecting_polls: int = 0
        self._connecting_since: float | None = None
        # the seconds the track of its own the player was handed last plays in, None for a
        # stream without an end (the continuous stream, radio)
        self._track_length: float | None = None
        self._listen_task: asyncio.Task[None] | None = None
        # the entries of the inputs of the player, by their BluOS id and by their url
        self._input_source_ids: dict[str, str] = {}
        # Set base player attributes
        self._attr_supported_features = PLAYER_FEATURES_BASE.copy()
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            model=discovery_info.get("model", "BluOS Device"),
            manufacturer="BluOS",
        )
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, ip_address)
        # the zones of a multi-zone device share its MAC and IP: the id of the zone tells
        # them apart, and the primary streamer is the main zone (a secondary zone has the
        # port of its zone in its id)
        self._attr_device_info.add_identifier(
            IdentifierType.ZONE,
            MAIN_ZONE if protocol_id == discovery_info.get("mac") else protocol_id,
        )
        # Only add MAC address if it's valid (not 00:00:00:00:00:00)
        if mac_address := discovery_info.get("mac"):
            if is_valid_mac_address(mac_address):
                self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)
        self._attr_available = True
        self._attr_source_list = []
        self._attr_needs_poll = True
        self._attr_poll_interval = IDLE_POLL_INTERVAL
        self._attr_can_group_with = {provider.instance_id}

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of BluOS in how it wants its audio delivered."""
        return {
            # BluOS keeps looping the audio without one
            PlaybackQuirk.REQUIRES_CONTENT_LENGTH,
            # a track played on its own gets its exact length as a file
            PlaybackQuirk.FETCHES_FILES,
            # BluOS drops the audio it holds when a body ends short of its length
            PlaybackQuirk.REQUIRES_COMPLETE_FILES,
        }

    @property
    def can_seek_in_file(self) -> bool:
        """Return whether the player reports it can seek in the track it plays now."""
        return self.status.can_seek

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return track by track, which hands the player each track with its exact length."""
        return PlaybackMethod.TRACK_BY_TRACK

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return lossless compressed (FLAC), as not every BluOS player plays WAV."""
        return PlaybackQuality.LOSSLESS_COMPRESSED

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the player plays, with FLAC as an HLS or a plain stream."""
        # FLAC has no exact length up front, which BluOS needs: as HLS a track declares it.
        # BluOS hands a live HLS playlist to an ffmpeg that can not play it, so a stream
        # without a length goes out as a plain stream
        return [
            replace(fmt, deliveries=(Delivery.HLS, Delivery.STREAM))
            if fmt.codec == ContentType.FLAC
            else fmt
            for fmt in super().playable_formats
        ]

    @property
    def needs_short_hls_segments(self) -> bool:
        """Return True: a BluOS player does not start a hi-res FLAC track from long segments."""
        # a segment of 10 seconds of 24 bit FLAC is up to 5 MB at 96 kHz and 10 MB at 192 kHz
        return True

    @property
    def synced_to(self) -> str | None:
        """
        Return the id of the player this player is synced to (sync leader).

        If this player is not synced to another player (or is the sync leader itself),
        this should return None.
        If it is part of a (permanent) group, this should also return None.
        """
        if self.sync_status and (leader := self.sync_status.leader):
            return cast("BluesoundPlayerProvider", self.provider).player_map.get(
                (leader.ip, leader.port), None
            )
        return None

    async def setup(self) -> None:
        """Set up the player."""
        await self.update_attributes()
        await self.mass.players.register(self)

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the player."""
        return [
            create_sample_rates_config_entry(
                max_sample_rate=192000,
                safe_max_sample_rate=192000,
                max_bit_depth=24,
                safe_max_bit_depth=24,
            ),
        ]

    async def disconnect(self) -> None:
        """Disconnect the BluOS client and cleanup."""
        if self._listen_task and not self._listen_task.done():
            self._listen_task.cancel()
        if self.client:
            await self.client.close()
        self.connected = False
        self.logger.debug("Disconnected from player API")

    async def stop(self) -> None:
        """Send STOP command to BluOS player."""
        play_state = await self.client.stop(timeout=1)
        if play_state == "stop":
            self._set_polling_dynamic()
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_current_media = None
        self.update_state()

    async def play(self) -> None:
        """Send PLAY command to BluOS player."""
        play_state = await self.client.play(timeout=1)
        if play_state == "stream":
            self._set_polling_dynamic()
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def pause(self) -> None:
        """Send PAUSE command to BluOS player."""
        play_state = await self.client.pause(timeout=1)
        if play_state == "pause":
            self._set_polling_dynamic()
        self.logger.debug("Set BluOS state to %s", play_state)
        self._attr_playback_state = PlaybackState.PAUSED
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to BluOS player."""
        volume_response = await self.client.volume(level=volume_level, timeout=1)
        self.logger.debug(
            "Set BluOS speaker volume to %s, response: %s", volume_level, volume_response
        )
        self._attr_volume_level = volume_level
        self._set_polling_dynamic()
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Send VOLUME MUTE command to BluOS player."""
        await self.client.volume(mute=muted)
        self._attr_volume_muted = muted
        self._set_polling_dynamic()
        self.update_state()

    async def next_track(self) -> None:
        """Send NEXT TRACK command to BluOS player."""
        await self.client.skip()
        self._set_polling_dynamic()
        self.update_state()

    async def previous_track(self) -> None:
        """Send PREVIOUS TRACK command to BluOS player."""
        await self.client.back()
        self._set_polling_dynamic()
        self.update_state()

    async def seek(self, position: int) -> None:
        """Send PLAY command to BluOS player."""
        play_state = await self.client.play(seek=position, timeout=1)
        if play_state in ("stream", "play"):
            self._set_polling_dynamic()
        self._attr_elapsed_time = position
        self._attr_elapsed_time_last_updated = time.time()
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA for BluOS player using the provided URL."""
        self.logger.debug("Play_media called")
        self.logger.debug(media)
        url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        self._track_length = None if "/flow/" in url else self._stream_length(media, url)
        play_state = await self.client.play_url(url, timeout=1)

        # Enable dynamic polling
        if play_state == "stream":
            self._set_polling_dynamic()
            self._attr_playback_state = PlaybackState.PLAYING

        self.logger.debug("Set BluOS state to %s", play_state)

        # Optionally, handle the playback_state or additional logic here
        if play_state in ("PlayerUnexpectedResponseError", "PlayerUnreachableError"):
            raise PlayerCommandFailed("Failed to start playback.")

        # Optimistically update state
        self._attr_current_media = media
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle GROUP command for BluOS player."""
        if not player_ids_to_add and not player_ids_to_remove:
            # nothing to do
            return

        def player_id_to_paired_player(player_id: str) -> PairedPlayer:
            client = cast(
                "BluesoundPlayer", self.provider.get_protocol(player_id, raise_unavailable=True)
            )
            return PairedPlayer(client.ip_address, client.port)

        if player_ids_to_remove:
            for player_id in player_ids_to_remove:
                paired_player = player_id_to_paired_player(player_id)
                try:
                    self.sync_status = await self.client.remove_follower(
                        paired_player.ip, paired_player.port, timeout=3
                    )
                except (PlayerUnexpectedResponseError, PlayerUnreachableError) as err:
                    self.logger.debug("Could not remove players: %s", err)
                    continue
                removed_player = self.provider.get_protocol(player_id)
                if removed_player:
                    cast("BluesoundPlayer", removed_player)._set_polling_dynamic()
                    removed_player._attr_current_media = None
                    removed_player.update_state()

        if player_ids_to_add:
            for player_id in player_ids_to_add:
                paired_player = player_id_to_paired_player(player_id)
                try:
                    await self.client.add_follower(paired_player.ip, paired_player.port, timeout=5)
                except (PlayerUnexpectedResponseError, PlayerUnreachableError) as err:
                    self.logger.debug("Could not add player %s: %s", paired_player, err)
                    continue
                self._attr_group_members.append(player_id)
                added_player = self.provider.get_protocol(player_id)
                if added_player:
                    cast("BluesoundPlayer", added_player)._set_polling_dynamic()
                    added_player.update_state()

        self._set_polling_dynamic()
        self.update_state()

    async def ungroup(self) -> None:
        """Handle UNGROUP command for BluOS player."""
        if not self.sync_status or not (leader := self.sync_status.leader):
            return
        provider = cast("BluesoundPlayerProvider", self.provider)
        if (leader_player_id := provider.player_map.get((leader.ip, leader.port))) and (
            leader_player := provider.get_protocol(leader_player_id)
        ):
            await leader_player.set_members(None, [self.protocol_id])

    async def poll(self) -> None:
        """Poll player for state updates."""
        await self.update_attributes()

    def on_file_requested_again(self) -> None:
        """Poll the player at a short interval after it resumed or seeked by itself."""
        self._set_polling_dynamic()

    async def update_attributes(self) -> None:
        """Update the BluOS player attributes."""
        self.logger.debug("updating %s attributes", self.protocol_id)
        if self.dynamic_poll_count > 0:
            self.dynamic_poll_count -= 1

        try:
            self.status = await self.client.status()
            self._attr_available = True
        except (PlayerUnreachableError, PlayerUnexpectedResponseError) as err:
            self.logger.debug("Player %s status check failed: %s", self.name, err)
            self._attr_available = False
            self._attr_poll_interval = IDLE_POLL_INTERVAL
            self.update_state()
            return

        if self.poll_state == POLL_STATE_DYNAMIC and self.dynamic_poll_count <= 0:
            self.logger.debug("Changing bluos poll state from %s to static", self.poll_state)
            self.poll_state = POLL_STATE_STATIC

        self._attr_playback_state = self._resolve_playback_state()

        # Update polling interval
        if self.poll_state != POLL_STATE_DYNAMIC:
            if self._attr_playback_state == PlaybackState.PLAYING:
                self.logger.debug("Setting playback poll interval")
                self._attr_poll_interval = (
                    END_OF_TRACK_POLL_INTERVAL
                    if self._nears_track_end()
                    else PLAYBACK_POLL_INTERVAL
                )
            else:
                self.logger.debug("Setting idle poll interval")
                self._attr_poll_interval = IDLE_POLL_INTERVAL

        self.sync_status = await self.client.sync_status()
        self._attr_source_list = await self._get_bluesound_sources()

        self._attr_name = self.sync_status.name

        # Update timing
        self._attr_elapsed_time = self.status.seconds
        self._attr_elapsed_time_last_updated = time.time()

        # Only allow volume reports when playing Bluesound as native input
        # E.g. Airplay reports are on a different scale, causing volume jumps
        if self.status.input_id is None:
            if self.sync_status.volume == -1:
                # -1 is fixed volume
                self._attr_volume_level = 100
            else:
                self._attr_volume_level = self.sync_status.volume
        self._attr_volume_muted = self.status.mute

        self.logger.debug(
            "Volume from sync_status: %s, from status: %s",
            self.sync_status.volume,
            self.status.volume,
        )

        provider = cast("BluesoundPlayerProvider", self.provider)
        if not self.sync_status.leader:
            # Player not grouped or player is group leader
            if self.sync_status.followers:
                self._attr_group_members = [
                    provider.player_map[f.ip, f.port]
                    for f in self.sync_status.followers
                    if (f.ip, f.port) in provider.player_map
                ]
            else:
                self._attr_group_members.clear()

            self._resolve_source()
            self._resolve_media()
        else:
            # Player has group leader
            self._attr_group_members.clear()
            leader = self.sync_status.leader
            leader_protocol_id = provider.player_map.get((leader.ip, leader.port), None)
            leader_player = (
                self.mass.players.get_player_by_protocol(leader_protocol_id)
                if leader_protocol_id
                else None
            )
            self._attr_active_source = (
                self.mass.player_queues.queue_id_for(leader_player.player_id)
                if leader_player
                else None
            )

        self.update_state()

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT SOURCE command on the player.

        Will only be called if the PlayerFeature.SELECT_SOURCE is supported.

        :param source: The source(id) to select, as defined in the source_list.
        """
        source_type, source_id = source.split("-", 1)
        if source_type == "preset":
            await self.client.load_preset(preset_id=int(source_id))
        elif source_type == "input":
            await self.client.play_url(source_id)
        self._set_polling_dynamic()
        self.update_state()

    def _resolve_source(self) -> None:
        """Check  PLAYER_SOURCE_MAP for known sources, otherwise create a new source."""

        def resolve_analog_digital_source(source_name: str) -> PlayerSource:
            """Resolve Analog/Digital Source here, avoid duplicate entries in PLAYER_SOURCE_MAP."""
            return PlayerSource(
                id=source_name,
                name=source_name,
                passive=True,
                is_input=True,
                can_play_pause=False,
                can_next_previous=False,
                can_seek=False,
            )

        self.logger.debug(self.status)
        mass_url = self.mass.streams.base_url
        if self.status.stream_url and mass_url in self.status.stream_url:
            self._attr_active_source = None
        elif source_id := (
            self._input_source_ids.get(self.status.input_id or "")
            or self._input_source_ids.get(self.status.stream_url or "")
        ):
            # an input of the player, already listed with its own entry
            self._attr_active_source = source_id
        elif player_source := PLAYER_SOURCE_MAP.get(cast("str", self.status.input_id)):
            self._attr_active_source = self.status.input_id
            self._attr_source_list.append(player_source)
        elif player_source := PLAYER_SOURCE_MAP.get(cast("str", self.status.service)):
            self._attr_active_source = self.status.service
            self._attr_source_list.append(player_source)
        elif player_source := PLAYER_SOURCE_MAP.get(cast("str", self.status.name)):
            self._attr_active_source = self.status.name
            self._attr_source_list.append(player_source)
        elif (name := self.status.name) and ("Analog Input" in name or "Digital Input" in name):
            player_source = resolve_analog_digital_source(name)
            self._attr_active_source = name
            self._attr_source_list.append(player_source)
        else:
            # Library and service playback may omit input_id in a valid BluOS status.
            source_id = self.status.input_id or self.status.service or "bluos_external"
            self._attr_active_source = source_id
            self.logger.debug("Appending new PlayerSource")
            self._attr_source_list.append(
                PlayerSource(
                    id=source_id,
                    name=source_id,
                    passive=True,
                    can_play_pause=True,
                    can_seek=self.status.can_seek,
                    can_next_previous=True,
                )
            )

    def _resolve_media(self) -> None:
        """Resolve currently playing media dependent on available status attributes."""
        image = self.status.image
        if image:
            image_url = image if image.startswith("http") else self.client.base_url + image
        else:
            image_url = None

        self._attr_current_media = PlayerMedia(
            uri=cast("str", self.status.stream_url or self.status.name),
            title=self.status.name,
            artist=self.status.artist,
            album=self.status.album,
            image_url=image_url,
            # keep float as-is; int() here would change the stored precision
            duration=cast("int | None", self.status.total_seconds or None),
        )

    def _resolve_playback_state(self) -> PlaybackState:
        """Resolve the playback state from the reported BluOS transport state."""
        # BluOS reports 'connecting' whenever it is (re)filling its buffer, including
        # while it plays out the tail of a stream that stopped sending. Taking that as
        # idle would end the queue while the player is still making sound, so we hold on
        # to the playing state for a few polls. Beyond that the player is not buffering
        # but stuck, and reporting it idle is what lets playback recover.
        if self.status.state == "connecting" and self._attr_playback_state == PlaybackState.PLAYING:
            self._connecting_polls += 1
            now = time.time()
            if self._connecting_since is None:
                self._connecting_since = now
            if self._plays_own_track():
                # polled faster near its end: hold for the time the polls take at the playback
                # interval, and no longer than the track lasts
                if (
                    now - self._connecting_since < MAX_CONNECTING_POLLS * PLAYBACK_POLL_INTERVAL
                    and (self.status.seconds or 0) < cast("float", self._track_length)
                ):
                    return PlaybackState.PLAYING
            elif self._connecting_polls <= MAX_CONNECTING_POLLS:
                return PlaybackState.PLAYING
        else:
            self._connecting_polls = 0
            self._connecting_since = None
        return PLAYBACK_STATE_MAP[self.status.state]

    async def _get_bluesound_sources(self, timeout: float | None = None) -> list[PlayerSource]:
        """
        Resolve Bluesound presets and inputs to MA PlayerSource.

        :param timeout: The timeout for getting inputs and presets.
        """

        def _preset_to_ma_source(preset: Preset) -> PlayerSource:
            return PlayerSource(
                id=f"preset-{preset.id}",
                name=f"Preset {preset.id:02d}: {preset.name}",
                passive=False,
                can_play_pause=True,
                can_seek=False,
                can_next_previous=True,
            )

        def _input_to_ma_source(bluos_input: Input) -> PlayerSource:
            return PlayerSource(
                id=f"input-{bluos_input.url}",
                name=f"Input: {bluos_input.text}",
                passive=False,
                # the list also holds Bluetooth and services such as Spotify
                is_input=bluos_input.url.startswith(INPUT_URL_PREFIXES),
                can_play_pause=False,
                can_seek=False,
                can_next_previous=False,
            )

        try:
            presets = await self.client.presets(timeout=timeout)
        except PlayerUnexpectedResponseError as err:
            # the secondary of a stereo pair answers with an empty body
            self.logger.debug("Could not read the presets of %s: %s", self.name, err)
            presets = []
        inputs = await self.client.inputs(timeout=timeout)
        inputs_as_sources = [_input_to_ma_source(bluos_input) for bluos_input in inputs]
        self._input_source_ids = {
            key: source.id
            for bluos_input, source in zip(inputs, inputs_as_sources, strict=True)
            if source.is_input
            for key in (bluos_input.id, bluos_input.url)
            if key
        }
        return [_preset_to_ma_source(preset) for preset in presets] + inputs_as_sources

    def _stream_length(self, media: PlayerMedia, url: str) -> float | None:
        """
        Return the seconds the player takes to play the stream of a single item, if known.

        :param media: The media the stream plays.
        :param url: The URL the player gets the stream from.
        """
        if (length := served_duration(media, url)) is None:
            return None
        item = (
            self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
            if media.source_id and media.queue_item_id
            else None
        )
        # the player reports its position in stream time, which runs at the item's speed
        speed = float(item.extra_attributes.get("playback_speed") or 1.0) if item else 1.0
        return length / speed

    def _plays_own_track(self) -> bool:
        """Return whether the player plays the track of its own it was handed last."""
        return (
            self._track_length is not None
            and bool(self.status.stream_url)
            and self.mass.streams.base_url in cast("str", self.status.stream_url)
        )

    def _nears_track_end(self) -> bool:
        """Return whether the track of its own the player plays ends within a playback poll."""
        return (
            self._plays_own_track()
            and cast("float", self._track_length) - (self.status.seconds or 0)
            <= PLAYBACK_POLL_INTERVAL
        )

    def _set_polling_dynamic(self, poll_count: int = 6, poll_interval: float = 0.5) -> None:
        self.poll_state = POLL_STATE_DYNAMIC
        self.dynamic_poll_count = poll_count
        # sub-second interval for dynamic polling; base attr is typed int
        self._attr_poll_interval = poll_interval  # type: ignore[assignment]
