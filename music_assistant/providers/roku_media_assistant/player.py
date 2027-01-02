"""Media Assistant Player implementation."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode, urlparse

from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature

from music_assistant.constants import PlaybackQuality
from music_assistant.helpers.player import served_duration
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlayerProtocol

from .constants import CONF_ROKU_APP_ID

if TYPE_CHECKING:
    from rokuecp import Device, Roku

    from .provider import MediaAssistantprovider


def parse_app_ids(value: object) -> list[str]:
    """Return the app IDs of a comma-separated roku_app_id setting, in order."""
    if isinstance(value, int) and not isinstance(value, bool):
        # a number set through the API, which a string entry keeps as is
        value = str(value)
    if not isinstance(value, str):
        return []
    return [app_id.strip() for app_id in value.split(",") if app_id.strip()]


class MediaAssistantPlayer(PlayerProtocol):
    """MediaAssistantPlayer in Music Assistant."""

    def __init__(
        self,
        provider: MediaAssistantprovider,
        protocol_id: str,
        roku_name: str,
        roku: Roku,
        queued: PlayerMedia | None = None,
    ) -> None:
        """Initialize the Player."""
        super().__init__(provider, protocol_id)
        # init some static variables
        self.roku = roku
        self.queued = queued
        self._attr_name = roku_name
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.POWER,  # if the player can be turned on/off
            PlayerFeature.PAUSE,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.ENQUEUE,
        }
        self._attr_volume_muted = False
        self._attr_volume_level = 100
        self.lock = asyncio.Lock()  # Held when connecting or disconnecting the device
        self._position_last_moved: float | None = None  # end-of-stream detector
        self._stream_end_logged = False

    async def setup(self) -> None:
        """Set up player in MA."""
        self._attr_available = False
        self._attr_powered = False
        await self.mass.players.register(self)

    @property
    def needs_poll(self) -> bool:
        """Return if the player needs to be polled for state updates."""
        return True

    @property
    def poll_interval(self) -> int:
        """Return the interval in seconds to poll the player for state updates."""
        return 5 if self.powered else 30

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return lossless compressed (FLAC), as not every Roku plays WAV."""
        return PlaybackQuality.LOSSLESS_COMPRESSED

    @property
    def app_ids(self) -> list[str]:
        """Return the IDs of the Roku apps to play in, in order of preference."""
        return parse_app_ids(self.provider.config.get_value(CONF_ROKU_APP_ID))

    async def power(self, powered: bool) -> None:
        """Handle POWER command on the player."""
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received POWER command on player %s", self.display_name)

        app_running = False
        try:
            device_info = await self.roku.update()
            app_running = self._app_in_front(device_info)
        except Exception:  # noqa: BLE001 - device call, any failure is only logged
            self.logger.error("Failed to get app state on: %s", self.name)

        try:
            # There's no real way to "Power" on the app since device wake up / app start
            # is handled by The roku once it receives the Play Media request
            if not powered:
                if app_running:
                    await self.roku.remote("home")
                    await self.roku.remote("power")
        except Exception:  # noqa: BLE001 - device call, any failure is only logged
            self.logger.error("Failed to change Power state on: %s", self.name)

        # update the player state in the player manager
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME MUTE command on the player."""
        await self.roku.remote("volume_mute")

        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info(
            "Received VOLUME_MUTE command on player %s with muted %s", self.display_name, muted
        )
        self._attr_volume_muted = muted
        self.update_state()

    async def play(self) -> None:
        """Play command."""
        await self.roku.remote("play")

        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received PLAY command on player %s", self.display_name)
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def stop(self) -> None:
        """Stop command."""
        try:
            device_info = await self.roku.update()

            app_running = self._app_in_front(device_info)

            if app_running:
                # The closet thing the app has to playback stop,
                # is sending a empty media object.
                # I hope to implement a better solution into the app.
                await self.roku_input(
                    {
                        "u": " ",
                        "t": "a",
                        "songName": "Music Assistant",
                        "artistName": "Waiting for Playback...",
                    },
                )

            logger = self.provider.logger.getChild(self.protocol_id)
            logger.info("Received STOP command on player %s", self.display_name)
            self._attr_playback_state = PlaybackState.IDLE
            self._attr_current_media = None
            # the stop above is itself a new (blank) deeplink, which also
            # clears the app's queued slot - mirror it here.
            self.queued = None
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
            self.update_state()
        except Exception:  # noqa: BLE001 - a failed command is only logged
            self.logger.error("Failed to send stop signal to: %s", self.name)

    async def pause(self) -> None:
        """Pause command."""
        await self.roku.remote("play")

        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received PAUSE command on player %s", self.display_name)
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media command."""
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        try:
            device_info = await self.roku.update()

            # under the screensaver the app is launched again instead
            app_running = self._app_in_front(device_info, screensaver_counts=False)

            f_media = {
                "u": stream_url,
                "t": "a",
                "albumName": media.album or "",
                "songName": media.title,
                "artistName": (
                    "Music Assistant Radio"
                    if media.media_type == MediaType.RADIO
                    else media.artist
                    if media.artist is not None
                    else ("Flow Mode" if self.flow_mode else "Music Assistant")
                ),
                "albumArt": ("" if self.flow_mode else media.image_url or ""),
                "songFormat": _stream_format(stream_url),
                "duration": served_duration(media, stream_url) or "",
                "isLive": (
                    "true"
                    if media.media_type == MediaType.RADIO
                    or media.duration is None
                    or self.flow_mode
                    else ""
                ),
            }

            if app_running:
                await self.roku_input(f_media)
            else:
                if not self.app_ids:
                    self.logger.error("No Roku app ID is configured for %s", self.name)
                    return
                app_id = await self._app_to_launch()
                if app_id is None:
                    # A Roku answers /launch of an app it doesn't have with a 404
                    # and does nothing, so say which apps it lacks instead.
                    self.logger.error(
                        "None of the Roku apps %s is installed on %s",
                        ", ".join(self.app_ids),
                        self.name,
                    )
                    return
                await self.roku.launch(app_id, f_media)

            logger = self.provider.logger.getChild(self.protocol_id)
            logger.info(
                "Received PLAY_MEDIA command on player %s with uri %s", self.display_name, media.uri
            )
            self._attr_powered = True
            self._attr_current_media = media
            # the app drops its queued slot on every new play
            # (mediaplayer.brs handleDeepLink: m.queuedDeeplink = Invalid), so drop ours
            # too, and restart the elapsed-time tracker so the first poll of the new stream
            # cannot look like a "jump to the queued item" (see poll()).
            self.queued = None
            self._attr_elapsed_time = 0
            self._attr_elapsed_time_last_updated = time.time()
            self._position_last_moved = time.time()
            self._stream_end_logged = False
            self.update_state()
        except Exception:  # noqa: BLE001 - a failed command is only logged
            self.logger.error("Failed to Play Media on: %s", self.name)
            return

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next (queue) item on the player."""
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        # Music Assistant hands the next item over exactly once and never
        # retries (player_queues/stream_feeder._enqueue_next_item), so one failed POST used
        # to mean the app ran out of audio at the end of the track. Retry here, and say
        # what happened at INFO so a missed handover is visible in the normal log.
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                device_info = await self.roku.update()

                app_running = self._app_in_front(device_info)

                if not app_running:
                    self.logger.warning(
                        "Not enqueuing %s on %s: none of the Roku apps %s is in front",
                        media.title,
                        self.name,
                        ", ".join(self.app_ids),
                    )
                    return
                await self.roku_input(
                    {
                        "u": stream_url,
                        "t": "a",
                        "albumName": media.album,
                        "songName": media.title,
                        "artistName": media.artist,
                        "albumArt": media.image_url,
                        "songFormat": _stream_format(stream_url),
                        "duration": served_duration(media, stream_url),
                        "enqueue": "true",
                    },
                )
                self.queued = media
                self.logger.info("Enqueued %s on %s", media.title, self.name)
                return
            except Exception:  # noqa: BLE001 - any failure is retried
                self.logger.error(
                    "Failed to Enqueue Media on: %s (attempt %d/%d)", self.name, attempt, attempts
                )
                # the handover holds the player's lock, so don't wait after the last try
                if attempt < attempts:
                    await asyncio.sleep(2)
        self.logger.error(
            "Gave up enqueuing %s on %s after %d attempts", media.title, self.name, attempts
        )

    async def poll(self) -> None:
        """Poll player for state updates."""
        # Pull Device State
        try:
            device_info = await self.roku.update()
            self._attr_available = True
        except Exception:  # noqa: BLE001 - any failure marks the player unavailable
            self._attr_available = False
            self.logger.error("Failed to retrieve Update from: %s", self.name)
            self.update_state()
            return

        app_running = self._app_in_front(device_info)

        self._attr_powered = app_running

        # If Media's Playing update its state
        if self.powered and app_running:
            try:
                media_state = await self.roku._get_media_state()

                play_states: dict[str, PlaybackState] = {
                    "play": PlaybackState.PLAYING,
                    "pause": PlaybackState.PAUSED,
                }

                self._attr_playback_state = play_states.get(
                    media_state["@state"], PlaybackState.IDLE
                )

                if "position" in media_state:
                    try:
                        position = int(media_state["position"].split(" ", 1)[0]) / 1000
                        prev_position = self._attr_elapsed_time
                        now = time.time()
                        # the app only ever moves on to the item we enqueued,
                        # and that shows as the position falling back towards 0. Only then
                        # is "current media = queued" true: never on a plain jump (which
                        # every fresh play produced) and never when nothing is queued
                        # (which used to blank the current track and freeze the queue).
                        if (
                            prev_position is not None
                            and self.queued is not None
                            and position < prev_position - 10
                        ):
                            self._attr_current_media = self.queued
                            self.queued = None
                            self.logger.info(
                                "%s moved on to enqueued item %s",
                                self.name,
                                self._attr_current_media.title,
                            )
                        # The app has no end-of-track signal: when its buffer drains it sits
                        # in state "play" with position == duration for ever. Report a
                        # position frozen at the end of the stream as IDLE, so Music
                        # Assistant can finish the queue, and a real stall shows as one.
                        # Only time spent playing counts: a pause near the end isn't one.
                        # A duration of 0 is a stream of unknown length, which has no end.
                        duration = (
                            int(media_state["duration"].split(" ", 1)[0]) / 1000
                            if "duration" in media_state
                            else 0
                        )
                        if (
                            position != prev_position
                            or self._position_last_moved is None
                            or self._attr_playback_state != PlaybackState.PLAYING
                        ):
                            self._position_last_moved = now
                            self._stream_end_logged = False
                        elif (
                            self._attr_playback_state == PlaybackState.PLAYING
                            and duration > 0
                            and position >= duration - 1.5
                            and now - self._position_last_moved >= 10
                        ):
                            self._attr_playback_state = PlaybackState.IDLE
                            # every poll finds the app in "play" again: say it once
                            if not self._stream_end_logged:
                                self._stream_end_logged = True
                                self.logger.info(
                                    "%s stream ended (position frozen at %.1fs for %.0fs)",
                                    self.name,
                                    position,
                                    now - self._position_last_moved,
                                )
                        self._attr_elapsed_time = position
                        self._attr_elapsed_time_last_updated = now
                    except ValueError, AttributeError:
                        self.logger.info(
                            "Playback Position received from %s Was Invalid", self.name
                        )

                self.update_state()

                if (
                    self.player is None
                    or not (current_media := self.player.current_media)
                    or self._attr_playback_state != PlaybackState.PLAYING
                ):
                    return

                image_url = current_media.image_url or ""

                album_name = current_media.album or ""
                song_name = current_media.title or ""
                artist_name = current_media.artist or ""
                if app_running and self.flow_mode:
                    await self.roku_input(
                        {
                            "u": "",
                            "t": "m",
                            "albumName": album_name,
                            "songName": song_name,
                            "artistName": artist_name,
                            "albumArt": image_url,
                            "isLive": "true",
                        },
                    )
            except Exception:  # noqa: BLE001 - a failed media state read must not fail the poll
                self.logger.warning("Failed to update media state for: %s", self.name)

        self.update_state()

    async def roku_input(self, params: dict[str, Any] | None = None) -> None:
        """Send request to the running application on the Roku device."""
        if params is None:
            params = {}

        encoded = urlencode(params)
        await self.roku._request(f"input?{encoded}", method="POST", encoded=True)

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        self.logger.info("Player %s unloaded", self.name)
        await super().on_detach()

    async def on_remove(self) -> None:
        """Disconnect from the Roku, so that a discovery registers it as a new player."""
        await cast("MediaAssistantprovider", self.provider).forget_player(self)

    def _app_in_front(self, device: Device, screensaver_counts: bool = True) -> bool:
        """
        Return whether one of the listed apps is in front on the Roku.

        :param device: The Roku's state, from the latest update.
        :param screensaver_counts: Whether the app under the screensaver counts as in front.
        """
        app = device.app
        if app is None:
            return False
        if app.screensaver and not screensaver_counts:
            return False
        return app.app_id in self.app_ids

    async def _app_to_launch(self) -> str | None:
        """
        Return the first listed app that is installed on the Roku, or None.

        A single listed app is returned as is, without asking the Roku for its apps.
        """
        app_ids = self.app_ids
        if len(app_ids) <= 1:
            return app_ids[0] if app_ids else None
        # only the app list: a full update would fetch the device state again too
        installed = {app.get("@id") for app in await self.roku._get_apps()}
        return next((app_id for app_id in app_ids if app_id in installed), None)


def _stream_format(stream_url: str) -> str:
    """
    Return the stream format to tell the app for a stream of Music Assistant.

    :param stream_url: The URL of the stream, which ends in the extension of its codec.
    """
    return urlparse(stream_url).path.rsplit(".", 1)[-1]
