"""Chromecast Player implementation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry
    from music_assistant_models.event import MassEvent
    from music_assistant_models.player_queue import PlayerQueue

import pychromecast
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    EventType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.media_items import Track
from music_assistant_models.player import PlayerSource
from pychromecast import IDLE_APP_ID
from pychromecast.const import CAST_TYPE_CHROMECAST
from pychromecast.controllers.media import (
    MEDIA_PLAYER_ERROR_CODES,
    STREAM_TYPE_BUFFERED,
    STREAM_TYPE_LIVE,
)
from pychromecast.controllers.multizone import MultizoneController
from pychromecast.error import PyChromecastError
from pychromecast.socket_client import (
    CONNECTION_STATUS_CONNECTED,
    CONNECTION_STATUS_DISCONNECTED,
    ConnectionStatus,
)

from music_assistant.constants import (
    MASS_LOGO_ONLINE,
    VERBOSE_LOG_LEVEL,
    IcyMetadata,
    PlaybackQuality,
)
from music_assistant.helpers.player import served_duration
from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.models.player import DeviceInfo, Player, PlayerMedia
from music_assistant.models.player_protocol import (
    Delivery,
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
)

from .constants import (
    APP_LAUNCH_TIMEOUT,
    APP_MEDIA_RECEIVER,
    APP_QUIT_DELAY,
    APP_TRACK_CHANGE_TIME,
    CAST_LYRICS_FETCH_TIMEOUT,
    CAST_LYRICS_NAMESPACE_POLL_INTERVAL,
    CAST_LYRICS_NAMESPACE_TIMEOUT,
    CAST_PLAYER_CONFIG_ENTRIES,
    CONF_DEFER_IDLE_VOLUME,
    CONF_ENTRY_DEFER_IDLE_VOLUME,
    CONF_ENTRY_SAMPLE_RATES_CAST,
    CONF_ENTRY_SAMPLE_RATES_CAST_GROUP,
    CONF_USE_MASS_APP,
    DASHBOARD_KEEPALIVE_SUFFIXES,
    DASHBOARD_NAMESPACE,
    MASS_APP_ID,
    MAX_CAST_LYRICS_BYTES,
    SECTION_START_TOLERANCE,
    SENDSPIN_CAST_APP_ID,
)
from .helpers import (
    CastStatusListener,
    ChromecastInfo,
    disconnect_cast,
    is_google_device,
)
from .receiver_commands import MassCastCommandController

if TYPE_CHECKING:
    from pychromecast import Chromecast
    from pychromecast.controllers import BaseController
    from pychromecast.controllers.media import MediaStatus
    from pychromecast.controllers.receiver import CastStatus

    from .provider import ChromecastProvider

# takes what a client that is stopped on purpose still logs
_STOPPED_CLIENT_LOGGER = logging.getLogger(f"{__name__}.stopped_client")
_STOPPED_CLIENT_LOGGER.disabled = True


class ChromecastPlayer(PlayerProtocol):
    """Chromecast Player."""

    active_cast_group: str | None = None
    # when the track change of another party's app is taken as the end of its playback
    _app_track_change_ends: float | None = None
    # a quit that is already on the wire cannot be recalled, so a receiver that
    # still reports our app is no longer proof that the session is usable
    app_quit_sent: bool = False
    # whether the playback the receiver last reported was a Music Assistant session,
    # taken while it plays: once it ends the receiver may no longer say what it played
    _playing_own_session: bool = False
    # the stream of a universal group the device was handed last, left once another app has it
    _group_stream: PlayerMedia | None = None
    # Cast reports the running app accurately, and only a foreign app is listed as source
    _attr_trusts_reported_source = True
    _unsub_queue_time: Callable[[], None] | None = None
    # the track whose lyrics were last requested for the receiver, and the task sending them
    _lyrics_key: str | None = None
    _lyrics_task_id: str | None = None
    # the client of the device, connected at every attach
    cc: Chromecast

    def __init__(
        self,
        provider: ChromecastProvider,
        protocol_id: str,
        cast_info: ChromecastInfo,
    ) -> None:
        """Init."""
        super().__init__(provider, protocol_id)
        if cast_info.is_audio_group and cast_info.is_multichannel_group:
            player_type = PlayerType.MULTI_CHANNEL
            self._attr_channel_layout = ChannelLayout.STEREO
        elif cast_info.is_audio_group:
            player_type = PlayerType.GROUP
        else:
            player_type = PlayerType.PLAYER
        if not cast_info.is_audio_group and not is_google_device(cast_info):
            # Non-Google devices are generic Chromecast receivers: Cast is an output of
            # the device, next to its own protocol (a TV, a speaker of another brand)
            self._attr_role = ProtocolRole.AUDIO
        self.status_listener: CastStatusListener | None = None
        self.cast_info = cast_info
        self.mz_controller: MultizoneController | None = None
        self.command_controller: MassCastCommandController | None = None
        self._bridge_task: asyncio.Task[None] | None = None
        self.on_app_status_changed: Callable[[str | None], None] | None = None
        self.last_poll = 0.0
        self.last_multichannel_check = 0.0
        self.flow_meta_checksum: str | None = None
        self._lyrics_key = None
        self._lyrics_task_id = f"cast_lyrics_{protocol_id}"
        self._app_quit_task_id: str = f"cast_quit_app_{protocol_id}"
        self._app_track_change_task_id: str = f"cast_app_track_change_{protocol_id}"
        self._media_error_reported = False
        # a volume set while idle, kept back until playback starts (see volume_set)
        self._pending_volume: int | None = None
        # controllers registered with register_client_handler
        self._client_handlers: list[BaseController] = []
        # set static variables
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PAUSE,
            PlayerFeature.NEXT_PREVIOUS,
            PlayerFeature.ENQUEUE,
            PlayerFeature.SEEK,
        }
        self._attr_name = self.cast_info.friendly_name
        self._attr_available = False
        self._attr_needs_poll = True
        self._attr_type = player_type
        # Disable TVs by default (can be enabled manually by the user): a video device
        # recognized by its name. Speakers and groups are never disabled by their name.
        enabled_by_default = True
        if cast_info.cast_type == CAST_TYPE_CHROMECAST:
            for exclude in ("tv", "/12", "PUS", "OLED"):
                if exclude.lower() in cast_info.friendly_name.lower():
                    enabled_by_default = False
        self._attr_enabled_by_default = enabled_by_default

        self._attr_device_info = DeviceInfo(
            model=self.cast_info.model_name,
            manufacturer=self.cast_info.manufacturer or "",
        )
        # add mac/IP identifiers for protocol-matching
        # (but skip for groups since they don't have a real IP/MAC)
        if not cast_info.is_audio_group:
            self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, self.cast_info.host)
            # Only add MAC address if it's valid (not 00:00:00:00:00:00)
            if is_valid_mac_address(self.cast_info.mac_address):
                self._attr_device_info.add_identifier(
                    IdentifierType.MAC_ADDRESS, self.cast_info.mac_address
                )
        self._attr_device_info.add_identifier(IdentifierType.UUID, str(self.cast_info.uuid))
        self._attr_device_info.add_identifier(IdentifierType.CAST_UUID, str(self.cast_info.uuid))

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of a receiver in how it wants its audio delivered."""
        return {
            # a receiver pauses, resumes and seeks by asking for a part of a track
            PlaybackQuirk.FETCHES_FILES,
            # a Nest Hub or Home Mini stops with an error on a file that ends early
            PlaybackQuirk.REQUIRES_COMPLETE_FILES,
        }

    @property
    def can_seek_in_file(self) -> bool:
        """Return whether a Google receiver, not a group, reports it can seek in what it plays."""
        # the Samsung Music Frame reports a seek just past what it holds as done but plays on,
        # other brands are untested, and any member of a Cast group may be the one that fetches
        if self.cast_info.is_audio_group or not is_google_device(self.cast_info):
            return False
        return bool(self.cc.media_controller.status.supports_seek)

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs a receiver plays, with FLAC as an HLS stream in 16 bit up to 48 kHz."""
        # FLAC has no size before it is encoded: as HLS a track declares its length, so a
        # receiver pauses, resumes and seeks in it. Over HLS, FLAC in 24 bit stalls on a receiver
        return [
            PlayableFormat(ContentType.FLAC, (44100, 48000), (16,), (Delivery.HLS,))
            if fmt.codec == ContentType.FLAC
            else fmt
            for fmt in super().playable_formats
        ]

    @property
    def default_icy_metadata(self) -> IcyMetadata | None:
        """Return None: a receiver never asks for it, its titles go over the Cast connection."""
        return None

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        return PlaybackQuality.COMPRESSED

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level, which plays a live source with the shortest delay."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the given player (if any)."""
        if self.type == PlayerType.GROUP:
            return [
                *CAST_PLAYER_CONFIG_ENTRIES,
                CONF_ENTRY_SAMPLE_RATES_CAST_GROUP,
            ]

        return [
            *CAST_PLAYER_CONFIG_ENTRIES,
            CONF_ENTRY_SAMPLE_RATES_CAST,
            CONF_ENTRY_DEFER_IDLE_VOLUME,
        ]

    async def stop(self) -> None:
        """Send STOP command to given player."""
        if self.type == PlayerType.GROUP:
            await asyncio.to_thread(self.cc.media_controller.stop)
            return
        if self.cc.app_id not in (MASS_APP_ID, APP_MEDIA_RECEIVER):
            # another app is casting to the device, release it right away
            await self._quit_app()
            return
        if self.cc.media_controller.status.media_session_id is not None:
            # a stop is refused by the cast library when nothing was ever loaded
            await asyncio.to_thread(self.cc.media_controller.stop)
        self._schedule_app_release()

    def cancel_pending_app_quit(self) -> None:
        """Cancel a pending release of the receiver app, to keep the device claimed."""
        self.mass.cancel_timer(self._app_quit_task_id)
        # a quit that already fired runs as a task under the same id,
        # which only cancel_task reaches
        self.mass.cancel_task(self._app_quit_task_id)

    async def play(self) -> None:
        """Send PLAY command to given player."""
        await asyncio.to_thread(self.cc.media_controller.play)

    async def pause(self) -> None:
        """Send PAUSE command to given player."""
        await asyncio.to_thread(self.cc.media_controller.pause)

    async def next_track(self) -> None:
        """Handle NEXT TRACK command for given player."""
        await asyncio.to_thread(self.cc.media_controller.queue_next)

    async def previous_track(self) -> None:
        """Handle PREVIOUS TRACK command for given player."""
        await asyncio.to_thread(self.cc.media_controller.queue_prev)

    async def seek(self, position: int) -> None:
        """Handle SEEK command on the player, which keeps playing or stays paused."""
        media_controller = self.cc.media_controller
        # the library's seek asks the receiver to start playback, which unpauses it; a seek
        # without a resume state keeps the state it has
        await asyncio.to_thread(
            media_controller.send_message,
            data={
                "type": "SEEK",
                "currentTime": position,
                "mediaSessionId": media_controller.status.media_session_id,
            },
            inc_session_id=True,
        )

    async def power(self, powered: bool) -> None:
        """Send POWER command to given player (only for Cast Groups)."""
        if powered:
            await self._launch_app()
            self._attr_active_source = None
        else:
            self._attr_active_source = None
            await self._quit_app()
        # optimistically update the state
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to given player, or keep it back while idle if so configured."""
        if self.cc.app_id in (None, IDLE_APP_ID) and self.config.get_value(
            CONF_DEFER_IDLE_VOLUME, False
        ):
            # the receiver would accept the volume but keep playing at the old level
            # once an app starts, so keep it back until playback starts
            self._pending_volume = volume_level
            self._attr_volume_level = volume_level
            self.update_state()
            return
        self._pending_volume = None
        # Round to 2 decimal places to avoid floating-point precision issues
        await asyncio.to_thread(self.cc.set_volume, round(volume_level / 100, 2))

    async def volume_mute(self, muted: bool) -> None:
        """Send VOLUME MUTE command to given player."""
        await asyncio.to_thread(self.cc.set_volume_muted, muted)

    async def play_media(
        self,
        media: PlayerMedia,
    ) -> None:
        """Handle PLAY MEDIA on given player."""
        # an app the device is taken back from can still report itself until our app runs
        self._group_stream = None
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        queuedata: dict[str, Any] = {
            "type": "LOAD",
            "media": self._create_cc_media_item(media, stream_url),
        }
        if _is_hls(stream_url):
            # a receiver starts a live HLS stream near its newest segment, or stalls in it
            # (a Chromecast Audio), unless it is told to start at its beginning, where an
            # HLS stream with a length starts anyway
            queuedata["currentTime"] = 0
        # make sure that our media controller app is launched
        await self._launch_app()
        # send queue info to the CC
        media_controller = self.cc.media_controller
        await asyncio.to_thread(media_controller.send_message, data=queuedata, inc_session_id=True)
        # the receiver cleared the lyrics of the previous media on LOAD
        self._lyrics_key = None
        self._request_cast_lyrics(media)
        # a queue that plays as one stream carries a queue item, and is no stream of a group
        if (
            media.media_type == MediaType.FLOW_STREAM
            and media.source_id
            and not media.queue_item_id
        ):
            self._group_stream = media
        if (volume_level := self._pending_volume) is not None:
            # the media is loaded but no audio is out yet, so a volume kept back while
            # idle lands before the first sample instead of after it. sent as a task, so
            # a receiver slow to acknowledge it cannot hold up the playback start
            self._pending_volume = None
            self.mass.create_task(self._send_kept_back_volume(volume_level))

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next item on the player."""
        next_item_id = None
        status = self.cc.media_controller.status
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        # lookup position of current track in cast queue
        cast_current_item_id = getattr(status, "current_item_id", 0)
        cast_queue_items = getattr(status, "items", [])
        cur_item_found = False
        for item in cast_queue_items:
            if item["itemId"] == cast_current_item_id:
                cur_item_found = True
                continue
            if not cur_item_found:
                continue
            next_item_id = item["itemId"]
            # check if the next queue item isn't already queued
            if item.get("media", {}).get("contentId") == stream_url:
                return
        queuedata = {
            "type": "QUEUE_INSERT",
            "insertBefore": next_item_id,
            "items": [
                {
                    "autoplay": True,
                    "startTime": 0,
                    "preloadTime": 0,
                    "media": self._create_cc_media_item(media, stream_url),
                }
            ],
        }
        media_controller = self.cc.media_controller
        queuedata["mediaSessionId"] = media_controller.status.media_session_id
        await asyncio.to_thread(media_controller.send_message, data=queuedata, inc_session_id=True)

    async def poll(self) -> None:
        """Poll player for state updates."""
        # only update status of media controller if media controller is active
        if not self.cc.media_controller.is_active:
            return
        try:
            now = time.time()
            if (now - self.last_poll) >= 60:
                self.last_poll = now
                await asyncio.to_thread(self.cc.media_controller.update_status)
        except ConnectionResetError as err:
            raise PlayerUnavailableError from err

    async def on_attach(self, player: Player) -> None:
        """
        Connect to the device and follow its status while the protocol is attached.

        :param player: The player the protocol is attached to.
        """
        # started without an await, so a detach never finds the client half set up
        self._start_client()
        self._unsub_queue_time = self.mass.subscribe(
            self._on_queue_time_updated, EventType.QUEUE_TIME_UPDATED
        )
        # not awaited: claiming the Sendspin client of the receiver app attaches that
        # client, which waits for this attach to finish
        provider = cast("ChromecastProvider", self.provider)
        self._bridge_task = self.mass.create_task(
            provider.bridge_manager.evaluate_bridge(self), eager_start=False
        )

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        if (bridge_task := self._bridge_task) is not None:
            self._bridge_task = None
            bridge_task.cancel()
        await super().on_detach()
        if self._unsub_queue_time is not None:
            self._unsub_queue_time()
            self._unsub_queue_time = None
        self.cancel_pending_app_quit()
        self.mass.cancel_timer(self._app_track_change_task_id)
        self._app_track_change_ends = None
        self.mz_controller = None
        self.active_cast_group = None
        if self.status_listener is not None:
            self.status_listener.invalidate()
        self.status_listener = None
        if bridge_task is not None:
            # waits for the evaluation to end without raising how it ended: a failed
            # evaluation was logged when it failed
            await asyncio.wait([bridge_task])
        if self.command_controller is None:
            # no client: on_attach did not run, or the detach ran already
            return
        self.cc.unregister_handler(self.command_controller)
        self.command_controller = None
        self.logger.debug("Disconnecting from chromecast socket %s", self.display_name)
        if self.mass.closing:
            # Non-blocking disconnect: close socket, don't wait for thread.
            # Socket threads are daemon threads and die on process exit.
            # Blocking disconnect can stall shutdown if threads are slow to exit.
            disconnect_cast(self.cc, 0)
        else:
            await asyncio.to_thread(disconnect_cast, self.cc, 10)

    async def on_power_cut(self) -> None:
        """Stop the client of the device, whose power was cut: it reads unavailable."""
        if self.player is None or self.cast_info.is_audio_group or self.status_listener is None:
            # not attached, a cast group, which is no device of its own, or no client that
            # runs: that has no listener
            return
        self._stop_client()
        # what a client reports that closed its connection itself
        self._handle_connection_status(ConnectionStatus(CONNECTION_STATUS_DISCONNECTED, None, None))

    async def on_power_restored(self) -> None:
        """Connect to the device anew, now that its power is back and it has started up."""
        if self.player is None or self.cast_info.is_audio_group or self.command_controller is None:
            # not attached, a cast group, which is no device of its own, or no client yet:
            # the attach that is still to run starts one
            return
        # from what a power cut leaves: a client that lost the device waits ever longer
        # before it tries again, and one that did not notice yet reaches nothing
        await self.on_power_cut()
        if self.player is None:
            # detached meanwhile, which stops the client itself
            return  # type: ignore[unreachable]
        self._start_client()
        listener = self.status_listener
        # until the new client reports its connection, in the time the players controller
        # gives, unless that client is stopped or replaced meanwhile
        while self.status_listener is listener and not self.available:
            await asyncio.sleep(0.1)

    def register_client_handler(self, handler: BaseController) -> None:
        """
        Register a controller on the client of the device, and on every client that replaces it.

        :param handler: The controller to register.
        """
        self._client_handlers.append(handler)
        self.cc.register_handler(handler)

    def unregister_client_handler(self, handler: BaseController) -> None:
        """
        Unregister a controller registered with register_client_handler.

        :param handler: The controller to unregister.
        """
        if handler in self._client_handlers:
            self._client_handlers.remove(handler)
        self.cc.unregister_handler(handler)

    async def on_remove(self) -> None:
        """Handle logic when the player is removed for good."""
        await cast("ChromecastProvider", self.provider).bridge_manager.remove_bridge(
            self.protocol_id, permanent=True
        )

    def update_active_cast_group(self) -> None:
        """Play from the playing cast group among the groups the speaker is a member of now."""
        self.active_cast_group = None
        if self.type != PlayerType.PLAYER:
            return
        mz_mgr = cast("ChromecastProvider", self.provider).mz_mgr
        assert mz_mgr is not None  # for type checking
        for group_uuid in mz_mgr.get_multizone_memberships(self.cast_info.uuid):
            if mz_mgr.get_multizone_mediacontroller(UUID(group_uuid)).is_active:
                self.active_cast_group = group_uuid
                return

    ### Callbacks from Chromecast Statuslistener

    def on_new_cast_status(self, status: CastStatus) -> None:
        """Handle updated CastStatus of the attached client (called on the event loop)."""
        if status is None or self.mass.closing:
            return
        self._handle_cast_status(status)

    def on_new_media_status(self, status: MediaStatus) -> None:
        """Handle updated MediaStatus of the attached client (called on the event loop)."""
        if self.mass.closing:
            return
        self._handle_media_status(status)

    def on_load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        """Handle a failed media load of the attached client (called on the event loop)."""
        if self.mass.closing:
            return
        self._handle_load_media_failed(queue_item_id, error_code)

    def on_new_connection_status(self, status: ConnectionStatus) -> None:
        """Handle updated ConnectionStatus of the attached client (called on the event loop)."""
        if self.mass.closing:
            return
        self._handle_connection_status(status)

    def on_player_media_updated(self) -> None:
        """Handle callback when the current media of the player is updated."""
        if self.powered is False:
            return
        if not self.cc.media_controller.status.player_is_playing:
            return
        if self.active_cast_group:
            return
        if self._attr_playback_state != PlaybackState.PLAYING:
            return
        if (player := self.player) is None or not (current_media := player.current_media):
            return
        if (
            not self._attr_current_media
            # another server may be casting to this device
            or not self._attr_current_media.uri.startswith(self.mass.streams.base_url)
        ):
            return
        if not (
            "/flow/" in self._attr_current_media.uri
            or current_media.media_type
            in (
                MediaType.RADIO,
                MediaType.AUDIO_SOURCE,
            )
        ):
            # only update metadata for streams without known duration
            return
        section: dict[str, float] = {}
        queue = self.mass.players.get_active_queue(player)
        if queue and "/flow/" in self._attr_current_media.uri:
            queue_data = self.mass.player_queues.queue_data_or_none(queue.queue_id)
            if (
                queue_data is None
                or f"/flow/{queue_data.session_id}/" not in self._attr_current_media.uri
                or queue.current_item is None
                or queue.current_item.queue_item_id != current_media.queue_item_id
            ):
                # the receiver or the player is about to follow the queue to another position
                return
            section = self._flow_track_section(current_media, queue)

        async def update_flow_metadata() -> None:
            """Update the metadata of a cast player running the flow (or radio) stream."""
            media_controller = self.cc.media_controller
            # update metadata of current item chromecast
            title = current_media.title or "Music Assistant"
            artist = current_media.artist or ""
            album = current_media.album or ""
            image_url = current_media.image_url or MASS_LOGO_ONLINE
            flow_meta_checksum = (
                f"{current_media.uri}-{album}-{artist}-{title}-{image_url}-{section}"
            )
            if self.flow_meta_checksum != flow_meta_checksum:
                # only update if something changed
                self.flow_meta_checksum = flow_meta_checksum
                queuedata = {
                    "type": "PLAY",
                    "mediaSessionId": media_controller.status.media_session_id,
                    "customData": {
                        "metadata": {
                            "metadataType": 3,
                            "albumName": album,
                            "songName": title,
                            "artist": artist,
                            "title": title,
                            "images": [{"url": image_url}],
                            **section,
                        }
                    },
                }
                await asyncio.to_thread(
                    media_controller.send_message, data=queuedata, inc_session_id=True
                )
            self._request_cast_lyrics(current_media)

        self.mass.create_task(
            update_flow_metadata(), task_name=f"cast_flow_metadata_{self.protocol_id}"
        )

    def _on_queue_time_updated(self, event: MassEvent) -> None:
        """Follow a track that starts over within the flow stream, which is no new media."""
        queue = self.mass.players.get_active_queue(self.player) if self.player else None
        if queue and queue.queue_id == event.object_id and queue.flow_mode:
            self.on_player_media_updated()

    async def _launch_app(self) -> None:
        """Launch the configured Media Receiver App on a Chromecast."""
        self.cancel_pending_app_quit()
        if self.config.get_value(CONF_USE_MASS_APP, True):
            app_id = MASS_APP_ID
        else:
            app_id = APP_MEDIA_RECEIVER

        # compare against the configured app, not any compatible one: otherwise the
        # use_mass_app setting is ignored for as long as the other app is running.
        # a sent quit clears the reported app id only once the receiver answers, so
        # skipping the launch then would load into a session that is being torn down
        if self.cc.app_id == app_id and not self.app_quit_sent:
            return  # the configured receiver app is already active

        event = asyncio.Event()
        launched = False

        def launched_callback(success: bool, response: dict[str, Any] | None) -> None:  # noqa: ARG001
            nonlocal launched
            launched = success
            self.mass.loop.call_soon_threadsafe(event.set)

        def launch() -> None:
            self.logger.debug("Launching App %s.", app_id)
            self.cc.socket_client.receiver_controller.launch_app(
                app_id,
                force_launch=True,
                callback_function=launched_callback,
            )

        await self.mass.loop.run_in_executor(None, launch)
        try:
            await asyncio.wait_for(event.wait(), timeout=APP_LAUNCH_TIMEOUT)
        except TimeoutError:
            # pychromecast resolves the launch callback only on a reply with a matching
            # request id, so an ignored LAUNCH never completes on its own.
            self._log_launch_failure(app_id, "the receiver did not respond")
            raise PlayerUnavailableError(
                f"Timed out launching app on {self.display_name}",
                translation_key="app_launch_timeout",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            ) from None

        if not launched:
            # not via register_launch_error_listener: a registered listener makes
            # pychromecast skip its retry of a CANCELLED launch
            failure = self.cc.socket_client.receiver_controller.launch_failure
            reason = getattr(failure, "reason", None) or "no reason given"
            self._log_launch_failure(app_id, reason)
            raise PlayerUnavailableError(
                f"Launching app on {self.display_name} was refused: {reason}",
                translation_key="app_launch_refused",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )

        if self.cc.app_id != app_id:
            # a receiver can acknowledge the launch without starting the app;
            # pychromecast applies the status before the callback, so app_id is current
            self._log_launch_failure(app_id, "the receiver did not start the app")
            raise PlayerUnavailableError(
                f"App did not start on {self.display_name}",
                translation_key="app_launch_refused",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )

        self.app_quit_sent = False

    def _log_launch_failure(self, app_id: str, reason: str) -> None:
        """
        Log a failed receiver app launch and which config option to try instead.

        :param app_id: Cast application id that failed to launch.
        :param reason: Why the launch failed, as reported by the receiver.
        """
        # Cast emulators in TV boxes and phone apps often implement only one of the two
        # receiver apps, so the opposite setting is the first thing to try.
        suggestion = "disabling" if app_id == MASS_APP_ID else "enabling"
        self.logger.warning(
            "%s did not launch app %s: %s. If this player keeps failing to start "
            "playback, try %s the 'Use Music Assistant Cast App' option in its settings.",
            self.display_name,
            app_id,
            reason,
            suggestion,
        )

    def _schedule_app_release(self) -> None:
        """
        Arm the delayed release of the Cast device.

        The device is released a bit later so a follow-up command (such as an
        announcement, which stops playback first) can reuse the Cast session.
        Starting a new session makes the device play its 'cast connected' chime.
        """
        self.mass.call_later(
            APP_QUIT_DELAY, self._quit_app_when_unused, task_id=self._app_quit_task_id
        )

    async def _quit_app_when_unused(self) -> None:
        """Release the Cast device, unless the receiver app got used again."""
        if not self.available:
            return  # the device dropped off in the meantime
        if self.cc.app_id not in (MASS_APP_ID, APP_MEDIA_RECEIVER):
            return  # another app took over the device
        status = self.cc.media_controller.status
        if status.player_is_playing or status.player_is_paused:
            # something is loaded again, e.g. the keepalive media of a dashboard
            return
        await self._quit_app()

    async def _quit_app(self) -> None:
        """Release the Cast device, so a follow-up launch is not skipped as unnecessary."""
        # a receiver reports our app as running until it answers the quit, and an
        # unanswered one leaves it reported for the full request timeout
        self.app_quit_sent = True
        await asyncio.to_thread(self.cc.quit_app)

    async def _send_kept_back_volume(self, volume_level: int) -> None:
        """
        Send a volume that was kept back while idle, now that playback has started.

        :param volume_level: The volume level (0..100) to send.
        """
        try:
            await asyncio.to_thread(self.cc.set_volume, round(volume_level / 100, 2))
        except PyChromecastError as err:
            self.logger.warning("Could not apply the volume on %s: %s", self.display_name, err)

    def _request_cast_lyrics(self, media: PlayerMedia) -> None:
        """
        Send the lyrics of the media to the MA Cast receiver app, if it may show them.

        The lookup runs in the background, as lyrics come from metadata providers.

        :param media: The media currently playing.
        """
        if self.cc.app_id != MASS_APP_ID:
            return
        if media.media_type == MediaType.FLOW_STREAM or not media.uri:
            return
        key = (
            f"{media.source_id}:{media.queue_item_id}"
            if media.source_id and media.queue_item_id
            else media.uri
        )
        if key == self._lyrics_key:
            return
        self._lyrics_key = key
        self.mass.create_task(
            self._send_cast_lyrics(media, key),
            task_id=self._lyrics_task_id or f"cast_lyrics_{self.protocol_id}",
            abort_existing=True,
            task_name=f"cast_lyrics_{self.protocol_id}",
        )

    async def _send_cast_lyrics(self, media: PlayerMedia, key: str) -> None:
        """
        Fetch the lyrics of the media and send them to the MA Cast receiver app.

        :param media: The media currently playing.
        :param key: Identity of the track the lyrics belong to.
        """
        deadline = time.monotonic() + CAST_LYRICS_NAMESPACE_TIMEOUT
        while DASHBOARD_NAMESPACE not in self.cc.socket_client.app_namespaces:
            if self.cc.app_id != MASS_APP_ID or time.monotonic() >= deadline:
                return
            await asyncio.sleep(CAST_LYRICS_NAMESPACE_POLL_INTERVAL)

        lrc_lyrics: str | None = None
        plain_lyrics: str | None = None
        track = await self._get_track_for_media(media)
        if track is not None:
            try:
                async with asyncio.timeout(CAST_LYRICS_FETCH_TIMEOUT):
                    plain_lyrics, lrc_lyrics = await self.mass.metadata.get_track_lyrics(track)
            except Exception as err:  # noqa: BLE001 - lyrics are optional
                self.logger.debug("Unable to fetch lyrics for %s: %s", media.uri, err)

        payload = _cast_lyrics_payload(media, key, lrc_lyrics, plain_lyrics)
        if self.cc.app_id != MASS_APP_ID:
            return
        if DASHBOARD_NAMESPACE not in self.cc.socket_client.app_namespaces:
            return
        try:
            await asyncio.to_thread(
                self.cc.socket_client.send_app_message, DASHBOARD_NAMESPACE, payload
            )
        except Exception as err:  # noqa: BLE001 - a lost connection is reported elsewhere
            self.logger.debug("Unable to send lyrics to %s: %s", self.display_name, err)

    async def _get_track_for_media(self, media: PlayerMedia) -> Track | None:
        """
        Return the track the media plays, when it is one known to Music Assistant.

        :param media: The media currently playing.
        """
        if media.source_id and media.queue_item_id:
            queue_item = self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
            if queue_item is not None and isinstance(queue_item.media_item, Track):
                return queue_item.media_item
        if "://" not in media.uri:
            return None
        try:
            item = await self.mass.music.get_item_by_uri(media.uri)
        except Exception as err:  # noqa: BLE001 - lyrics are optional
            self.logger.debug("Unable to resolve %s for lyrics: %s", media.uri, err)
            return None
        return item if isinstance(item, Track) else None

    def _handle_cast_status(self, status: CastStatus) -> None:
        """Process CastStatus on the event loop thread."""
        if self.mass.closing:
            return
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Received cast status for %s - app_id: %s - volume: %s",
            self.display_name,
            status.app_id,
            status.volume_level,
        )
        # handle stereo pairs
        if self.cast_info.is_multichannel_group:
            self._attr_type = PlayerType.MULTI_CHANNEL
            self._attr_channel_layout = ChannelLayout.STEREO
            self._attr_group_members.clear()
        # handle cast groups
        if self.cast_info.is_audio_group and not self.cast_info.is_multichannel_group:
            assert self.mz_controller is not None  # for type checking
            self._attr_type = PlayerType.GROUP
            self._attr_group_members = [str(UUID(x)) for x in self.mz_controller.members]
            self._attr_static_group_members = self._attr_group_members.copy()
            self._attr_supported_features = {
                PlayerFeature.PLAY_MEDIA,
                # only cast groups can be powered on/off as a group,
                # so only add the POWER feature for groups
                PlayerFeature.POWER,
                PlayerFeature.VOLUME_SET,
                PlayerFeature.VOLUME_MUTE,
                PlayerFeature.PAUSE,
                PlayerFeature.ENQUEUE,
            }
            self._attr_powered = self.cc.app_id is not None and self.cc.app_id != IDLE_APP_ID

        # update player status
        self._attr_name = self.cast_info.friendly_name
        # A combo device exposes this cast endpoint next to its own protocol and can
        # report volume 0 over it while its real volume is set through that other
        # interface, so keep that unknown instead of reporting a hard mute. A cast
        # device that is a player in its own right always reports its own volume.
        volume_level = round(status.volume_level * 100)
        cast_idle = self.cc.app_id in (None, IDLE_APP_ID)
        if cast_idle and self._pending_volume is not None:
            # the device keeps reporting its old level while a volume set is kept back
            self._attr_volume_level = self._pending_volume
        elif cast_idle and volume_level == 0 and self.role == ProtocolRole.AUDIO:
            self._attr_volume_level = None
        else:
            self._attr_volume_level = volume_level
        self._attr_volume_muted = status.volume_muted
        if (
            self.type == PlayerType.PLAYER
            and self.active_cast_group is None
            and self._attr_active_source is not None
            and cast_idle
        ):
            # After reconnect the receiver may report that its external app is gone
            # without a final media status. A group member follows the group's app.
            self._reset_to_idle()
        else:
            self.update_state()
        if self.on_app_status_changed is not None:
            try:
                self.on_app_status_changed(status.app_id)
            except Exception:
                self.logger.exception("Error in app status callback for %s", self.display_name)

    def _handle_media_status(self, status: MediaStatus) -> None:
        """Process MediaStatus on the event loop thread."""
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Received media status for %s update: %s",
            self.display_name,
            status.player_state,
        )
        # handle player playing from a group
        group_player: ChromecastPlayer | None = None
        if self.active_cast_group is not None:
            player_obj = self.provider.get_protocol(self.active_cast_group)
            if not isinstance(player_obj, ChromecastPlayer):
                return
            group_player = player_obj
            status = group_player.cc.media_controller.status

        # never surface the receiver's dashboard keepalive as actual playback
        if status.content_id and status.content_id.endswith(DASHBOARD_KEEPALIVE_SUFFIXES):
            self._reset_to_idle()
            return

        self._report_media_error(status, group_player)
        if group_player is None:
            self._restart_lost_stream(status)

        if group_player is None and self._in_app_track_change(status):
            return

        self._update_playback_state(status, status.player_is_playing)
        self._update_elapsed_time(status, status.player_is_playing)
        self._update_active_source(status, group_player)
        self._update_current_media(status, status.player_is_idle)
        self._update_multichannel_group_members()
        self.update_state()

    def _in_app_track_change(self, status: MediaStatus) -> bool:
        """
        Return whether a status only shows another party's app moving to another track.

        :param status: Media status as reported by the receiver.
        """
        if (
            status.player_is_playing
            or status.player_is_paused
            or status.idle_reason == "ERROR"
            # a stop that quit the app is no track change
            or self.app_quit_sent
            or self._attr_playback_state == PlaybackState.IDLE
            # an app that just took over from Music Assistant's own playback has no track
            or self._attr_active_source is None
            or self.cc.app_id in (None, IDLE_APP_ID, SENDSPIN_CAST_APP_ID)
            or self._is_own_session(status)
        ):
            self._app_track_change_ends = None
            self.mass.cancel_timer(self._app_track_change_task_id)
            return False
        now = time.time()
        if self._app_track_change_ends is None:
            self._app_track_change_ends = now + APP_TRACK_CHANGE_TIME
            self.mass.call_later(
                APP_TRACK_CHANGE_TIME,
                self._end_app_track_change,
                task_id=self._app_track_change_task_id,
            )
        return now < self._app_track_change_ends

    def _end_app_track_change(self) -> None:
        """Apply what the receiver reports once an app did not get to its next track."""
        self._app_track_change_ends = 0.0
        self._handle_media_status(self.cc.media_controller.status)

    def _reset_to_idle(self) -> None:
        """Drop all playback state and publish the player as idle."""
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_current_media = None
        self._attr_active_source = None
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    def _report_media_error(
        self, status: MediaStatus, group_player: ChromecastPlayer | None
    ) -> None:
        """
        Log a media error reported by the receiver, at most once per incident.

        Such an error (e.g. after a failed LOAD) otherwise only shows as a silent
        return to idle. Any other status ends the incident, so a later error is
        reported again.

        :param status: Media status as reported by the receiver.
        :param group_player: Cast group player whose status is being followed, if any.
        """
        if not (status.player_is_idle and status.idle_reason == "ERROR"):
            self._media_error_reported = False
            return
        # a group forwards its status to every member, so only the group
        # player itself reports the error
        if group_player is not None:
            return
        if self._media_error_reported:
            return
        self._media_error_reported = True
        self.logger.warning(
            "%s reported a media playback error for %s",
            self.display_name,
            status.content_id or "the loaded media",
        )

    def _restart_lost_stream(self, status: MediaStatus) -> None:
        """
        Have the queue restart a stream the receiver gave up on while it played it.

        :param status: Media status as reported by the receiver.
        """
        if (
            status.player_is_idle
            and status.idle_reason == "ERROR"
            and self._attr_playback_state == PlaybackState.PLAYING
            and status.content_id
        ):
            # nothing is queued on the receiver after a flow stream, so it stays idle otherwise
            self.mass.streams.restart_lost_stream(status.content_id)

    def _update_playback_state(self, status: MediaStatus, is_playing: bool) -> None:
        """
        Apply the reported playback state, releasing the device once playback ended.

        :param status: Media status as reported by the receiver.
        :param is_playing: Whether the receiver is really playing audio.
        """
        prev_state = self._attr_playback_state
        if is_playing or status.player_is_paused:
            self._playing_own_session = self._is_own_session(status)
        if is_playing:
            self._attr_playback_state = PlaybackState.PLAYING
            self.set_current_media(uri=status.content_id or "", clear_all=True)
        elif status.player_is_paused:
            self._attr_playback_state = PlaybackState.PAUSED
            # dropped so the metadata update below builds a fresh PlayerMedia instead of
            # merging the new track into the previous one, which only truthy fields replace
            self._attr_current_media = None
        else:
            self._attr_playback_state = PlaybackState.IDLE
            self._attr_current_media = None
            if (
                prev_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                and self.type != PlayerType.GROUP
                and self.active_cast_group is None
                and self._playing_own_session
            ):
                # Playback that ends on its own never gets a stop command (the queue ran
                # out, or an announcement finished), so without this the device would stay
                # claimed forever. A cast group is left alone: quitting its app is what its
                # power control does, and a group member follows the group's session.
                # Playback another party cast through the Default Media Receiver is left
                # to the receiver's own idle timeout: quitting it ends that party's session,
                # and its next cast then has to start a new one, with the connect chime.
                self._schedule_app_release()

    def _update_elapsed_time(self, status: MediaStatus, is_playing: bool) -> None:
        """
        Apply the playback position reported by the receiver.

        :param status: Media status as reported by the receiver.
        :param is_playing: Whether the receiver is really playing audio.
        """
        self._attr_elapsed_time_last_updated = time.time()
        self._attr_elapsed_time = (
            status.adjusted_current_time if is_playing else status.current_time
        )

    def _update_active_source(
        self, status: MediaStatus, group_player: ChromecastPlayer | None
    ) -> None:
        """
        Apply the active source, exposing a foreign Cast app as a selectable source.

        :param status: Media status as reported by the receiver.
        :param group_player: Cast group player whose status is being followed, if any.
        """
        if group_player:
            # the queue of the group is the queue of its player
            self._attr_active_source = group_player.active_source or (
                self.mass.player_queues.queue_id_for(group_player.player.player_id)
                if group_player.player is not None
                else group_player.protocol_id
            )
        elif self.cc.app_id == SENDSPIN_CAST_APP_ID or self._is_own_session(status):
            self._attr_active_source = None
        elif self.cc.app_id in (None, IDLE_APP_ID):
            # a released device sits on its backdrop with no app running, which is
            # not something the user can select as a source
            self._attr_active_source = None
        else:
            app_name = self.cc.app_display_name or "Unknown App"
            app_id = app_name.lower().replace(" ", "_")
            self._attr_active_source = app_id
            # apps name themselves in their own spelling ("TIDAL")
            known_app = app_name.lower() in (
                "spotify",
                "qobuz",
                "youtube music",
                "deezer",
                "tidal",
            )
            # any other app announces the commands it takes in its media status,
            # which only means something once it has loaded media
            reports_commands = status.media_session_id is not None
            source = PlayerSource(
                id=app_id,
                name=app_name,
                passive=True,
                can_play_pause=known_app or (reports_commands and bool(status.supports_pause)),
                can_seek=known_app or (reports_commands and bool(status.supports_seek)),
                can_next_previous=known_app
                or (
                    reports_commands
                    and bool(status.supports_queue_next)
                    and bool(status.supports_queue_prev)
                ),
            )
            current = next((s for s in self._attr_source_list if s.id == app_id), None)
            if current is None:
                self._attr_source_list.append(source)
            elif reports_commands and current != source:
                self._attr_source_list[self._attr_source_list.index(current)] = source
            self._leave_group_stream()

    def _leave_group_stream(self) -> None:
        """Let the universal group whose stream the device was handed last play on without it."""
        if (media := self._group_stream) is None:
            return
        self._group_stream = None
        group_protocol = self._universal_group_protocol(media)
        if group_protocol is None or not group_protocol.plays_shared_stream(media):
            return
        # the device plays what took it over, so nothing is sent to it
        self.logger.info(
            "Another app took over %s, leaving the stream of its group", self.display_name
        )
        group_protocol.leave_shared_stream(media)

    def _update_current_media(self, status: MediaStatus, is_idle: bool) -> None:
        """
        Apply the media metadata reported by the receiver.

        :param status: Media status as reported by the receiver.
        :param is_idle: Whether the receiver has nothing playing.
        """
        if status.content_id and not is_idle:
            self.set_current_media(
                uri=status.content_id,
                title=status.title,
                artist=status.artist,
                album=status.album_name,
                image_url=status.images[0].url if status.images else None,
                duration=int(status.duration) if status.duration is not None else None,
                media_type=MediaType.TRACK,
            )
        else:
            self._attr_current_media = None

    def _update_multichannel_group_members(self) -> None:
        """
        Mirror this group's playback state onto its multichannel members.

        A stereo pair within a cast group receives no updates from the group itself,
        so its state has to be pushed out manually.
        """
        if self.type != PlayerType.GROUP or not self.powered:
            return
        for child_id in self.group_members:
            if child := self.provider.get_protocol(child_id):
                assert isinstance(child, ChromecastPlayer)  # for type checking
                if not child.cast_info.is_multichannel_group:
                    continue
                child._attr_playback_state = self._attr_playback_state
                child._attr_current_media = self._attr_current_media
                child._attr_elapsed_time = self._attr_elapsed_time
                child._attr_elapsed_time_last_updated = self._attr_elapsed_time_last_updated
                child._attr_active_source = self.active_source
                child.update_state()

    def _handle_load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        """Process a failed media load on the event loop thread."""
        self._media_error_reported = True
        self.logger.warning(
            "%s failed to load media (queue item %s): error %s (%s)",
            self.display_name,
            queue_item_id,
            error_code,
            MEDIA_PLAYER_ERROR_CODES.get(error_code, "unknown code"),
        )

    def _handle_connection_status(self, status: ConnectionStatus) -> None:
        """Process ConnectionStatus on the event loop thread."""
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Received connection status update for %s - status: %s",
            self.display_name,
            status.status,
        )

        if status.status == CONNECTION_STATUS_DISCONNECTED:
            self._attr_available = False
            self.update_state()
            if self.on_app_status_changed is not None:
                try:
                    self.on_app_status_changed(None)
                except Exception:
                    self.logger.exception("Error in app status callback for %s", self.display_name)
            return

        new_available = status.status == CONNECTION_STATUS_CONNECTED
        if new_available != self.available:
            self.logger.debug(
                "[%s] Cast device availability changed: %s",
                self.cast_info.friendly_name,
                status.status,
            )
            self._attr_available = new_available
            self._attr_device_info.model = self.cast_info.model_name
            self._attr_device_info.manufacturer = self.cast_info.manufacturer or ""
            # Groups share a member device's IP/MAC, skip to avoid false protocol matches
            if not self.cast_info.is_audio_group:
                self._attr_device_info.add_identifier(
                    IdentifierType.IP_ADDRESS, self.cast_info.host
                )
                if is_valid_mac_address(self.cast_info.mac_address):
                    self._attr_device_info.add_identifier(
                        IdentifierType.MAC_ADDRESS, self.cast_info.mac_address
                    )
            self._attr_device_info.add_identifier(IdentifierType.UUID, str(self.cast_info.uuid))
            self._attr_device_info.add_identifier(
                IdentifierType.CAST_UUID, str(self.cast_info.uuid)
            )
            self.update_state()

            if new_available:
                # Poll current group status
                self.update_active_cast_group()

    def _start_client(self) -> None:
        """Create and start the client of the device, and follow its status."""
        provider = cast("ChromecastProvider", self.provider)
        assert provider.mz_mgr is not None  # for type checking
        self.cc = pychromecast.get_chromecast_from_cast_info(
            self.cast_info.to_cast_info(), self.mass.discovery.aiozc.zeroconf
        )
        self.status_listener = CastStatusListener(self, provider.mz_mgr)
        # the groups it is a member of may have changed while it was detached
        self.update_active_cast_group()
        if self.type == PlayerType.GROUP:
            self.mz_controller = MultizoneController(self.cast_info.uuid)
            self.cc.register_handler(self.mz_controller)
        self.command_controller = MassCastCommandController(self._handle_receiver_command)
        self.cc.register_handler(self.command_controller)
        for handler in self._client_handlers:
            self.cc.register_handler(handler)
        self.cc.start()

    def _stop_client(self) -> None:
        """Stop the client of the device without waiting for it, and follow it no longer."""
        if self.status_listener is not None:
            self.status_listener.invalidate()
        self.status_listener = None
        # off the client before it stops, which would tear its controllers down
        for handler in (self.mz_controller, self.command_controller, *self._client_handlers):
            if handler is not None:
                self.cc.unregister_handler(handler)
        # its worker logs the end of a connect that was stopped as an error
        self.cc.socket_client.logger.logger = _STOPPED_CLIENT_LOGGER
        disconnect_cast(self.cc, 0)

    def _flow_track_section(self, media: PlayerMedia, queue: PlayerQueue) -> dict[str, float]:
        """
        Return the metadata that places the current track within the playing flow stream.

        Empty when the track has no progress to show.

        :param media: The media of the track.
        :param queue: The queue that plays the track.
        """
        if (
            not media.duration
            or media.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
            or not self.config.get_value(CONF_USE_MASS_APP, True)
            or not self._plays_at_normal_speed(media)
        ):
            return {}
        status = self.cc.media_controller.status
        start = (status.adjusted_current_time or 0) - queue.corrected_elapsed_time
        shown = status.media_metadata or {}
        shown_start = shown.get("sectionStartTimeInMedia")
        if (
            shown_start is not None
            and shown.get("sectionDuration") == media.duration
            and abs(shown_start - start) < SECTION_START_TOLERANCE
        ):
            # both clocks are estimates, so a small difference is no new position
            start = shown_start
        return _track_section(start, media.duration)

    def _plays_at_normal_speed(self, media: PlayerMedia) -> bool:
        """Return whether the position in the stream of the media runs along with its own."""
        if media.source_id is None:
            return True
        item = self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
        return item is None or float(item.extra_attributes.get("playback_speed") or 1.0) == 1.0

    def _create_cc_media_item(self, media: PlayerMedia, stream_url: str) -> dict[str, Any]:
        """Create CC media item from MA PlayerMedia."""
        is_flow = "/flow/" in stream_url
        # a flow stream carries on into the next track, so it has no length of its own
        duration = None if is_flow else served_duration(media, stream_url)
        # receivers show a "LIVE" label for a live stream, which only fits media without an end
        has_end = is_flow or (
            duration is not None
            and media.media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
        )
        metadata = {
            "metadataType": 3,
            "albumName": media.album or "",
            "songName": media.title or "",
            "artist": media.artist or "",
            "title": media.title or "",
            "images": [{"url": media.image_url}] if media.image_url else None,
        }
        # a section lets a receiver show the time in the track when the stream starts partway
        # into it (after a seek or a resume) or carries on past it (flow); only the Music
        # Assistant app follows the tracks of a flow stream, and only it was seen showing one
        if (
            media.duration
            and self.config.get_value(CONF_USE_MASS_APP, True)
            and self._plays_at_normal_speed(media)
        ):
            skipped = media.duration - (media.stream_duration or media.duration)
            if is_flow or skipped > 0:
                metadata |= _track_section(-skipped, media.duration)
        if _is_hls(stream_url):
            # the segments of an HLS stream hold FLAC in fragmented MP4
            content_format = {
                "contentType": "application/vnd.apple.mpegurl",
                "hlsSegmentFormat": "fmp4",
            }
        else:
            file_ext = stream_url.split("?", maxsplit=1)[0].rsplit(".", maxsplit=1)[-1].lower()
            content_format = {"contentType": f"audio/{file_ext}"}
        return {
            "contentId": stream_url,
            "customData": {
                "uri": media.uri,
                "queue_item_id": media.queue_item_id or stream_url,
            },
            **content_format,
            "streamType": STREAM_TYPE_BUFFERED if has_end else STREAM_TYPE_LIVE,
            "metadata": metadata,
            "duration": duration,
        }

    def _handle_receiver_command(self, command: str) -> None:
        """
        Handle a playback command forwarded by the Cast receiver app.

        Called from the pychromecast socket thread.

        :param command: Either "next" or "previous".
        """
        if self.mass.closing:
            return
        queue_command = (
            self.mass.player_queues.next if command == "next" else self.mass.player_queues.previous
        )

        def dispatch() -> None:
            if self.mass.closing:
                return
            # A stopped queue still reports active=True, so also reject IDLE or a
            # press on a dashboard-only session would start playback.
            queue = self.mass.players.get_active_queue(self.player) if self.player else None
            if queue is None or not queue.active or queue.state == PlaybackState.IDLE:
                self.logger.debug(
                    "Ignoring %s command: no playing queue for %s", command, self.display_name
                )
                return
            self.mass.create_task(queue_command(queue.queue_id))

        self.mass.loop.call_soon_threadsafe(dispatch)

    def _is_own_session(self, status: MediaStatus) -> bool:
        """Return whether the running receiver app plays a Music Assistant session."""
        if self.cc.app_id == MASS_APP_ID:
            return True
        if self.cc.app_id != APP_MEDIA_RECEIVER:
            return False
        # other apps cast through the Default Media Receiver too, so only our own stream
        # (or nothing loaded yet, right after we launched it) makes the session ours
        return not status.content_id or status.content_id.startswith(self.mass.streams.base_url)


def _cast_lyrics_payload(
    media: PlayerMedia,
    key: str,
    lrc_lyrics: str | None,
    plain_lyrics: str | None,
) -> dict[str, Any]:
    """
    Return the lyrics message for the MA Cast receiver app.

    Synchronized lyrics are preferred; plain lyrics are only sent when there are no
    synchronized ones. The text is capped to fit a single Cast custom message.

    :param media: The media currently playing.
    :param key: Identity of the track the lyrics belong to.
    :param lrc_lyrics: Normalized LRC lyrics, if any.
    :param plain_lyrics: Unsynced lyrics, if any.
    """
    lrc = (lrc_lyrics or "").strip()
    if lrc:
        lrc = _truncate_utf8(lrc, MAX_CAST_LYRICS_BYTES)
        plain = ""
    else:
        plain = _truncate_utf8((plain_lyrics or "").strip(), MAX_CAST_LYRICS_BYTES)
    return {"type": "lyrics", "key": key, "uri": media.uri, "lrc": lrc, "plain": plain}


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to at most max_bytes when UTF-8 encoded, without breaking a character."""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def _is_hls(stream_url: str) -> bool:
    """Return whether a stream url is the playlist of an HLS stream."""
    return stream_url.split("?", maxsplit=1)[0].endswith(".m3u8")


def _track_section(start: float, duration: float) -> dict[str, float]:
    """
    Return the Cast metadata a receiver draws the progress of one track from.

    :param start: Where the track starts in the stream (in seconds), negative when the stream
        starts partway into the track.
    :param duration: The length of the track in seconds.
    """
    return {"sectionStartTimeInMedia": round(start, 2), "sectionDuration": duration}
