"""
Sonos Player provider for Music Assistant: SonosPlayer object/model.

Note that large parts of this code are copied over from the Home Assistant
integration for Sonos.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from music_assistant_models.enums import (
    ContentType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerState,
)
from music_assistant_models.errors import PlayerCommandFailed
from soco import SoCoException
from soco.core import MUSIC_SRC_RADIO, SoCo
from soco.data_structures import DidlAudioBroadcast

from music_assistant.constants import (
    VERBOSE_LOG_LEVEL,
    IcyMetadata,
    PlaybackQuality,
)
from music_assistant.helpers.player import StreamPositionCounter
from music_assistant.helpers.upnp import create_didl_metadata, get_sonos_zone
from music_assistant.models.player import DeviceInfo, Player, PlayerMedia, PlayerSource
from music_assistant.models.player_protocol import PlayableFormat, PlaybackQuirk, PlayerProtocol

from .constants import (
    AVAILABILITY_TIMEOUT,
    COMMAND_POLL_DELAY,
    DURATION_SECONDS,
    LINEIN_SOURCE_MAPPING,
    NEVER_TIME,
    PLAYER_FEATURES,
    PLAYER_SOURCE_MAP,
    POLL_INTERVAL,
    POSITION_SECONDS,
    RADIO_URI_SCHEME,
    RESUB_COOLDOWN_SECONDS,
    SONOS_STATE_TRANSITIONING,
    SOURCE_LINEIN,
    SOURCE_LINEIN_OF,
    SOURCE_TV,
    SUBSCRIPTION_SERVICES,
    SUBSCRIPTION_TIMEOUT,
    TRANSITION_POLL_INTERVAL,
)
from .helpers import SonosUpdateError, soco_error

if TYPE_CHECKING:
    from soco.events_base import Event as SonosEvent
    from soco.events_base import SubscriptionBase

    from .provider import SonosPlayerProvider

CALLBACK_TYPE = Callable[[], None]
LOGGER = logging.getLogger(__name__)


class SonosSubscriptionsFailed(PlayerCommandFailed):
    """Subscription creation failed."""


class SonosPlayer(PlayerProtocol):
    """Sonos Player implementation for S1 speakers."""

    # the speaker reports only the line-in or TV input it plays as its source
    _attr_trusts_reported_source = True

    def __init__(
        self,
        provider: SonosPlayerProvider,
        soco: SoCo,
        fixed_volume: bool,
    ) -> None:
        """
        Initialize SonosPlayer instance.

        :param fixed_volume: Whether the speaker is set to fixed volume output.
        """
        super().__init__(provider, soco.uid)
        self.soco = soco
        self.household_id: str = soco.household_id

        # Set player attributes
        self._attr_supported_features = set(PLAYER_FEATURES)
        # a speaker playing out at a fixed level (a Connect or Port wired into an amplifier)
        # rejects volume commands, so it is left without volume and mute control at all
        if not fixed_volume:
            self._attr_supported_features |= {PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE}
        self._attr_name = soco.player_name
        self._attr_device_info = DeviceInfo(
            model=soco.speaker_info["model_name"],
            manufacturer="Sonos",
        )
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, soco.ip_address)
        self._attr_device_info.add_identifier(IdentifierType.UUID, soco.uid)
        # a renderer of another zone of the chassis shares its MAC address
        if zone := get_sonos_zone(soco.uid):
            self._attr_device_info.add_identifier(IdentifierType.ZONE, zone)
        mac_address = self._extract_mac_from_player_id()
        if mac_address:
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)
        self._attr_needs_poll = True
        self._attr_poll_interval = POLL_INTERVAL
        self._attr_available = True
        self._attr_can_group_with = {provider.instance_id}

        # Subscriptions and events
        self._subscriptions: list[SubscriptionBase] = []
        self._subscription_lock: asyncio.Lock = asyncio.Lock()
        self._avtransport_event_lock: asyncio.Lock = asyncio.Lock()
        self._avtransport_tasks: set[asyncio.Task[None]] = set()
        self._last_activity: float = NEVER_TIME
        self._resub_cooldown_expires_at: float | None = None
        self._poll_task_id: str = f"sonos_poll_{self.protocol_id}"
        # the stream without an end the speaker was given to play as radio, and its position
        self._radio_stream_url: str | None = None
        self._stream_position = StreamPositionCounter()
        self._unloaded: bool = False

    @property
    def source_list(self) -> list[PlayerSource]:
        """Return the inputs the speaker played, with its line-in while its group plays it."""
        own_line_in = f"{SOURCE_LINEIN_OF}{self.soco.uid}"
        if (
            (leader_id := self.synced_to)
            and (leader := self.provider.get_protocol(leader_id))
            and leader.active_source == own_line_in
            and own_line_in not in (x.id for x in self._attr_source_list)
        ):
            return [
                *self._attr_source_list,
                replace(PLAYER_SOURCE_MAP[SOURCE_LINEIN], id=own_line_in),
            ]
        return self._attr_source_list

    @property
    def missing_subscriptions(self) -> set[str]:
        """Return a list of missing service subscriptions."""
        subscribed_services = {sub.service.service_type for sub in self._subscriptions}
        return SUBSCRIPTION_SERVICES - subscribed_services

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of a speaker in how it wants its audio delivered."""
        return {
            # a speaker pauses, resumes and seeks by asking for a part of a track
            PlaybackQuirk.FETCHES_FILES,
            # a WAV file that ends short of its length makes a speaker beep
            PlaybackQuirk.REQUIRES_COMPLETE_FILES,
        }

    @property
    def default_icy_metadata(self) -> IcyMetadata:
        """Return basic: a speaker shows the titles in an endless MP3 stream it plays as radio."""
        return IcyMetadata.BASIC

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return WAV, FLAC and MP3 in 16 bit at 44.1 and 48 kHz."""
        # S1 hardware is fixed to 16-bit at 44.1/48 kHz
        return [
            PlayableFormat(codec, (44100, 48000), (16,))
            for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
        ]

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the playable formats hold the sample rates the speaker plays."""
        return True

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level, which plays a live source with the shortest delay."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    async def setup(self) -> None:
        """Set up the player."""

        def _read_speaker_state() -> None:
            """Read the initial state from the speaker (NOT async friendly)."""
            self._attr_volume_level = self.soco.volume
            self._attr_volume_muted = self.soco.mute
            self.update_groups()
            if not self.synced_to:
                self.poll_media()

        await asyncio.to_thread(_read_speaker_state)
        await self.subscribe()
        await self.mass.players.register(self)
        if self.provider.get_protocol(self.protocol_id) is not self:
            # the attach skipped it (e.g. a disabled player or during a teardown):
            # release the subscriptions setup opened, as only an attached protocol
            # gets detached
            await self.on_detach()

    async def offline(self) -> None:
        """Handle removal of speaker when unavailable."""
        async with self._subscription_lock:
            await self._offline()

    async def on_attach(self, player: Player) -> None:
        """
        Follow the speaker's events again when the object attaches after a detach.

        :param player: The player the protocol is attached to.
        """
        if self._unloaded:
            self._unloaded = False
            await self.subscribe()

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await super().on_detach()
        # a poll already running in its worker thread cannot be interrupted, so the flag
        # is what keeps its results from reaching a player the controller no longer has
        self._unloaded = True
        # cancel_timer only reaches a poll that is still pending: once the timer fired,
        # the poll runs as a task under the same id and cancel_task is what stops it
        self.mass.cancel_timer(self._poll_task_id)
        self.mass.cancel_task(self._poll_task_id)
        # playback events still queued on the lock must not query the speaker any more
        for task in self._avtransport_tasks:
            task.cancel()
        # unsubscribe directly: offline() skips a speaker that is already marked
        # unavailable, which would leave its subscriptions behind. The lock keeps a
        # subscribe() that is still in flight from re-populating them afterwards.
        async with self._subscription_lock:
            await self.unsubscribe()

    async def stop(self) -> None:
        """Send STOP command to the player."""
        if self.synced_to:
            self.logger.debug(
                "Ignore STOP command for %s: Player is synced to another player.",
                self.protocol_id,
            )
            return
        if _is_line_in_or_tv(self._attr_active_source):
            # Play an invalid URI to force stop line-in sources
            with contextlib.suppress(SoCoException):
                await asyncio.to_thread(self.soco.play_uri, "")
        else:
            await asyncio.to_thread(self.soco.stop)
        self.schedule_poll()
        self.update_state()

    async def play(self) -> None:
        """Send PLAY command to the player."""
        if self.synced_to:
            self.logger.debug(
                "Ignore PLAY command for %s: Player is synced to another player.",
                self.protocol_id,
            )
            return
        await asyncio.to_thread(self.soco.play)
        self.schedule_poll()

    async def pause(self) -> None:
        """Send PAUSE command to the player."""
        if self.synced_to:
            self.logger.debug(
                "Ignore PAUSE command for %s: Player is synced to another player.",
                self.protocol_id,
            )
            return

        def _pause() -> bool:
            """Pause the speaker, reporting whether it accepts the command."""
            if "Pause" not in self.soco.available_actions:
                return False
            self.soco.pause()
            return True

        if not await asyncio.to_thread(_pause):
            # pause not possible
            await self.stop()
            return
        self.schedule_poll()

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to the player."""

        def set_volume_level(volume_level: int) -> None:
            self.soco.volume = volume_level

        await asyncio.to_thread(set_volume_level, volume_level)
        self.schedule_poll()

    async def volume_mute(self, muted: bool) -> None:
        """Send VOLUME MUTE command to the player."""

        def set_volume_mute(muted: bool) -> None:
            self.soco.mute = muted

        await asyncio.to_thread(set_volume_mute, muted)
        self.schedule_poll()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on the player."""
        if self.synced_to:
            # this should be already handled by the player manager, but just in case...
            msg = (
                f"Player {self.display_name} can not "
                "accept play_media command, it is synced to another player."
            )
            raise PlayerCommandFailed(
                msg,
                translation_key="play_media_synced",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )

        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        didl_metadata = create_didl_metadata(
            media, stream_url, self.mass.streams.stream_url_serves_as_file(stream_url)
        )
        is_announcement = media.media_type == MediaType.ANNOUNCEMENT
        # the stream of a queue in flow mode runs on past the duration of its first track
        endless = not media.duration or "/flow/" in stream_url
        # the radio path plays an endless MP3 stream, but stops on an endless WAV or FLAC one
        force_radio = not is_announcement and endless and urlparse(stream_url).path.endswith(".mp3")

        self._radio_stream_url = None
        await asyncio.to_thread(
            self.soco.play_uri, stream_url, meta=didl_metadata, force_radio=force_radio
        )
        if force_radio:
            self._stream_position.start()
            self._radio_stream_url = stream_url
        self.schedule_poll()

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing next media item."""
        if self.synced_to:
            # this should be already handled by the player manager, but just in case...
            msg = (
                f"Player {self.display_name} can not "
                "accept enqueue command, it is synced to another player."
            )
            raise PlayerCommandFailed(
                msg,
                translation_key="enqueue_synced",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )

        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        didl_metadata = create_didl_metadata(
            media, stream_url, self.mass.streams.stream_url_serves_as_file(stream_url)
        )

        def add_to_queue() -> None:
            self.soco.avTransport.SetNextAVTransportURI(
                [
                    ("InstanceID", 0),
                    ("NextURI", stream_url),
                    ("NextURIMetaData", didl_metadata),
                ]
            )

        await asyncio.to_thread(add_to_queue)
        self.schedule_poll()

    def on_file_requested_again(self) -> None:
        """Read the state back after the speaker resumed or seeked by itself."""
        # a speaker need not send an event for a seek, which would leave the old position on
        # display until the next regular poll
        self.schedule_poll()

    async def select_source(self, source: str) -> None:
        """Handle SELECT SOURCE command on the player."""
        if not _is_line_in_or_tv(source):
            await self.stop()
            return
        line_in_of: SonosPlayer | None = None
        device_id = source.removeprefix(SOURCE_LINEIN_OF)
        if source.startswith(SOURCE_LINEIN_OF) and device_id != self.soco.uid:
            line_in_of = cast("SonosPlayer | None", self.provider.get_protocol(device_id))
            if line_in_of is None:
                msg = f"The speaker {device_id} with this line-in is not available"
                raise PlayerCommandFailed(msg)

        def _switch_to_linein() -> None:
            if source == SOURCE_TV:
                self.soco.switch_to_tv()
            else:
                self.soco.switch_to_line_in(line_in_of.soco if line_in_of else None)

        await asyncio.to_thread(_switch_to_linein)
        self.schedule_poll()

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command on the player."""
        if self.synced_to:
            # this should not happen, but guard anyways
            raise RuntimeError("Player is synced, cannot set members")
        if not player_ids_to_add and not player_ids_to_remove:
            return
        player_ids_to_add = player_ids_to_add or []
        player_ids_to_remove = player_ids_to_remove or []

        if player_ids_to_remove:
            for player_id in player_ids_to_remove:
                if player_to_remove := cast("SonosPlayer", self.provider.get_protocol(player_id)):
                    await player_to_remove._unjoin()

        if player_ids_to_add:
            for player_id in player_ids_to_add:
                if player_to_add := cast("SonosPlayer", self.provider.get_protocol(player_id)):
                    await player_to_add._join(self.soco)

    def schedule_poll(self) -> None:
        """Read the speaker state back shortly after a command was sent to it."""
        self.mass.call_later(COMMAND_POLL_DELAY, self.poll, task_id=self._poll_task_id)

    async def poll(self) -> None:
        """Poll player for state updates."""

        def _poll() -> None:
            """Poll the speaker for updates (NOT async friendly)."""
            self.update_groups()
            self.poll_media()
            self._attr_volume_level = self.soco.volume
            self._attr_volume_muted = self.soco.mute

        if not self._attr_available:
            await self._check_availability()
            if not self._attr_available:
                return
        try:
            await asyncio.to_thread(_poll)
        except OSError, SoCoException, SonosUpdateError:
            # a single failed poll does not mean the speaker is gone; the availability
            # check decides based on how long it has been silent
            await self._check_availability()
        else:
            self._speaker_activity("poll")

    @soco_error()
    def poll_media(self) -> None:
        """Poll information about currently playing media."""
        transport_info = self.soco.get_current_transport_info()
        new_status = transport_info["current_transport_state"]

        if new_status == SONOS_STATE_TRANSITIONING:
            self._attr_poll_interval = TRANSITION_POLL_INTERVAL
            self._stream_position.interrupt()
            return
        self._attr_poll_interval = POLL_INTERVAL

        new_status = _convert_state(new_status)
        update_position = new_status != self._attr_playback_state
        self._attr_playback_state = new_status
        self._set_basic_track_info(update_position=update_position)
        self.update_player()

    async def update_ip(self, soco: SoCo) -> None:
        """
        Handle a Sonos player that was rediscovered at another IP-address.

        :param soco: The SoCo instance discovered at the new address.
        """
        if self._unloaded or self._attr_available:
            return
        self.logger.debug(
            "Player IP-address changed from %s to %s", self.soco.ip_address, soco.ip_address
        )
        # the UPnP endpoints of a SoCo instance are resolved once, when it is constructed,
        # so reaching the speaker at its new address takes the rediscovered instance
        self.soco = soco
        try:
            await asyncio.to_thread(self.ping)
        except SonosUpdateError:
            # the regular poll retries the new address until the speaker answers again
            return
        # mark the speaker alive before reading it back, so its state survives the update
        self._speaker_activity("IP change")
        await self.setup()
        self._attr_device_info = DeviceInfo(
            model=self._attr_device_info.model,
            manufacturer=self._attr_device_info.manufacturer,
        )
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, soco.ip_address)
        self._attr_device_info.add_identifier(IdentifierType.UUID, self.protocol_id)
        if zone := get_sonos_zone(self.protocol_id):
            self._attr_device_info.add_identifier(IdentifierType.ZONE, zone)
        mac_address = self._extract_mac_from_player_id()
        if mac_address:
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)
        self.update_player()

    @soco_error()
    def ping(self) -> None:
        """Test device availability. Failure will raise SonosUpdateError."""
        self.soco.renderingControl.GetVolume([("InstanceID", 0), ("Channel", "Master")], timeout=1)

    def update_player(self, signal_update: bool = True) -> None:
        """Update Sonos Player."""
        if self._unloaded:
            return
        self._update_attributes()
        if signal_update:
            # send update to the player manager right away only if we are triggered from an event
            # when we're just updating from a manual poll, the player manager
            # will detect changes to the player object itself
            self.mass.loop.call_soon_threadsafe(self.update_state)

    def log_subscription_result(self, result: Any, event: str, level: int = logging.DEBUG) -> None:
        """Log a message if a subscription action (create/renew/stop) results in an exception."""
        if not isinstance(result, Exception):
            return

        if isinstance(result, asyncio.exceptions.TimeoutError):
            message = "Request timed out"
            exc_info = None
        else:
            message = str(result)
            exc_info = result if not str(result) else None

        self.logger.log(
            level,
            "%s failed for %s: %s",
            event,
            self.display_name,
            message,
            exc_info=exc_info if self.logger.isEnabledFor(10) else None,
        )

    async def subscribe(self) -> None:
        """Initiate event subscriptions under an async lock."""
        async with self._subscription_lock:
            try:
                # Create event subscriptions.
                subscriptions = [
                    self._subscribe_target(getattr(self.soco, service), self._handle_event)
                    for service in self.missing_subscriptions
                ]
                if not subscriptions:
                    return
                self.logger.log(
                    VERBOSE_LOG_LEVEL, "Creating subscriptions for %s", self.display_name
                )
                results = await asyncio.gather(*subscriptions, return_exceptions=True)
                for result in results:
                    self.log_subscription_result(result, "Creating subscription", logging.WARNING)
                if any(isinstance(result, Exception) for result in results):
                    raise SonosSubscriptionsFailed  # noqa: TRY301 - handled by except below
            except SonosSubscriptionsFailed:
                self.logger.warning("Creating subscriptions failed for %s", self.display_name)
                # the subscription lock is already held here and is not reentrant
                await self._offline()

    async def unsubscribe(self) -> None:
        """Cancel all subscriptions."""
        if not self._subscriptions:
            return
        self.logger.log(VERBOSE_LOG_LEVEL, "Unsubscribing from events for %s", self.display_name)
        # drop the subscriptions before awaiting: if the unsubscribe is cancelled midway
        # they would stay behind as stale entries, and subscribe() skips the services it
        # believes are still subscribed, leaving the speaker without events entirely
        subscriptions, self._subscriptions = self._subscriptions, []
        results = await asyncio.gather(
            *(subscription.unsubscribe() for subscription in subscriptions),
            return_exceptions=True,
        )
        for result in results:
            self.log_subscription_result(result, "Unsubscribe")

    def update_groups(self) -> None:
        """Update group topology when polling."""
        asyncio.run_coroutine_threadsafe(self.create_update_groups_coro(), self.mass.loop)

    def create_update_groups_coro(
        self, event: SonosEvent | None = None
    ) -> Coroutine[Any, Any, None]:
        """Handle callback for topology change event."""

        def _get_soco_group() -> list[str]:
            """Ask SoCo cache for existing topology."""
            coordinator_uid = self.soco.uid
            joined_uids = []
            with contextlib.suppress(OSError, SoCoException):
                if self.soco.group and self.soco.group.coordinator:
                    coordinator_uid = self.soco.group.coordinator.uid
                    joined_uids = [
                        p.uid
                        for p in self.soco.group.members
                        if p.uid != coordinator_uid and p.is_visible
                    ]

            return [coordinator_uid, *joined_uids]

        async def _extract_group(event: SonosEvent | None) -> list[str]:
            """Extract group layout from a topology event."""
            group = event and event.zone_player_uui_ds_in_group
            if group:
                assert isinstance(group, str)
                return group.split(",")
            return await asyncio.to_thread(_get_soco_group)

        def _regroup(group: list[str]) -> None:
            """Rebuild internal group layout (async safe)."""
            if group == [self.soco.uid] and not self._attr_group_members:
                # Skip updating existing single speakers in polling mode
                return

            group_members_ids = []

            for uid in group:
                speaker = self.provider.get_protocol(uid)
                if speaker:
                    group_members_ids.append(uid)
                else:
                    self.logger.debug(
                        "%s group member unavailable (%s), will try again",
                        self.display_name,
                        uid,
                    )
                    return

            if self._attr_group_members == group_members_ids:
                # Useful in polling mode for speakers with stereo pairs or surrounds
                # as those "invisible" speakers will bypass the single speaker check
                return

            self._attr_group_members = group_members_ids
            self.mass.loop.call_soon_threadsafe(self.update_state)

            self.logger.debug("Regrouped %s: %s", self.display_name, self._attr_group_members)
            self.update_player()

        async def _handle_group_event(event: SonosEvent | None) -> None:
            """Get async lock and handle event."""
            if self._unloaded:
                return
            _provider = cast("SonosPlayerProvider", self._provider)
            async with _provider.topology_condition:
                group = await _extract_group(event)
                if self.soco.uid == group[0]:
                    _regroup(group)
                    _provider.topology_condition.notify_all()

        return _handle_group_event(event)

    async def wait_for_groups(self, groups: list[list[SonosPlayer]]) -> None:
        """Wait until all groups are present, or timeout."""

        def _test_groups(groups: list[list[SonosPlayer]]) -> bool:
            """Return whether all groups exist now."""
            for group in groups:
                coordinator = group[0]

                # Test that coordinator is coordinating
                current_group = coordinator.group_members
                if coordinator != current_group[0]:
                    return False

                # Test that joined members match
                if set(group[1:]) != set(current_group[1:]):
                    return False

            return True

        _provider = cast("SonosPlayerProvider", self._provider)
        try:
            async with asyncio.timeout(5):
                while not _test_groups(groups):
                    await _provider.topology_condition.wait()
        except TimeoutError:
            self.logger.warning("Timeout waiting for target groups %s", groups)

        if players := _provider.protocols:
            any_speaker = cast("SonosPlayer", players[0])
            any_speaker.soco.zone_group_state.clear_cache()

    @soco_error()
    async def _join(self, coordinator: SoCo) -> None:
        """
        Join this speaker to the group of the given coordinator.

        :param coordinator: The SoCo instance of the speaker leading the group.
        """
        await asyncio.to_thread(self.soco.join, coordinator)
        self.schedule_poll()

    @soco_error()
    async def _unjoin(self) -> None:
        """Remove this speaker from the group it is currently in."""
        await asyncio.to_thread(self.soco.unjoin)
        self.schedule_poll()

    def _extract_mac_from_player_id(self) -> str | None:
        """
        Extract MAC address from Sonos player_id.

        Sonos player_ids follow the format RINCON_XXXXXXXXXXXX01400 where
        the middle 12 hex characters represent the MAC address.

        :return: MAC address string in XX:XX:XX:XX:XX:XX format, or None if not extractable.
        """
        # Remove RINCON_ prefix if present
        player_id = self.protocol_id.removeprefix("RINCON_")

        # Remove the 01400 suffix (or similar) - should be last 5 chars
        if len(player_id) >= 17:  # 12 hex chars for MAC + 5 chars suffix
            mac_hex = player_id[:12]
        else:
            return None

        # Validate it looks like a MAC (all hex characters)
        try:
            int(mac_hex, 16)
        except ValueError:
            return None

        # Format as XX:XX:XX:XX:XX:XX
        return ":".join(mac_hex[i : i + 2].upper() for i in range(0, 12, 2))

    async def _check_availability(self) -> None:
        """Check if the player is still available."""
        # skip the ping while events or polls recently succeeded, so one slow or dropped
        # request does not mark a healthy speaker unavailable. An unavailable speaker is
        # always pinged so it recovers quickly, no matter why it went offline.
        if self._attr_available and time.monotonic() - self._last_activity < AVAILABILITY_TIMEOUT:
            return
        try:
            await asyncio.to_thread(self.ping)
            self._speaker_activity("ping")
        except SonosUpdateError:
            if not self._attr_available:
                return
            self.logger.warning(
                "No recent activity and cannot reach %s, marking unavailable",
                self.display_name,
            )
            await self.offline()

    @soco_error()
    def _poll_track_info(self) -> dict[str, Any]:
        """
        Poll the speaker for current track info.

        Add converted position values (NOT async fiendly).
        """
        track_info: dict[str, Any] = self.soco.get_current_track_info()
        track_info[DURATION_SECONDS] = _timespan_secs(track_info.get("duration"))
        track_info[POSITION_SECONDS] = _timespan_secs(track_info.get("position"))
        return track_info

    async def _offline(self) -> None:
        """Handle removal of speaker when unavailable; caller must hold the subscription lock."""
        if not self._attr_available:
            return

        if self._resub_cooldown_expires_at is None and not self.mass.closing:
            self._resub_cooldown_expires_at = time.monotonic() + RESUB_COOLDOWN_SECONDS
            self.logger.debug("Starting resubscription cooldown for %s", self.display_name)

        self._attr_available = False

        self.update_state()
        await self.unsubscribe()

    async def _subscribe_target(
        self, target: SubscriptionBase, sub_callback: Callable[[SonosEvent], None]
    ) -> None:
        """Create a Sonos subscription for given target."""

        def on_renew_failed(exception: Exception) -> None:
            """Handle a failed subscription renewal callback."""
            self.mass.create_task(self._renew_failed(exception))

        # Use events_asyncio which makes subscribe() async-awaitable
        subscription = await target.subscribe(
            auto_renew=True, requested_timeout=SUBSCRIPTION_TIMEOUT
        )
        subscription.callback = sub_callback
        subscription.auto_renew_fail = on_renew_failed
        self._subscriptions.append(subscription)

    async def _renew_failed(self, exception: Exception) -> None:
        """
        Mark the speaker as offline after a subscription renewal failure.

        This is to reset the state to allow a future clean subscription attempt.
        """
        if not self._attr_available:
            return

        self.log_subscription_result(exception, "Subscription renewal", logging.WARNING)
        await self.offline()

    def _handle_event(self, event: SonosEvent) -> None:
        """Handle SonosEvent callback."""
        service_type: str = event.service.service_type
        self._speaker_activity(f"{service_type} subscription")
        if service_type == "DeviceProperties":
            self.update_player()
            return
        if service_type == "AVTransport":
            task = self.mass.create_task(self._handle_avtransport_event(event))
            self._avtransport_tasks.add(task)
            task.add_done_callback(self._avtransport_tasks.discard)
            return
        if service_type == "RenderingControl":
            self._handle_rendering_control_event(event)
            return
        if service_type == "ZoneGroupTopology":
            self._handle_zone_group_topology_event(event)
            return

    async def _handle_avtransport_event(self, event: SonosEvent) -> None:
        """Update information about currently playing media from an event."""
        # NOTE: The new coordinator can be provided in a media update event but
        # before the ZoneGroupState updates. If this happens the playback
        # state will be incorrect and should be ignored. Switching to the
        # new coordinator will use its media. The regrouping process will
        # be completed during the next ZoneGroupState update.

        # Missing transport_state indicates a transient error
        if (new_status := event.variables.get("transport_state")) is None:
            return

        # Ignore transitions, we should get the target state soon
        if new_status == SONOS_STATE_TRANSITIONING:
            self._attr_poll_interval = TRANSITION_POLL_INTERVAL
            self._stream_position.interrupt()
            return
        self._attr_poll_interval = POLL_INTERVAL

        # the lock keeps a burst of events applied in the order they arrived
        async with self._avtransport_event_lock:
            if self._unloaded:
                return
            evars = event.variables
            new_status = _convert_state(evars["transport_state"])
            state_changed = new_status != self._attr_playback_state

            self._attr_playback_state = new_status

            track_uri = evars["enqueued_transport_uri"] or evars["current_track_uri"]
            audio_source = SoCo.music_source_from_uri(track_uri)

            # querying the speaker must not block the loop. On a radio start it only answers
            # once it has connected to the stream, which is served from this same loop
            await asyncio.to_thread(self._set_basic_track_info, update_position=state_changed)
            ct_md = evars["current_track_meta_data"]

            et_uri_md = evars["enqueued_transport_uri_meta_data"]

            channel = ""
            if audio_source == MUSIC_SRC_RADIO:
                if et_uri_md:
                    channel = et_uri_md.title

                # Extra guards for S1 compatibility
                if ct_md and hasattr(ct_md, "radio_show") and ct_md.radio_show:
                    radio_show = ct_md.radio_show.split(",")[0]
                    channel = " • ".join(filter(None, [channel, radio_show]))

                if isinstance(et_uri_md, DidlAudioBroadcast) and self._attr_current_media:
                    self._attr_current_media.title = self._attr_current_media.title or channel

            self.update_player()

    def _handle_rendering_control_event(self, event: SonosEvent) -> None:
        """Update information about currently volume settings."""
        variables = event.variables

        if "volume" in variables:
            volume = variables["volume"]
            self._attr_volume_level = int(volume["Master"])

        if mute := variables.get("mute"):
            self._attr_volume_muted = mute["Master"] == "1"

        self.update_player()

    def _handle_zone_group_topology_event(self, event: SonosEvent) -> None:
        """Handle callback for topology change event."""
        if "zone_player_uui_ds_in_group" not in event.variables:
            return
        asyncio.run_coroutine_threadsafe(self.create_update_groups_coro(event), self.mass.loop)

    def _update_attributes(self) -> None:
        """Update attributes of the MA Player from SoCo state."""
        if not self._attr_available:
            self._attr_playback_state = PlayerState.IDLE
            self._attr_group_members.clear()
            return

    def _set_basic_track_info(self, update_position: bool = False) -> None:
        """Query the speaker to update media metadata and position info."""
        try:
            track_info = self._poll_track_info()
        except SonosUpdateError as err:
            self.logger.warning("Fetching track info failed: %s", err)
            return
        uri = track_info["uri"]
        if not uri:
            # no current track means nothing is loaded, so no source is active either.
            # Stopping a line-in source empties the transport, so this is a normal path.
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
            self._attr_active_source = None
            self._attr_current_media = None
            return

        audio_source = self.soco.music_source_from_uri(uri)
        if source_id := LINEIN_SOURCE_MAPPING.get(audio_source):
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
            self._attr_current_media = None
            source = PLAYER_SOURCE_MAP[source_id]
            # the uri names the speaker whose input plays
            if source_id == SOURCE_LINEIN:
                # x-rincon-stream:<speaker id>
                device_id = uri.partition(":")[2]
                source = replace(
                    source,
                    id=f"{SOURCE_LINEIN_OF}{device_id}",
                    owner_player_id=None if device_id == self.soco.uid else device_id,
                )
            elif self.soco.uid not in uri:
                # the TV input of another speaker is no input of this one
                source = replace(source, is_input=False)
            self._attr_active_source = source.id
            source_ids = [x.id for x in self._attr_source_list]
            if source.id in source_ids:
                self._attr_source_list[source_ids.index(source.id)] = source
            else:
                self._attr_source_list.append(source)
            return

        current_media = PlayerMedia(
            uri=_stream_url(uri),
            artist=track_info.get("artist"),
            album=track_info.get("album"),
            title=track_info.get("title"),
            image_url=track_info.get("album_art"),
        )
        self._attr_current_media = current_media
        self._attr_active_source = None
        position = track_info[POSITION_SECONDS]
        if position is not None and current_media.uri == self._radio_stream_url:
            # the speaker starts its count at 0 again at every new title in the stream
            track_info[POSITION_SECONDS] = self._stream_position.count_on(
                position, is_playing=self._attr_playback_state == PlaybackState.PLAYING
            )
        self._update_media_position(track_info, force_update=update_position)

    def _update_media_position(
        self, position_info: dict[str, Any], force_update: bool = False
    ) -> None:
        """Update state when playing music tracks."""
        duration = position_info.get(DURATION_SECONDS)
        current_position = position_info.get(POSITION_SECONDS)

        if not (duration or current_position):
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
            return

        should_update = force_update
        if self._attr_current_media:
            self._attr_current_media.duration = duration

        # player started reporting position?
        if current_position is not None and self._attr_elapsed_time is None:
            should_update = True

        # position jumped?
        if current_position is not None and self._attr_elapsed_time is not None:
            if self._attr_playback_state == PlaybackState.PLAYING:
                assert self._attr_elapsed_time_last_updated is not None
                time_diff = time.time() - self._attr_elapsed_time_last_updated
            else:
                time_diff = 0

            calculated_position = self._attr_elapsed_time + time_diff

            if abs(calculated_position - current_position) > 1.5:
                should_update = True

        if current_position is None:
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
        elif should_update:
            self._attr_elapsed_time = current_position
            self._attr_elapsed_time_last_updated = time.time()

    def _speaker_activity(self, source: str) -> None:
        """Track the last activity on this speaker, set availability and resubscribe."""
        if self._unloaded:
            return
        if self._resub_cooldown_expires_at:
            if time.monotonic() < self._resub_cooldown_expires_at:
                self.logger.debug(
                    "Activity on %s from %s while in cooldown, ignoring",
                    self.display_name,
                    source,
                )
                return
            self._resub_cooldown_expires_at = None

        self.logger.log(VERBOSE_LOG_LEVEL, "Activity on %s from %s", self.display_name, source)
        self._last_activity = time.monotonic()
        was_available = self._attr_available
        self._attr_available = True
        if not was_available:
            self.update_player()
            self.mass.loop.call_soon_threadsafe(self.mass.create_task, self.subscribe())


def _convert_state(sonos_state: str | None) -> PlayerState:
    """Convert Sonos state to PlayerState."""
    if sonos_state == "PLAYING":
        return PlayerState.PLAYING
    if sonos_state == "TRANSITIONING":
        return PlayerState.PLAYING
    if sonos_state == "PAUSED_PLAYBACK":
        return PlayerState.PAUSED
    return PlayerState.IDLE


def _stream_url(uri: str) -> str:
    """Return the url the speaker fetches, also for a stream SoCo started as radio."""
    # play_uri with force_radio swaps the scheme for x-rincon-mp3radio, which the speaker
    # reports back and which the queue cannot match to its stream url
    prefix = f"{RADIO_URI_SCHEME}://"
    if not uri.startswith(prefix):
        return uri
    # a speaker can report the scheme of the url as well: x-rincon-mp3radio://http://...
    url = uri.removeprefix(prefix)
    return url if url.startswith("http://") else f"http://{url}"


def _timespan_secs(timespan: str | None) -> int | None:
    """Parse a time-span into number of seconds."""
    if timespan in ("", "NOT_IMPLEMENTED"):
        return None
    if timespan is None:
        return None
    return int(sum(60 ** x[0] * int(x[1]) for x in enumerate(reversed(timespan.split(":")))))


def _is_line_in_or_tv(source_id: str | None) -> bool:
    """Return whether a source id names the line-in or TV input of a speaker."""
    return source_id is not None and (
        source_id == SOURCE_TV or source_id.startswith(SOURCE_LINEIN_OF)
    )
