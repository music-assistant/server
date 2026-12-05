"""Bose SoundTouch player implementation."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, cast

import aiohttp
from music_assistant_models.config_entries import ConfigActionResult, ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
)
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.player import (
    DeviceInfo,
    PlayerOption,
    PlayerOptionType,
    PlayerOptionValueType,
    PlayerSource,
)

from music_assistant.constants import (
    MASS_USER_AGENT,
    PlaybackQuality,
    create_sample_rates_config_entry,
)
from music_assistant.helpers.upnp import AVTransport
from music_assistant.helpers.util import format_ip_for_url
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlayerProtocol

from .client import RECONNECT_DELAY, STRING_ENCODING
from .client.schema.enums import Key, PlayStatus, SourceStatus
from .client.schema.models import Info, NowPlaying, Zone, ZoneMember
from .const import (
    ACTION_OVERWRITE_PRESET_1,
    ACTION_OVERWRITE_PRESET_2,
    ACTION_OVERWRITE_PRESET_3,
    ACTION_OVERWRITE_PRESET_4,
    ACTION_OVERWRITE_PRESET_5,
    ACTION_OVERWRITE_PRESET_6,
    COMMAND_SETTLE_TIME,
    CONF_APP_KEY,
    IDLE_POLL_INTERVAL,
    INPUT_SOURCES,
    PLAYBACK_POLL_INTERVAL,
    PLAYER_ID_PREFIX,
    PRESET_IDS,
    REMOTE_RESUME_DELAY,
    REMOTE_SKIP_TIMEOUT,
    SKIP_SETTLE_TIME,
    SOURCE_INVALID,
    SOURCE_STANDBY,
    UPNP_CONTROL_ENDPOINT,
    UPNP_PORT,
    PlayerOptionKeys,
)
from .helpers import extract_preset_id, extract_skip_error, source_id

if TYPE_CHECKING:
    from music_assistant.models.player import Player

    from .client import SoundtouchDevice
    from .provider import BoseSoundTouchProvider


class BoseSoundTouchPlayer(PlayerProtocol):
    """Bose SoundTouch player in Music Assistant."""

    def __init__(
        self,
        provider: BoseSoundTouchProvider,
        protocol_id: str,
        client: SoundtouchDevice,
        info: Info,
    ) -> None:
        """Initialize the Player."""
        super().__init__(provider, protocol_id)
        self._client = client
        self._device_id = info.device_id
        # Native announcements require a Bose developer app key; when configured the
        # speaker plays them as an overlay (ducking and resuming the current playback).
        app_key = self.provider.get_setup_value(CONF_APP_KEY)
        self._app_key = str(app_key) if app_key else None
        self._update_lock = asyncio.Lock()

        self._listener_task: asyncio.Task[None] | None = None

        self._supported_player_options: set[PlayerOptionKeys] = set()
        # source the speaker reports in now_playing (e.g. UPNP, BLUETOOTH, INVALID_SOURCE)
        self._speaker_source: str | None = None
        # monotonic time of the last command this provider sent to the speaker; state
        # changes right after it are ours, not a press on the speaker's remote
        self._last_command_at = 0.0
        self._skip_forwarded_at = 0.0
        self._remote_play_at = 0.0

    async def setup(self, info: Info) -> None:
        """Fetch the initial state of the speaker."""
        self.set_static_attributes(info)

        # initial refresh no lock needed
        await self._refresh_volume()
        await self._refresh_now_playing()
        await self._refresh_zone()
        await self._refresh_sources()

        # initialize options
        if not self._supported_player_options:
            self._supported_player_options.add(PlayerOptionKeys.NETWORK_NAME)
            bass_capability = await self._client.get_bass_capabilities()
            if bass_capability.available:
                self._supported_player_options.add(PlayerOptionKeys.BASS)
        await self._refresh_options()

        self.update_state()

    async def on_attach(self, player: Player) -> None:
        """Listen to the updates the speaker pushes while the protocol is attached."""
        self._listener_task = self.mass.create_task(self._listen())

    def set_static_attributes(self, info: Info) -> None:
        """Set static attributes."""
        self._attr_needs_poll = True
        self._attr_poll_interval = IDLE_POLL_INTERVAL
        self._attr_available = True
        self._attr_type = PlayerType.PLAYER
        self._attr_supported_features = {
            PlayerFeature.POWER,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PAUSE,
            PlayerFeature.NEXT_PREVIOUS,
            PlayerFeature.SELECT_SOURCE,
            PlayerFeature.SET_MEMBERS,
            PlayerFeature.OPTIONS,
            PlayerFeature.PLAY_MEDIA,
        }
        if self._app_key:
            self._attr_supported_features.add(PlayerFeature.PLAY_ANNOUNCEMENT)

        self._attr_name = info.name
        self._attr_can_group_with = {self.provider.instance_id}
        self._attr_device_info = DeviceInfo(
            model=info.model or "Bose SoundTouch",
            manufacturer="Bose",
            software_version=info.software_version,
        )
        self._attr_device_info.add_identifier(IdentifierType.UUID, info.device_id)
        # DeviceInfo holds one value per identifier type, and the speaker reports one
        # interface per entry: take the first, which is the one we are connected on
        if info.mac_addresses:
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, info.mac_addresses[0])
        if info.ip_addresses:
            self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, info.ip_addresses[0])

    async def poll(self) -> None:
        """Poll the speaker as a safety net for missed websocket events."""
        async with self._update_lock:
            try:
                await self._refresh_now_playing()
                await self._refresh_volume()
                await self._refresh_zone()
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                self.logger.debug("Poll failed for %s: %s", self.name, err)
                self._attr_available = False
                self.update_state()
                return
        self._attr_available = True
        self._attr_poll_interval = (
            PLAYBACK_POLL_INTERVAL
            if self._attr_playback_state == PlaybackState.PLAYING
            else IDLE_POLL_INTERVAL
        )
        self.update_state()

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        if self._listener_task:
            self._listener_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener_task
            self._listener_task = None
        await super().on_detach()

    # --- Player commands ---

    async def power(self, powered: bool) -> None:
        """Handle POWER command on the player."""
        now_playing = await self._client.get_now_playing()
        currently_on = False
        if now_playing.content_item and now_playing.content_item.source:
            currently_on = now_playing.content_item.source != SOURCE_STANDBY
        if powered != currently_on:
            # the POWER key toggles standby, so only send it when a change is needed
            await self._client.press_key(Key.POWER)
        self._attr_powered = powered
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        # the device takes volume and mute in one call, so pass the mute it already
        # holds: a volume change is not an unmute
        await self._client.set_volume(volume_level, mute=bool(self.volume_muted))
        self._attr_volume_level = volume_level
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME_MUTE command on the player."""
        volume = await self._client.get_volume()
        if volume.mute_enabled != muted:
            # the MUTE key toggles mute, so only send it when a change is needed
            await self._client.press_key(Key.MUTE)
        self._attr_volume_muted = muted
        self.update_state()

    async def play(self) -> None:
        """Handle PLAY (resume) command."""
        if self._streams_music_assistant() and (queue_id := self._queue_id()):
            # the speaker resumes a paused stream with a Range request that a live stream
            # can not answer, so let the queue start a new stream at the position instead
            await self.mass.player_queues.resume(queue_id)
            return
        await self._client.press_key(Key.PLAY)
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media."""
        async with self._update_lock:
            self._last_command_at = time.monotonic()
            media.uri = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
            # clear any pending AVT state to avoid wedging on rapid play_media
            self.logger.debug("Starting to play %s.", media.title)
            await self.avt.stop()
            await self.avt.set_url(media)
            await self.avt.play()
            # a slow start can outlast COMMAND_SETTLE_TIME, so the PLAY it causes must
            # still count as our own and not as a press on the remote
            self._last_command_at = time.monotonic()
            self._attr_current_media = media
            self._attr_elapsed_time = 0
            self._attr_elapsed_time_last_updated = time.time()
            self._attr_poll_interval = PLAYBACK_POLL_INTERVAL
        self.update_state()

    async def stop(self) -> None:
        """Stop command."""
        self._last_command_at = time.monotonic()
        if self._streams_music_assistant():
            # the STOP key leaves the speaker in PAUSE_STATE on the old stream url, which
            # routes the next play to an unpause of a stream that no longer exists; a UPnP
            # Stop ends the stream so the next play starts a new one at the position
            await self.avt.stop()
            self._attr_playback_state = PlaybackState.IDLE
            self.update_state()
            return
        await self._client.press_key(Key.STOP)

    async def pause(self) -> None:
        """Handle PAUSE command on a native source."""
        await self._client.press_key(Key.PAUSE)
        self._attr_playback_state = PlaybackState.PAUSED
        self.update_state()

    async def next_track(self) -> None:
        """Handle NEXT_TRACK command on a native source."""
        await self._client.press_key(Key.NEXT_TRACK)

    async def previous_track(self) -> None:
        """Handle PREVIOUS_TRACK command on a native source."""
        await self._client.press_key(Key.PREV_TRACK)

    async def select_source(self, source: str) -> None:
        """Handle SELECT_SOURCE command on the player."""
        source_name, _, source_account = source.partition(":")
        await self._client.select_source(source_name, source_account or None)
        await self._refresh_now_playing()

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """Handle (native) playback of an announcement on the player."""
        if not self._app_key:
            return
        self.logger.debug("Playing announcement %s on %s", announcement.uri, self.name)
        await self._client.play_notification(self._app_key, announcement.uri, volume_level)
        # the notification API reports no completion, so wait out the announcement here:
        # its audio is only served for as long as this call is running
        duration = await self.mass.streams.get_announcement_duration(announcement)
        await asyncio.sleep(duration or 10)

    async def set_option(self, option_key: str, option_value: PlayerOptionValueType) -> None:
        """Set player option."""
        match option_key:
            case PlayerOptionKeys.NETWORK_NAME:
                await self._client.set_name(str(option_value))
            case PlayerOptionKeys.BASS:
                await self._client.set_bass(int(option_value))

        await self._refresh_options()

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command using the SoundTouch multiroom zone API."""

        def get_zone(player_ids: list[str]) -> Zone:
            members: list[ZoneMember] = []
            for player_id in player_ids:
                player = self.provider.get_protocol(player_id)
                if isinstance(player, BoseSoundTouchPlayer) and (ip_address := player.ip_address):
                    members.append(ZoneMember(ip=ip_address, mac=player.device_id))
            return Zone(
                leader=ZoneMember(ip=self.ip_address, mac=self._device_id),
                members=members,
            )

        current_zone = await self._client.get_zone()
        if not current_zone.members and player_ids_to_add:
            # create a new zone
            self.logger.debug("Creating a new zone.")
            zone = get_zone(player_ids_to_add)
            await self._client.set_zone(zone)
            await self._refresh_zone()
            return
        self.logger.debug("Updating an existing zone.")

        # update a current zone
        if player_ids_to_add:
            zone = get_zone(player_ids_to_add)
            await self._client.add_zone_members(zone)

        if player_ids_to_remove:
            zone = get_zone(player_ids_to_remove)
            await self._client.remove_zone_members(zone)

        await self._refresh_zone()

    # --- Public helpers ---

    @property
    def device_id(self) -> str:
        """Return the Bose SoundTouch device id of this player."""
        return self._device_id

    @property
    def ip_address(self) -> str:
        """Return the address this speaker is currently reached on."""
        return self._client.session_config.ip

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        # by far the most consistent results with mp3. flac is flakier.
        return PlaybackQuality.COMPRESSED

    @property
    def avt(self) -> AVTransport:
        """UPnP AVTransport of the speaker."""
        return AVTransport(
            client=self.mass.http_session,
            ctrl_url=f"http://{format_ip_for_url(self.ip_address)}:{UPNP_PORT}/{UPNP_CONTROL_ENDPOINT}",
            user_agent=MASS_USER_AGENT,
            encoding=STRING_ENCODING,
        )

    def update_ip_address(self, ip_address: str) -> None:
        """Update the speaker's IP address after a (re)discovery."""
        if ip_address == self._client.session_config.ip:
            return
        self.logger.debug("Address updated to %s for player %s", ip_address, self.name)
        self._client.session_config.ip = ip_address
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, ip_address)
        self.update_state()

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Get config entries."""
        base_entries = await super().get_config_entries()

        default_entries = [
            create_sample_rates_config_entry(max_sample_rate=192000, max_bit_depth=24),
        ]

        current_presets = await self._client.get_presets()
        preset_ids = [x.id_ for x in current_presets.presets if isinstance(x.id_, int)]

        preset_entries = [
            ConfigEntry(
                key=preset_action,
                type=ConfigEntryType.ACTION,
                translation_key="action_overwrite_preset"
                if preset_id not in preset_ids
                else "action_overwrite_preset_preset_available",
                action=preset_action,
                translation_params=[str(preset_id)],
            )
            for preset_id, preset_action in enumerate(
                (
                    ACTION_OVERWRITE_PRESET_1,
                    ACTION_OVERWRITE_PRESET_2,
                    ACTION_OVERWRITE_PRESET_3,
                    ACTION_OVERWRITE_PRESET_4,
                    ACTION_OVERWRITE_PRESET_5,
                    ACTION_OVERWRITE_PRESET_6,
                ),
                1,
            )
        ]

        # preset first, as the others are advanced
        return preset_entries + base_entries + default_entries

    async def handle_config_action(
        self, action: str
    ) -> list[ConfigEntry] | ConfigActionResult | None:
        """Handle config actions."""
        mapping_preset_int = {
            ACTION_OVERWRITE_PRESET_1: 1,
            ACTION_OVERWRITE_PRESET_2: 2,
            ACTION_OVERWRITE_PRESET_3: 3,
            ACTION_OVERWRITE_PRESET_4: 4,
            ACTION_OVERWRITE_PRESET_5: 5,
            ACTION_OVERWRITE_PRESET_6: 6,
        }
        if action in mapping_preset_int:
            preset_id = mapping_preset_int.get(action, 1)
            self.logger.debug("Storing preset %s", preset_id)
            await self._client.store_preset(
                preset_id,
                f"{self.mass.webserver.base_url}/{self.provider.instance_id}/{preset_id}",
            )
            return await self.get_config_entries()

        return await super().handle_config_action(action)

    # --- Private helpers ---

    async def _listen(self) -> None:
        """Handle the push updates the speaker sends over its notification channel."""

        def mark_available() -> None:
            if not self._attr_available:
                self._attr_available = True
                self.update_state()
            # updates pushed while we were disconnected are lost: catch up once
            self.mass.create_task(self.poll())

        while True:
            try:
                async with contextlib.aclosing(
                    self._client.websocket_notification_loop(on_connect=mark_available)
                ) as notifications:
                    async for message in notifications:
                        await self._handle_update_message(message)
            except asyncio.CancelledError:
                raise
            except Exception:
                # the client reconnects on its own, so only a failure of our own handling
                # gets here - and nothing restarts this task if we let it end
                self.logger.exception(
                    "Failed to handle a SoundTouch notification for %s. Retrying in %ss",
                    self.name,
                    RECONNECT_DELAY,
                )
                await asyncio.sleep(RECONNECT_DELAY)

    async def _handle_update_message(self, message: str) -> None:
        """Handle a single websocket notification message."""
        if (skip_key := extract_skip_error(message)) is not None:
            await self._handle_remote_skip(skip_key)
            return
        # a physical preset button press maps to the configured Music Assistant media;
        # the bulk "presetsUpdated" notification (which lists all presets) is not a press
        if (
            "presetsUpdated" not in message
            and (preset_id := extract_preset_id(message)) is not None
        ):
            await self._handle_preset(preset_id)
            return
        if self._update_lock.locked():
            # ignore message as we poll regularly too, and polling is the ultimate truth
            return
        async with self._update_lock:
            try:
                if "volumeUpdated" in message:
                    await self._refresh_volume()
                if "nowPlayingUpdated" in message:
                    await self._refresh_now_playing()
                if "zoneUpdated" in message:
                    await self._refresh_zone()
                if "bassUpdated" in message:
                    await self._refresh_options({PlayerOptionKeys.BASS})
                if "infoUpdated" in message:
                    await self._refresh_options({PlayerOptionKeys.NETWORK_NAME})
                self.update_state()
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                self.logger.debug("Failed to refresh state for %s: %s", self.name, err)

    async def _handle_preset(self, preset_id: int) -> None:
        """Play the Music Assistant media configured for the given preset button."""
        if preset_id not in PRESET_IDS:
            return
        # preset buttons are mapped once on the provider, shared by all its speakers
        media_id = cast("BoseSoundTouchProvider", self.provider).get_preset_media(preset_id)
        if not media_id:
            self.logger.warning(
                "Preset %s pressed on %s but no media is configured", preset_id, self.name
            )
            return
        self.logger.info("Preset %s pressed on %s, playing %s", preset_id, self.name, media_id)
        if (player := self.player) is None:
            return
        queue_id = player.synced_to or player.player_id
        try:
            await self.mass.player_queues.play_media(queue_id=queue_id, media=media_id)
        except MediaNotFoundError:
            self.logger.error(
                "Unable to play media for preset %s, as the media does not exist.", preset_id
            )
        except MusicAssistantError:
            self.logger.exception("Unable to play media for preset %s", preset_id)

    async def _handle_remote_skip(self, skip_key: Key) -> None:
        """Forward a NEXT/PREV press on the speaker's remote to the Music Assistant queue."""
        if self._attr_active_source != self.protocol_id or (queue_id := self._queue_id()) is None:
            # a native source is playing; its own skip failure is not ours to handle
            return
        self.logger.debug("Remote %s pressed on %s, forwarding to queue", skip_key, self.name)
        self._skip_forwarded_at = self._last_command_at = time.monotonic()
        try:
            async with asyncio.timeout(REMOTE_SKIP_TIMEOUT):
                if skip_key == Key.NEXT_TRACK:
                    await self.mass.player_queues.next(queue_id)
                else:
                    await self.mass.player_queues.previous(queue_id)
        except (MusicAssistantError, TimeoutError) as err:
            self.logger.warning("Unable to forward remote %s on %s: %s", skip_key, self.name, err)

    async def _resume_after_remote_play(self) -> None:
        """Restart the queue stream after PLAY was pressed on the speaker's remote."""
        if self._last_command_at > self._remote_play_at:
            # a command of ours (e.g. a stream restart by the queue) already took over
            return
        async with self._update_lock:
            try:
                # a single press can flicker PAUSE/PLAY/PAUSE, so act on the settled state
                await self._refresh_now_playing()
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                self.logger.debug("Failed to refresh state for %s: %s", self.name, err)
                return
        # publish the settled state, also when no restart follows (e.g. back on PAUSE)
        self.update_state()
        if (
            self._attr_playback_state != PlaybackState.PLAYING
            or not self._streams_music_assistant()
            or (queue_id := self._queue_id()) is None
        ):
            return
        self.logger.debug("Remote PLAY pressed on %s, restarting the queue stream", self.name)
        self._last_command_at = time.monotonic()
        try:
            await self.mass.player_queues.resume(queue_id, fade_in=False)
        except MusicAssistantError as err:
            self.logger.warning("Unable to resume %s after remote PLAY: %s", self.name, err)

    def _streams_music_assistant(self) -> bool:
        """Return whether the speaker renders, or was stopped on, a Music Assistant stream."""
        # a UPnP Stop leaves the speaker on INVALID_SOURCE while the queue still owns it
        return self._attr_active_source == self.protocol_id and self._speaker_source in (
            "UPNP",
            SOURCE_INVALID,
        )

    def _queue_id(self) -> str | None:
        """Return the id of the queue that feeds this speaker (None while unattached)."""
        if (player := self.player) is None:
            return None
        return player.synced_to or player.player_id

    async def _refresh_volume(self) -> None:
        """Refresh volume state from the speaker."""
        volume = await self._client.get_volume()
        self._attr_volume_level = volume.actual_volume
        self._attr_volume_muted = volume.mute_enabled

    async def _refresh_now_playing(self) -> None:
        """Refresh playback state from the speaker."""
        self._update_state_from_now_playing(await self._client.get_now_playing())

    async def _refresh_options(self, update_options: set[PlayerOptionKeys] | None = None) -> None:
        """Refresh available player options."""
        if update_options is None:
            # update all
            update_options = self._supported_player_options

        def _update_option_attr(update_option: PlayerOption) -> None:
            index: int | None = None
            for idx, option in enumerate(self._attr_options):
                if option.key == update_option.key:
                    index = idx
                    break
            if index is None:
                self._attr_options.append(update_option)
            else:
                self._attr_options[index] = update_option

        for option in update_options:
            match option:
                case PlayerOptionKeys.NETWORK_NAME:
                    info = await self._client.get_info()
                    _update_option_attr(
                        PlayerOption(
                            key=PlayerOptionKeys.NETWORK_NAME,
                            translation_key=PlayerOptionKeys.NETWORK_NAME,
                            name=PlayerOptionKeys.NETWORK_NAME,
                            type=PlayerOptionType.STRING,
                            value=info.name,
                            read_only=True,  # TODO: make that non-read-only
                        )
                    )
                case PlayerOptionKeys.BASS:
                    old_option: PlayerOption | None = None
                    for _option in self._attr_options:
                        if _option.key == PlayerOptionKeys.BASS:
                            old_option = _option
                            break
                    if (
                        old_option
                        and old_option.min_value is not None
                        and old_option.max_value is not None
                    ):
                        bass_min = int(old_option.min_value)
                        bass_max = int(old_option.max_value)
                    else:
                        bass_capability = await self._client.get_bass_capabilities()
                        if bass_capability.minimum is None or bass_capability.maximum is None:
                            self.logger.debug("Speaker %s reported no bass range", self.name)
                            continue
                        bass_min = bass_capability.minimum
                        bass_max = bass_capability.maximum
                    bass = await self._client.get_bass()
                    if bass.actual_bass is None:
                        self.logger.debug("Speaker %s reported no bass value", self.name)
                        continue
                    _update_option_attr(
                        PlayerOption(
                            key=PlayerOptionKeys.BASS,
                            translation_key=PlayerOptionKeys.BASS,
                            name=PlayerOptionKeys.BASS,
                            type=PlayerOptionType.INTEGER,
                            value=bass.actual_bass,
                            min_value=bass_min,
                            max_value=bass_max,
                            step=1,
                        )
                    )

    async def _refresh_sources(self) -> None:
        """Refresh the list of selectable native sources from the speaker."""
        try:
            sources = await self._client.get_sources()
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            self.logger.debug("Failed to fetch sources for %s: %s", self.name, err)
            return
        self._attr_source_list = []
        for source in sources.sources:
            if source.source and source.source_name and source.status == SourceStatus.READY:
                self._attr_source_list.append(
                    PlayerSource(
                        id=source_id(source.source, source.source_account),
                        name=source.source_name,
                        passive=False,
                        is_input=source.source in INPUT_SOURCES,
                        can_play_pause=True,
                        can_seek=False,
                        can_next_previous=True,
                    )
                )

    async def _refresh_zone(self) -> None:
        """Refresh multiroom zone (group) membership from the speaker."""
        zone = await self._client.get_zone()
        if zone.leader and zone.leader.mac == self._device_id and zone.members:
            members = [self.protocol_id]
            members.extend(
                f"{PLAYER_ID_PREFIX}{member_id}"
                for member_id in [x.mac for x in zone.members]
                if member_id != self._device_id
            )
            self._attr_group_members = members
        else:
            self._attr_group_members = []

    def _update_state_from_now_playing(self, now_playing: NowPlaying) -> None:
        """Update player state from a now_playing snapshot."""
        source = (
            now_playing.content_item.source if now_playing.content_item is not None else None
        ) or now_playing.source
        if (
            source == SOURCE_INVALID
            and time.monotonic() - self._skip_forwarded_at < SKIP_SETTLE_TIME
        ):
            # a failed skip on the remote drops the speaker's source while the queue
            # already starts the next track: not a stop
            return
        self._speaker_source = source
        previous_state = self._attr_playback_state
        self._attr_powered = source != SOURCE_STANDBY
        if not self._attr_powered:
            self._attr_playback_state = PlaybackState.IDLE
            self._attr_active_source = None
            self._attr_current_media = None
            return

        if now_playing.play_status in [PlayStatus.PLAY_STATE, PlayStatus.BUFFERING_STATE]:
            self._attr_playback_state = PlaybackState.PLAYING
        elif now_playing.play_status == PlayStatus.PAUSE_STATE:
            self._attr_playback_state = PlaybackState.PAUSED
        else:
            self._attr_playback_state = PlaybackState.IDLE

        if now_playing.time_information and now_playing.time_information.position is not None:
            self._attr_elapsed_time = float(now_playing.time_information.position)
            self._attr_elapsed_time_last_updated = time.time()

        active_queue = self.mass.player_queues.get(self.player.player_id) if self.player else None
        if (
            active_queue
            and active_queue.current_item
            and now_playing.content_item
            and now_playing.content_item.source == "UPNP"
        ):
            # Music Assistant is the active source; audio is rendered via the linked
            # protocol and Music Assistant owns the metadata, so don't override it here.
            self._attr_active_source = self.protocol_id
            # resuming a paused UPnP stream plays a few seconds and then stalls,
            # so let Music Assistant stop and restart the stream at the position instead
            self._attr_supported_features.discard(PlayerFeature.PAUSE)
            if (
                previous_state == PlaybackState.PAUSED
                and self._attr_playback_state == PlaybackState.PLAYING
                and time.monotonic() - self._last_command_at > COMMAND_SETTLE_TIME
            ):
                # PLAY on the speaker's own remote: the speaker can not resume the live
                # stream itself (its Range request fails), so the queue restarts it
                self._remote_play_at = time.monotonic()
                self.mass.call_later(
                    REMOTE_RESUME_DELAY,
                    self._resume_after_remote_play,
                    task_id=f"soundtouch_remote_resume_{self.protocol_id}",
                )
            return
        self._attr_supported_features.add(PlayerFeature.PAUSE)
        if now_playing.content_item and now_playing.content_item.source:
            # a native source (Bluetooth, AUX, Spotify, ...) is playing on the speaker
            if now_playing.content_item.source != SOURCE_INVALID:
                # SOURCE_INVALID is some API flakiness
                self._attr_active_source = source_id(
                    now_playing.content_item.source, now_playing.content_item.source_account
                )
            if (
                now_playing.track
                or now_playing.artist
                or now_playing.album
                or now_playing.content_item.item_name
            ):
                image_url = now_playing.art.url if now_playing.art is not None else None
                duration = (
                    now_playing.time_information.total
                    if now_playing.time_information is not None
                    else None
                )
                self._attr_current_media = PlayerMedia(
                    uri=f"soundtouch://{now_playing.content_item.source}",
                    media_type=MediaType.UNKNOWN,
                    title=now_playing.track or now_playing.content_item.item_name,
                    artist=now_playing.artist,
                    album=now_playing.album,
                    image_url=image_url,
                    duration=duration,
                    source_id=self._attr_active_source,
                )
            else:
                self._attr_current_media = None
