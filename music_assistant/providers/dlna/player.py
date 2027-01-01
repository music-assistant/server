"""DLNA Player."""

import asyncio
import functools
import math
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Concatenate
from urllib.parse import urljoin, urlparse
from xml.etree.ElementTree import ParseError

import defusedxml.ElementTree as DefusedET
from aiohttp import ClientPayloadError
from aiohttp.http_exceptions import ContentLengthError
from async_upnp_client.exceptions import UpnpError, UpnpResponseError
from async_upnp_client.profiles.dlna import DmrDevice, TransportState
from music_assistant_models.enums import IdentifierType, PlaybackState, PlayerFeature, ProtocolRole
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.player import PlayerSource

from music_assistant.constants import VERBOSE_LOG_LEVEL, PlaybackQuality
from music_assistant.helpers.upnp import create_didl_metadata, get_sonos_zone
from music_assistant.models.player import DeviceInfo, Player
from music_assistant.models.player_protocol import PlaybackQuirk, PlayerProtocol

from .constants import (
    COMMAND_REFRESH_DELAYS,
    CONF_FULL_TRACK_INFO_IN_TITLE,
    FILE_START_CHECK_INTERVAL,
    FILE_START_CHECK_TIMEOUT,
    MEDIA_START_TIMEOUT,
    PLAYER_CONFIG_ENTRIES,
)

if TYPE_CHECKING:
    from async_upnp_client.client import UpnpDevice, UpnpService, UpnpStateVariable
    from music_assistant_models.config_entries import ConfigEntry
    from music_assistant_models.player import PlayerMedia

    from .provider import DLNAPlayerProvider


def udn_identifiers(udn: str) -> list[tuple[IdentifierType, str]]:
    """
    Return the identifiers a renderer reports for matching with other protocols.

    :param udn: The UDN of the renderer, with or without its "uuid:" prefix.
    """
    uuid_value = udn[5:] if udn.lower().startswith("uuid:") else udn
    # the UDN of a Sonos renderer is the UUID of its Sonos player plus "_MR"
    uuid_value = uuid_value.removesuffix("_MR")
    identifiers = [(IdentifierType.UUID, uuid_value)]
    # a Sonos Amp or soundbar with a headphone zone serves a renderer for that zone on
    # the same MAC address and IP, which must not be linked to the speaker itself
    if zone := get_sonos_zone(uuid_value):
        identifiers.append((IdentifierType.ZONE, zone))
    return identifiers


def catch_request_errors[DLNAPlayerT: "DLNAPlayer", **P, R](
    func: Callable[Concatenate[DLNAPlayerT, P], Awaitable[R]],
) -> Callable[Concatenate[DLNAPlayerT, P], Coroutine[Any, Any, R | None]]:
    """Catch UpnpError errors."""

    @functools.wraps(func)
    async def wrapper(self: DLNAPlayerT, /, *args: P.args, **kwargs: P.kwargs) -> R | None:
        """Catch UpnpError errors and check availability before and after request."""
        self.last_command = time.time()
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self.logger.debug(
                "Handling command %s for player %s",
                func.__name__,
                self.display_name,
            )
        if not self.available and func.__name__ not in ("pause", "stop"):
            self.logger.warning("Device disappeared when trying to call %s", func.__name__)
            return None
        try:
            return await func(self, *args, **kwargs)
        except UpnpError as err:
            self.force_poll = True
            if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
                self.logger.exception("Error during call %s", func.__name__)
            else:
                self.logger.error("Error during call %s: %r", func.__name__, str(err))
        return None

    return wrapper


class DLNAPlayer(PlayerProtocol):
    """
    The DLNA renderer of a device.

    A DLNA renderer is an audio protocol: a device with native provider support
    (e.g., Sonos) gets it as an output of its player, any other device becomes a
    player of its own with DLNA as its only output.
    """

    # no vendor has native DLNA support in MA
    _attr_role = ProtocolRole.AUDIO
    # a renderer that starts its next track by itself plays it within this many seconds
    _attr_end_of_item_advance_delay = 5

    def __init__(
        self,
        provider: DLNAPlayerProvider,
        protocol_id: str,
        description_url: str,
        device: DmrDevice | None = None,
    ) -> None:
        """
        Init Player.

        The protocol_id is the udn.
        """
        super().__init__(provider, protocol_id)

        self.device = device
        self.description_url = description_url  # last known location (description.xml) url

        self.lock = asyncio.Lock()  # Held when connecting or disconnecting the device

        self.force_poll = False  # used, if connection is lost

        self._observed_playback_state: PlaybackState | None = None
        # until when a stopped device is taken to be starting the media it was handed
        # (infinite while it is being handed over)
        self._start_expected_until = 0.0
        self._playing_since: float | None = None
        # the first position the device reported for this track, and whether it moved since
        self._first_position: float | None = None
        self._position_moved = False
        # a position the device was polled at before this time predates a stop or new media
        self._position_valid_from = 0.0
        # the check of where a LinkPlay device starts the file it was just handed
        self._file_start_check: asyncio.Task[None] | None = None

        # Track BOOTID in SSDP advertisements for device changes
        self.bootid: int | None = None
        self.last_seen = time.time()
        self.last_command = time.time()

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of the renderer in how it wants its audio delivered."""
        quirks = {PlaybackQuirk.FETCHES_FILES}
        if self.device is None:
            return quirks
        # most renderers take a file that ends early as the end of the track and play on
        # gapless, so silence to fill it up would be a gap. A Sonos S1 speaker beeps at such a
        # file instead, and AirScreen (which ends the name of its renderer with [DMR]) plays
        # the track again
        manufacturer = (self.device.manufacturer or "").lower()
        if "sonos" in manufacturer or (self.device.name or "").endswith("[DMR]"):
            quirks.add(PlaybackQuirk.REQUIRES_COMPLETE_FILES)
        # a Cambridge Audio NP30 asks for a radio station or a live source as a part of a
        # file, and only plays an answer that is one
        if "np30" in f"{self.device.model_name} {self.device.name}".lower():
            quirks.add(PlaybackQuirk.REQUIRES_CONTENT_RANGE)
        # gmrender-resurrect goes on into the next track of the play before
        if "ivo clarysse" in manufacturer:
            quirks.add(PlaybackQuirk.KEEPS_OLD_NEXT_TRACK)
        return quirks

    @property
    def applicable_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks that make a difference for the renderer, which a user can try."""
        return super().applicable_playback_quirks | {PlaybackQuirk.KEEPS_OLD_NEXT_TRACK}

    @property
    def can_seek_in_file(self) -> bool:
        """Return whether the renderer offers a seek in what it plays now."""
        return self.device is not None and self.device.can_seek_rel_time

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    @property
    def stops_on_pause(self) -> bool:
        """Return whether a pause stops the renderer, as its user set it to."""
        # having the Stop action suffices: stop() gets through with stale transport actions too
        return (
            self.device is not None
            and self.device.has_stop
            and self.get_config_value("replace_pause_with_stop", return_type=bool)
        )

    @property
    def listed_formats(self) -> list[str]:
        """Return the formats other than video and images that the renderer lists for HTTP."""
        if self.device is None:
            return []
        # an entry reads protocol:network:format:info, such as http-get:*:audio/flac:*
        entries = (entry.split(":", 3) for entry in self.device.sink_protocol_info)
        return sorted(
            {
                parts[2]
                for parts in entries
                if len(parts) == 4
                and parts[0] == "http-get"
                and not parts[2].startswith(("video/", "image/"))
            }
        )

    def set_available(self, available: bool) -> None:
        """Set the availability of the player."""
        self._attr_available = available

    async def setup(self) -> bool:
        """
        Set up player in MA.

        :return: True if setup was successful, False if device should be ignored.
        """
        await self._device_connect()

        # an ignored renderer is never attached, so never detached: its event
        # subscriptions (with auto-renewal) end here
        if self.device and not self.device.has_play_media:
            self.logger.debug("Ignoring %s - no play capability", self.device.name)
            await self._device_disconnect()
            return False

        if self.device and await self._is_sonos_passive_speaker():
            self.logger.debug("Ignoring %s - passive stereo pair speaker", self.device.name)
            await self._device_disconnect()
            return False

        if self.device and self._is_raumfeld_zone_renderer():
            self.logger.debug("Ignoring %s - Raumfeld zone renderer", self.device.name)
            # Connecting subscribed to its events with auto-renewal, and a player that is
            # never registered is never unloaded; the host creates a new zone renderer on
            # every regrouping, so each one would leave a subscription behind.
            await self._device_disconnect()
            # An install from before zone renderers were ignored may still hold a config
            # for it, linked to a player that keeps being restored. Removing the protocol
            # drops its player as well when nothing else is left of it.
            if self.mass.config.get_protocol_record(self.protocol_id):
                await self.mass.players.remove_protocol(self.protocol_id)
            return False

        self.set_static_attributes()
        await self.mass.players.register(self)
        if self.provider.get_protocol(self.protocol_id) is not self:
            # the attach skipped it (e.g. a disabled player or during a teardown):
            # release the subscriptions setup opened, as only an attached protocol
            # gets detached
            await self.on_detach()
        return True

    def set_static_attributes(self) -> None:
        """Set static attributes."""
        self._attr_needs_poll = True
        self._attr_poll_interval = 30
        self._set_player_features()

    async def set_dynamic_attributes(self) -> None:
        """Set dynamic attributes."""
        available = self.device is not None and self.device.profile_device.available
        self._attr_available = available
        if not available:
            return
        assert self.device is not None  # for type checking
        self._attr_name = self.device.name
        # a device reports an unknown volume as None (RenderingControl Volume/Mute unset
        # or not reported yet), which must stay unknown instead of collapsing to 0/unmuted
        volume_level = self.device.volume_level
        self._attr_volume_level = round(volume_level * 100) if volume_level is not None else None
        self._attr_volume_muted = self.device.is_volume_muted
        _playback_state = self._get_playback_state()
        assert _playback_state is not None  # for type checking
        prev_playback_state = self._observed_playback_state
        self._observed_playback_state = _playback_state
        if _playback_state != PlaybackState.PLAYING:
            self._playing_since = None
        elif prev_playback_state not in (None, PlaybackState.PLAYING):
            self._playing_since = time.time()
        self._attr_playback_state = self._playback_state_to_show(_playback_state)

        _device_uri = self.device.current_track_uri or ""
        prev_uri = self._attr_current_media.uri if self._attr_current_media else None
        if _playback_state == PlaybackState.IDLE or (prev_uri and prev_uri != _device_uri):
            # a new track (or a stop) starts the position over
            self._first_position = None
            self._position_moved = False
            if _playback_state != PlaybackState.IDLE:
                # a device that reports no position would otherwise carry on from the last track
                self._attr_elapsed_time = 0.0
                self._attr_elapsed_time_last_updated = time.time()
                if _playback_state == PlaybackState.PLAYING:
                    # the position timestamp may still date from the last track
                    self._playing_since = self._attr_elapsed_time_last_updated
        try:
            media_title = self.device.media_title
            media_artist = self.device.media_artist
            media_album = self.device.media_album_name
            media_image_url = self.device.media_image_url
            media_duration = self.device.media_duration
        except ParseError as err:
            # some devices (e.g. Bose SoundTouch) return malformed DIDL-Lite
            # metadata XML - drop the metadata but keep the player updated
            self.logger.debug(
                "Ignoring malformed media metadata from device %s: %s", self.display_name, err
            )
            media_title = media_artist = media_album = media_image_url = None
            media_duration = None
        self.set_current_media(
            uri=_device_uri,
            clear_all=True,
            title=media_title,
            artist=media_artist,
            album=media_album,
            image_url=media_image_url,
            duration=int(media_duration) if media_duration is not None else None,
        )

        self._attr_source_list = []
        # Let player controller determine active source, only override for known external sources
        if _device_uri and _device_uri.startswith(self.mass.streams.base_url):
            # MA stream - let controller determine source
            self._attr_active_source = None
        elif "spotify" in _device_uri:
            # Spotify or Spotify Connect
            self._attr_active_source = "spotify"
            self._attr_source_list = [
                PlayerSource(
                    id="spotify",
                    name="Spotify",
                    passive=True,
                    can_play_pause=self.device.has_pause,
                    # pause/next/previous are force-called, seek follows the live transport actions
                    can_seek=self.device.can_seek_rel_time,
                    can_next_previous=self.device.has_next and self.device.has_previous,
                )
            ]
        elif _device_uri:
            # External HTTP source
            self._attr_active_source = "http"
        else:
            # No URI - idle or unknown
            self._attr_active_source = None
        # TODO: extend this list with other possible sources
        self._update_elapsed_time(_playback_state, prev_playback_state)

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the given player (if any)."""
        return [*PLAYER_CONFIG_ENTRIES]

    # COMMANDS
    @catch_request_errors
    async def stop(self) -> None:
        """Send STOP command to given player."""
        assert self.device is not None  # for type checking
        self._cancel_file_start_check()
        self._start_expected_until = 0.0
        if self.device.can_stop:
            await self.device.async_stop()
        else:
            # Some devices report stale/empty CurrentTransportActions while still
            # accepting AVTransport Stop. Force-call Stop when action exists.
            await self._force_avt_action("Stop")
        self._schedule_state_refresh()

    @catch_request_errors
    async def play(self) -> None:
        """Send PLAY command to given player."""
        assert self.device is not None  # for type checking
        await self.device.async_play()
        self._schedule_state_refresh()

    @catch_request_errors
    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on given player."""
        assert self.device is not None  # for type checking
        self._cancel_file_start_check()
        prev_state = self._attr_playback_state
        # the renderer reports the stop below (and some do so for the new media as well) at any
        # moment until it plays
        self._start_expected_until = math.inf
        try:
            # always clear queue (by sending stop) first
            if self.device.can_stop:
                try:
                    await self.device.async_stop()
                except UpnpError as err:
                    self.logger.debug("%s did not stop first: %s", self.display_name, err)
            # not for every renderer: a HiFi Rose refuses it and then plays nothing
            if PlaybackQuirk.KEEPS_OLD_NEXT_TRACK in self.playback_quirks:
                await self._clear_next_media()
            url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
            serves_as_file = self.mass.streams.stream_url_serves_as_file(url)
            media = self._with_title_to_show(media)
            didl_metadata = create_didl_metadata(media, url, serves_as_file)
            title = media.title or media.uri
            # optimistically set the state here to help in case of a player
            # that is slow or failing to report state changes.
            self.set_current_media(uri=url, clear_all=True)
            self._first_position = None
            self._position_moved = False
            self._position_valid_from = time.time()
            self._attr_playback_state = PlaybackState.PLAYING
            self._attr_elapsed_time = 0
            self._attr_elapsed_time_last_updated = time.time()
            sent_at = time.time()
            await self.device.async_set_transport_uri(url, title, didl_metadata)
            await self.device.async_wait_for_can_play(10)
            await self.device.async_play()
        except Exception:
            self._start_expected_until = 0.0
            self._attr_playback_state = prev_state
            raise
        finally:
            # stays 0 when the player was stopped in the meantime
            self._start_expected_until = min(
                self._start_expected_until, time.time() + MEDIA_START_TIMEOUT
            )
            self._schedule_state_refresh()
        if serves_as_file and self._runs_linkplay_firmware():
            self._file_start_check = self.mass.create_task(
                self._check_file_start(url, title, didl_metadata, sent_at)
            )
        self.update_state()

    @catch_request_errors
    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next queue item on the player."""
        assert self.device is not None  # for type checking
        if (check := self._file_start_check) is not None and not check.done():
            # a second handover of the current file must not come after the next track
            await asyncio.wait([check])
        url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        media = self._with_title_to_show(media)
        didl_metadata = create_didl_metadata(
            media, url, self.mass.streams.stream_url_serves_as_file(url)
        )
        title = media.title or media.uri
        try:
            await self.device.async_set_next_transport_uri(url, title, didl_metadata)
        except UpnpError as err:
            self.logger.warning(
                "%s did not accept the next track (%s), it is started when the current track ends",
                self.display_name,
                err,
            )

    @catch_request_errors
    async def pause(self) -> None:
        """Send PAUSE command to given player."""
        assert self.device is not None  # for type checking

        if self.stops_on_pause:
            await self.stop()
            return

        if self.device.can_pause:
            await self.device.async_pause()
        # Some devices expose Pause but report stale CurrentTransportActions.
        # Force-call Pause when action exists; otherwise fallback to Stop.
        elif not await self._force_avt_action("Pause"):
            await self._force_avt_action("Stop")
        self._schedule_state_refresh()

    @catch_request_errors
    async def next_track(self) -> None:
        """Send NEXT TRACK command to given player."""
        assert self.device is not None  # for type checking
        if self.device.can_next:
            await self.device.async_next()
        else:
            # Some devices expose Next but report stale CurrentTransportActions.
            await self._force_avt_action("Next")
        self._schedule_state_refresh()

    @catch_request_errors
    async def previous_track(self) -> None:
        """Send PREVIOUS TRACK command to given player."""
        assert self.device is not None  # for type checking
        if self.device.can_previous:
            await self.device.async_previous()
        else:
            # Some devices expose Previous but report stale CurrentTransportActions.
            await self._force_avt_action("Previous")
        self._schedule_state_refresh()

    @catch_request_errors
    async def seek(self, position: int) -> None:
        """Send SEEK command to given player."""
        assert self.device is not None  # for type checking
        await self.device.async_seek_rel_time(timedelta(seconds=position))
        self._schedule_state_refresh()

    def on_file_requested_again(self) -> None:
        """Read the state back after the renderer resumed or seeked by itself."""
        # a renderer need not send an event for that, which would leave the old position on
        # display until the next regular poll
        self._schedule_state_refresh()

    @catch_request_errors
    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to given player."""
        assert self.device is not None  # for type checking
        await self.device.async_set_volume_level(volume_level / 100)
        self.mass.call_later(
            0.25,
            self._poll_volume_state,
            task_id=f"dlna_poll_volume_{self.protocol_id}",
        )

    @catch_request_errors
    async def volume_mute(self, muted: bool) -> None:
        """Send VOLUME MUTE command to given player."""
        assert self.device is not None  # for type checking
        await self.device.async_mute_volume(muted)
        await self._poll_volume_state()

    async def poll(self) -> None:
        """Poll player for state updates."""
        # try to reconnect the device if the connection was lost
        if not self.device:
            if not self.force_poll:
                return
            try:
                await self._device_connect()
            except UpnpError as err:
                raise PlayerUnavailableError from err

        assert self.device is not None
        # the device can be disconnected while it updates, e.g. when setup ignores the renderer
        device = self.device

        try:
            now = time.time()
            do_ping = self.force_poll or (now - self.last_seen) > 60
            with suppress(ValueError, ParseError):
                await device.async_update(do_ping=do_ping)
            self.last_seen = now if do_ping else self.last_seen
            if not device.profile_device.available:
                await self._resubscribe()
        except UpnpError as err:
            # Some devices (e.g. Denon HEOS) return SOAP responses containing
            # non-UTF-8 bytes in track metadata, which the underlying library
            # surfaces as a UpnpCommunicationError wrapping UnicodeDecodeError.
            # Treat this as a transient metadata issue and keep the player
            # connected; the next poll will likely succeed.
            if isinstance(err.__cause__, UnicodeDecodeError):
                self.logger.debug("Ignoring non-UTF-8 SOAP response from device: %r", err)
                return
            # Some firmware (e.g. Busch-Jaeger 8216 U) announces a Content-Length one byte
            # larger than the complete body it sends; that is a quirk, not a lost connection.
            if isinstance(err.__cause__, ClientPayloadError) and isinstance(
                err.__cause__.__cause__, ContentLengthError
            ):
                self.logger.debug("Ignoring Content-Length mismatch from device: %r", err)
                return
            self.logger.debug("Device unavailable: %r", err)
            await self._device_disconnect()
            raise PlayerUnavailableError from err
        finally:
            self.force_poll = False

    async def on_attach(self, player: Player) -> None:
        """
        Connect to the device again at the next poll when the object attaches after a detach.

        :param player: The player the protocol is attached to.
        """
        if not self.device:
            self.force_poll = True

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await super().on_detach()
        self._cancel_file_start_check()
        await self._device_disconnect()

    def _with_title_to_show(self, media: PlayerMedia) -> PlayerMedia:
        """
        Return the media with the title the device gets to show.

        :param media: The media to hand to the device.
        """
        if (
            not media.title
            or self.flow_mode
            or not self.get_config_value(CONF_FULL_TRACK_INFO_IN_TITLE, return_type=bool)
        ):
            return media
        return replace(
            media, title=" - ".join(filter(None, (media.title, media.artist, media.album)))
        )

    async def _device_connect(self) -> None:
        """Connect DLNA/DMR Device."""
        self.logger.debug("Connecting to device at %s", self.description_url)

        async with self.lock:
            if self.device:
                self.logger.debug("Trying to connect when device already connected")
                return

            # Connect to the base UPNP device
            if TYPE_CHECKING:
                assert isinstance(self.provider, DLNAPlayerProvider)  # for type checking
            upnp_device = await self.provider.upnp_factory.async_create_device(self.description_url)

            # Create profile wrapper
            self.device = DmrDevice(upnp_device, self.provider.notify_server.event_handler)

            # Subscribe to event notifications
            try:
                self.device.on_event = self._handle_event
                await self.device.async_subscribe_services(auto_resubscribe=True)
            except UpnpResponseError as err:
                # Device rejected subscription request. This is OK, variables
                # will be polled instead.
                self.logger.debug("Device rejected subscription: %r", err)
            except UpnpError as err:
                # Don't leave the device half-constructed
                self.device.on_event = None
                self.device = None
                self.logger.debug("Error while subscribing during device connect: %r", err)
                raise
            # connect was successful, update device info
            self._attr_device_info = DeviceInfo(
                model=self.device.model_name,
                manufacturer=self.device.manufacturer,
            )
            for identifier_type, value in udn_identifiers(self.protocol_id):
                self._attr_device_info.add_identifier(identifier_type, value)
            # MAC address is NOT extracted from UUID because the last 12 chars
            # of UPnP UUIDs are unreliable — many devices put random/model
            # values there, not the real hardware MAC. Instead, the player
            # controller resolves the real MAC via ARP during registration
            # using the IP address extracted below.
            # Try to extract just the IP from the URL for matching
            # presentationURL may be relative (e.g. "/"), resolve it against the description URL
            with suppress(ValueError):
                parsed = urlparse(
                    urljoin(self.description_url, self.device.device.presentation_url or "")
                )
                if parsed.hostname:
                    self._attr_device_info.add_identifier(
                        IdentifierType.IP_ADDRESS, parsed.hostname
                    )

    def _handle_event(
        self,
        service: UpnpService,
        state_variables: Sequence[UpnpStateVariable[Any]],
    ) -> None:
        """Handle state variable(s) changed event from DLNA device."""
        if not state_variables:
            # Indicates a failure to resubscribe, check if device is still available
            self.force_poll = True
            return
        if any(state_variable.name == "SinkProtocolInfo" for state_variable in state_variables):
            self.logger.debug(
                "%s lists these formats: %s", self.display_name, ", ".join(self.listed_formats)
            )
        poll_first = False
        if service.service_id == "urn:upnp-org:serviceId:AVTransport":
            current_uri = self._attr_current_media.uri if self._attr_current_media else ""
            for state_variable in state_variables:
                # Force a state refresh when player begins or pauses playback, or moves on
                # to another track by itself, to update the position info.
                # A device may repeat the uri of the playing track in every event.
                if state_variable.name == "CurrentTrackURI" and (
                    (state_variable.value or "") != current_uri
                ):
                    poll_first = True
                if state_variable.name == "TransportState" and state_variable.value in (
                    TransportState.PLAYING,
                    TransportState.PAUSED_PLAYBACK,
                ):
                    self.force_poll = True
                    poll_first = True
                    self.logger.log(
                        VERBOSE_LOG_LEVEL,
                        "Received new state from event for Player %s: %s",
                        self.display_name,
                        state_variable.value,
                    )
        self.last_seen = time.time()
        self.mass.create_task(self._update_player(poll_first=poll_first))

    async def _update_player(self, poll_first: bool = False) -> None:
        """
        Update DLNA Player.

        :param poll_first: Refresh the device state before reading it, so that the
            position info belongs to the state that is about to be reported.
        """
        if poll_first:
            # an unavailable device is reported as such by the state update below
            with suppress(PlayerUnavailableError):
                await self.poll()
        prev_url = self._attr_current_media.uri if self._attr_current_media is not None else ""
        prev_state = self._attr_playback_state
        await self.set_dynamic_attributes()
        current_url = self._attr_current_media.uri if self._attr_current_media is not None else ""
        current_state = self._attr_playback_state

        if (prev_url != current_url) or (prev_state != current_state):
            # fetch track details on state or url change
            self.force_poll = True

        try:
            self.update_state()
        except KeyError, TypeError:
            # at start the update might come faster than the config is initialized
            await asyncio.sleep(2)
            self.update_state()

    def _set_player_features(self) -> None:
        """Set Player Features based on config values and capabilities."""
        assert self.device is not None  # for type checking
        supported_features: set[PlayerFeature] = set()

        # Only add PLAY_MEDIA if the device actually supports playback
        # Passive speakers (like stereo pair satellites) don't have play capability
        if self.device.has_play_media:
            supported_features.add(PlayerFeature.PLAY_MEDIA)
            # a renderer without the action to set its next track plays a queue in flow mode
            # by default. One that lists it may still refuse it or stop at the end of a track:
            # the queue then starts the next track on it (see end_of_item_advance_delay)
            if self.device.has_next_transport_uri:
                supported_features.add(PlayerFeature.ENQUEUE)
                supported_features.add(PlayerFeature.GAPLESS_PLAYBACK)

        if self.device.has_volume_level:
            supported_features.add(PlayerFeature.VOLUME_SET)
        if self.device.has_volume_mute:
            supported_features.add(PlayerFeature.VOLUME_MUTE)
        if self.device.has_pause:
            supported_features.add(PlayerFeature.PAUSE)
        if self.device.has_next and self.device.has_previous:
            supported_features.add(PlayerFeature.NEXT_PREVIOUS)
        if self.device.has_seek_rel_time:
            supported_features.add(PlayerFeature.SEEK)
        self._attr_supported_features = supported_features

    def _is_raumfeld_zone_renderer(self) -> bool:
        """Check if this is a virtual zone renderer published by a Teufel Raumfeld host."""
        if not self.device:
            return False
        manufacturer = (self.device.manufacturer or "").lower()
        # current firmware reports "Lautsprecher Teufel GmbH", older firmware "Raumfeld GmbH"
        if "teufel" not in manufacturer and "raumfeld" not in manufacturer:
            return False
        # A Raumfeld host publishes a renderer for every zone next to the speakers' own
        # renderers, all under the host's IP and with the host's model, so MA would link
        # them to the host speaker and list each one as a speaker of its own. They are
        # created per zone and change with every regrouping. Only a speaker's own renderer
        # carries the RaumfeldGenerator service.
        return not any(
            "RaumfeldGenerator" in service.service_type
            for service in self.device.profile_device.root_device.all_services
        )

    def _runs_linkplay_firmware(self) -> bool:
        """Check if the renderer runs LinkPlay firmware (e.g. WiiM or Audio Pro)."""
        if not self.device:
            return False
        manufacturer = (self.device.manufacturer or "").lower()
        # WiiM and most other LinkPlay based devices report "Linkplay Technology Inc."
        return "linkplay" in manufacturer or "audio pro" in manufacturer

    async def _is_sonos_passive_speaker(self) -> bool:
        """
        Check if this is a Sonos passive stereo pair speaker.

        Queries the device's own topology. If that returns 403, the device is
        considered passive (passive satellites and speakers with UPnP disabled
        block topology queries). If successful, checks for Invisible="1" attribute.
        """
        if not self.device:
            return False

        manufacturer = (self.device.manufacturer or "").lower()
        if "sonos" not in manufacturer:
            return False

        # Extract base UUID (strip "uuid:" prefix and "_MR" suffix)
        our_uuid = self.protocol_id.removeprefix("uuid:").removesuffix("_MR")

        # Query this device's topology
        upnp_device = self.device.profile_device.root_device
        result = await self._check_invisible_in_topology(upnp_device, our_uuid)

        # Return the result: True if passive/403, False if active or check failed
        return result if result is not None else False

    async def _check_invisible_in_topology(
        self, upnp_device: UpnpDevice, our_uuid: str
    ) -> bool | None:
        """
        Check if our UUID is marked as Invisible in the topology.

        :param upnp_device: UPnP device to query
        :param our_uuid: Our device UUID to search for
        :return: True if invisible/403 error, False if visible, None if check failed
        """
        zone_topology_service = None
        for service in upnp_device.all_services:
            if "ZoneGroupTopology" in service.service_type:
                zone_topology_service = service
                break

        if not zone_topology_service:
            return None

        try:
            action = zone_topology_service.action("GetZoneGroupState")
            if not action:
                return None

            result = await action.async_call()
            zone_group_state_xml = result.get("ZoneGroupState", "")
            if not zone_group_state_xml:
                return None

            root = DefusedET.fromstring(zone_group_state_xml)
            for member in root.iter("ZoneGroupMember"):
                if member.get("UUID", "").upper() == our_uuid.upper():
                    return str(member.get("Invisible", "0")) == "1"

        except UpnpResponseError as err:
            # 403 Forbidden indicates passive satellite (blocks topology queries)
            if "403" in str(err):
                self.logger.debug(
                    "Sonos device %s returned 403 - treating as passive satellite",
                    our_uuid,
                )
                return True
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Error checking Sonos zone topology: %s",
                err,
            )
        except (UpnpError, DefusedET.ParseError) as err:
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Error checking Sonos zone topology: %s",
                err,
            )

        return None

    def _update_elapsed_time(
        self, playback_state: PlaybackState, prev_playback_state: PlaybackState | None
    ) -> None:
        """Update the elapsed time from the position the device reports, or MA's own clock."""
        # a device reports 'no position' as None (RelativeTimePosition unset, sent as
        # NOT_IMPLEMENTED or unparsable), so a reported 0 is a position like any other
        # and is adopted instead of being discarded as 'not reported'.
        assert self.device is not None  # for type checking
        media_position = self.device.media_position
        position_updated_at = self.device.media_position_updated_at
        if playback_state == PlaybackState.IDLE:
            # the position is only polled while the device plays or is paused, so the one
            # it had at a stop stays behind until the next start has been polled
            self._position_valid_from = time.time()
        if (
            media_position is not None
            and position_updated_at is not None
            and position_updated_at.timestamp() < self._position_valid_from
        ):
            media_position = None
        if (check := self._file_start_check) is not None and not check.done():
            # a device can report a new file at an old seek target until its start is checked
            media_position = None
        if media_position is not None and not self._position_moved:
            # some renderers (e.g. LinkPlay) keep reporting 00:00:00 while they play, which
            # would restart the elapsed time at every resume: until the position has moved
            # on this track, it is only adopted once and MA keeps its own clock after that
            if self._first_position is None:
                self._first_position = media_position
            elif media_position != self._first_position:
                self._position_moved = True
            else:
                media_position = None
        if media_position is not None:
            self._attr_elapsed_time = float(media_position)
            if position_updated_at is not None:
                anchor = position_updated_at.timestamp()
                if self._playing_since is not None:
                    # a device only re-stamps a position that actually changed, so shortly
                    # after a resume the timestamp still dates from before the pause. The
                    # position may not be extrapolated across the time it was not playing.
                    anchor = max(anchor, self._playing_since)
                self._attr_elapsed_time_last_updated = anchor
            return
        # MA's own clock, which follows a pause, a resume or a stop of the device
        if self._attr_elapsed_time is None or self._attr_elapsed_time_last_updated is None:
            return
        now = time.time()
        if playback_state == PlaybackState.IDLE:
            self._attr_elapsed_time = 0.0
            self._attr_elapsed_time_last_updated = now
        elif prev_playback_state == PlaybackState.PLAYING != playback_state:
            # paused: hold the position where it was
            self._attr_elapsed_time += now - self._attr_elapsed_time_last_updated
            self._attr_elapsed_time_last_updated = now
        elif self._playing_since is not None and prev_playback_state not in (
            None,
            PlaybackState.PLAYING,
        ):
            # resumed: continue from where it was paused
            self._attr_elapsed_time_last_updated = self._playing_since

    def _get_playback_state(self) -> PlaybackState | None:
        """Return current PlaybackState of the player."""
        if self.device is None:
            return None
        if self.device.transport_state is None:
            return PlaybackState.IDLE
        if self.device.transport_state in (
            TransportState.PLAYING,
            TransportState.TRANSITIONING,
        ):
            return PlaybackState.PLAYING
        if self.device.transport_state in (
            TransportState.PAUSED_PLAYBACK,
            TransportState.PAUSED_RECORDING,
        ):
            return PlaybackState.PAUSED
        if self.device.transport_state == TransportState.VENDOR_DEFINED:
            # Unable to map this state to anything reasonable, fallback to idle
            return PlaybackState.IDLE

        return PlaybackState.IDLE

    def _playback_state_to_show(self, reported: PlaybackState) -> PlaybackState:
        """
        Return the playback state of the player, which plays while its device starts new media.

        :param reported: The playback state the device reports.
        """
        if reported != PlaybackState.IDLE:
            # a device that did not get the play command yet may report that it loads the media
            if self._start_expected_until != math.inf:
                self._start_expected_until = 0.0
        elif time.time() < self._start_expected_until:
            return PlaybackState.PLAYING
        return reported

    async def _poll_volume_state(self) -> None:
        """
        Poll the device for current volume/mute state and update player.

        Some DLNA devices don't send RenderingControl events for
        volume/mute changes initiated via UPnP actions, and the library
        skips polling RC state variables when subscribed to events.
        This forces a targeted poll to keep state in sync.
        """
        if not self.device:
            return
        actions: list[str] = []
        if self.device.has_volume_level:
            actions.append("GetVolume")
        if self.device.has_volume_mute:
            actions.append("GetMute")
        if not actions:
            return
        await self.device._async_poll_state_variables("RC", actions, InstanceID=0, Channel="Master")
        await self._update_player()

    def _schedule_state_refresh(self) -> None:
        """Read the transport state back shortly after a transport command."""
        # many devices send no event for these, which would leave the old state, track and
        # position on display until the next regular poll
        for index, delay in enumerate(COMMAND_REFRESH_DELAYS):
            self.mass.call_later(
                delay, self._refresh_state, task_id=f"dlna_refresh_{index}_{self.protocol_id}"
            )

    async def _refresh_state(self) -> None:
        """Poll the full device state and update the player."""
        if not self.device:
            # unloaded (or dropped) since the command was sent; a forced poll on a
            # disconnected device would reconnect and resubscribe it
            return
        # a subscribed device only re-reads its transport state on a forced poll
        self.force_poll = True
        await self._update_player(poll_first=True)

    async def _device_disconnect(self) -> None:
        """Destroy connections to the device."""
        async with self.lock:
            if not self.device:
                self.logger.debug("Disconnecting from device that's not connected")
                return

            self.logger.debug("Disconnecting from %s", self.device.name)

            self.device.on_event = None
            old_device = self.device
            self.device = None
            self.set_available(False)
            await old_device.async_unsubscribe_services()
        self.update_state()

    async def _resubscribe(self) -> None:
        """Renew the event subscriptions of a device that responds again after a failed renewal."""
        async with self.lock:
            if not self.device or self.device.profile_device.available:
                return
            self.logger.debug("Resubscribing to %s after a failed event renewal", self.device.name)
            await self.device.async_unsubscribe_services()
            # the library marks the device unavailable on a failed renewal and never resets it
            self.device.profile_device.available = True
            try:
                await self.device.async_subscribe_services(auto_resubscribe=True)
            except UpnpResponseError as err:
                self.logger.debug("Device rejected subscription: %r", err)

    async def _force_avt_action(self, name: str) -> bool:
        """Call an AVTransport action regardless of CurrentTransportActions; False if absent."""
        assert self.device is not None  # for type checking
        action = self.device._action("AVT", name)
        if action is None:
            return False
        await action.async_call(InstanceID=0)
        return True

    async def _clear_next_media(self) -> None:
        """Take back the next track the renderer was handed."""
        assert self.device is not None  # for type checking
        if not self.device.has_next_transport_uri:
            return
        try:
            await self.device.async_set_next_transport_uri("", "", "")
        except UpnpError as err:
            self.logger.debug("%s did not clear its next track: %s", self.display_name, err)

    async def _check_file_start(self, url: str, title: str, metadata: str, sent_at: float) -> None:
        """
        Hand a LinkPlay device its file again when it does not load it at its first byte.

        :param url: The URL of the file the device was handed.
        :param title: The title the file was handed with.
        :param metadata: The DIDL-Lite metadata the file was handed with.
        :param sent_at: The time the file was handed over.
        """
        position = await self._read_file_start(url, sent_at)
        if position is None or (device := self.device) is None:
            return
        # The firmware loads a new file where an earlier seek on the device went, and drops
        # it when that is past its end. It does so once, so a second handover starts right.
        self.logger.debug(
            "%s loads its new file at %s s, handing it over again", self.display_name, position
        )
        # the position read so far is that of the first handover
        self._first_position = None
        self._position_moved = False
        self._position_valid_from = time.time()
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        try:
            await device.async_set_transport_uri(url, title, metadata)
            await device.async_wait_for_can_play(10)
            await device.async_play()
        except UpnpError as err:
            self.logger.warning("%s did not take its file again: %s", self.display_name, err)
        self.update_state()

    async def _read_file_start(self, url: str, sent_at: float) -> int | None:
        """
        Read where a device starts a file until it plays it.

        :param url: The URL of the file the device was handed.
        :param sent_at: The time the file was handed over.
        :return: The position the device loads the file at, None when it starts at the beginning
            or no longer has the file.
        """
        while (device := self.device) is not None:
            try:
                await device._async_poll_state_variables(
                    "AVT", ["GetTransportInfo", "GetPositionInfo"], InstanceID=0
                )
            except UpnpError as err:
                self.logger.debug("%s did not report its position: %s", self.display_name, err)
                return None
            if device.current_track_uri != url:
                return None
            position = device.media_position
            # a file the device has yet to load is reported as being at its end
            if position is not None and position != device.media_duration:
                if position > time.time() - sent_at:
                    return position
                if device.transport_state == TransportState.PLAYING:
                    return None
            if time.time() - sent_at > FILE_START_CHECK_TIMEOUT:
                return None
            await asyncio.sleep(FILE_START_CHECK_INTERVAL)
        return None

    def _cancel_file_start_check(self) -> None:
        """Call off the check of where a LinkPlay device starts its file."""
        if (check := self._file_start_check) is not None:
            self._file_start_check = None
            check.cancel()
