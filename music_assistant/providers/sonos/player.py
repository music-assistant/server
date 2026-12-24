"""
Sonos Player provider for Music Assistant for speakers running the S2 firmware.

Based on the aiosonos library, which leverages the new websockets API of the Sonos S2 firmware.
https://github.com/music-assistant/aiosonos

SonosPlayer: Holds the details of the (discovered) Sonosplayer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from aiohttp import ClientError
from aiosonos.api.models import (
    AudioClipStatus,
    Container,
    ContainerType,
    GroupStatus,
    MusicService,
    SonosCapability,
)
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from aiosonos.client import SonosLocalApiClient
from aiosonos.const import LOCAL_API_PORT, SonosEvent
from aiosonos.const import EventType as SonosEventType
from aiosonos.exceptions import (
    CannotConnect,
    CommandTimeout,
    ConnectionFailed,
    FailedCommand,
    NotAPlayer,
    SonosException,
)
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    ContentType,
    EventType,
    IdentifierType,
    ImageType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    RepeatMode,
)
from music_assistant_models.errors import (
    PlayerCommandFailed,
    PlayerUnavailableError,
    ResourceBusyError,
)
from music_assistant_models.media_items import MediaItemImage
from music_assistant_models.player import PlayerMedia, PlayerOptionValueType

from music_assistant.constants import (
    EXTERNAL_PAUSE_IDLE_TIMEOUT,
    MASS_LOGO_ONLINE,
    OUTPUT_PROTOCOL_NATIVE,
    VERBOSE_LOG_LEVEL,
    IcyMetadata,
    PlaybackMethod,
    PlaybackQuality,
    create_sample_rates_config_entry,
)
from music_assistant.controllers.player_queues.constants import (
    LOST_FLOW_RESTART_LIMIT,
    LOST_FLOW_RESTART_WINDOW,
)
from music_assistant.controllers.streams.constants import STREAM_HEAD_START, PacingProfile
from music_assistant.controllers.streams.hls_stream import (
    ROUND_QUERY,
    is_hls_url,
    stream_url_codec,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.player import StreamPositionCounter
from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.helpers.wake_on_lan import send_magic_packet
from music_assistant.models.player import PlayerSource
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    Delivery,
    PlayableFormat,
    PlayerProtocol,
)
from music_assistant.providers.sonos.const import (
    AMP_MODEL,
    AUDIO_IN_SERVICE,
    CONF_SHOW_DEVICE_SETTINGS,
    DEVICE_FEATURE_PORTABLE,
    DEVICE_FEATURE_WAKEABLE,
    NON_HIRES_MODELS,
    OPTION_EVENT_VARIABLES,
    OPTIONS_EVENT_READ_DELAY,
    OPTIONS_EVENTS_POLL_INTERVAL,
    OPTIONS_POLL_INTERVAL,
    PLAYBACK_STATE_MAP,
    PLAYER_SOURCE_MAP,
    PREVIOUS_ITEMS,
    RENDERING_CONTROL_SERVICE,
    SOURCE_AIRPLAY,
    SOURCE_EXTERNAL,
    SOURCE_LINE_IN,
    SOURCE_LINE_IN_OF,
    SOURCE_MUSIC_ASSISTANT,
    SOURCE_RADIO,
    SOURCE_SPOTIFY,
    SOURCE_TV,
    UNSUPPORTED_MODELS_NATIVE_ANNOUNCEMENTS,
    UPCOMING_ITEMS,
    UPNP_PORT,
)
from music_assistant.providers.sonos.helpers import get_channel_layout
from music_assistant.providers.sonos.options import (
    SONOS_OPTIONS,
    SonosDevice,
    SonosOption,
    read_player_options,
)
from music_assistant.providers.sonos.upnp import UPNP_ERRORS, ExternalTrack, SonosSpeakerUpnp

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable

    from aiosonos.api.models import (
        AudioClipStatusEvent,
        GroupCoordinatorChanged,
        PlaybackError,
        SessionError,
    )
    from aiosonos.api.models import DiscoveryInfo as SonosDiscoveryInfo
    from aiosonos.group import SonosGroup
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.models.player import Player

    from .provider import SonosPlayerProvider

SUPPORTED_FEATURES = {
    PlayerFeature.PLAY_MEDIA,
    PlayerFeature.PAUSE,
    PlayerFeature.SEEK,
    PlayerFeature.SELECT_SOURCE,
    PlayerFeature.SET_MEMBERS,
    PlayerFeature.GAPLESS_PLAYBACK,
}


class SonosRoute(Enum):
    """The way a Sonos speaker gets the media it plays."""

    # an item of the cloud queue, which the speaker reads its upcoming items from
    CLOUD_QUEUE = "cloud_queue"
    # the one stream of a queue in flow mode, as the only item of the cloud queue
    FLOW_ITEM = "flow_item"
    # a stream that is no item of our queue (a live source, or the stream of a universal group
    # the speaker is a member of), as the only item of the cloud queue
    STREAM_ITEM = "stream_item"
    # one stream over the speaker's stream url, without a cloud queue
    STREAM_URL = "stream_url"


@dataclass
class SonosQueueWindow:
    """A window of queue items as served to a Sonos speaker."""

    items: list[PlayerMedia] = field(default_factory=list)
    # the id each item is served under, in the order of items
    wire_ids: list[str] = field(default_factory=list)
    includes_beginning: bool = False
    includes_end: bool = False


# Failures remembered per speaker. One report can carry several, and the speaker resends
# the whole batch until it gives up on the item.
REPORTED_ERROR_HISTORY = 16

# the reason a speaker gives for a sync error, which it also reports for an item it plays on in
LARGE_SYNC_ERROR_REASON = "ERROR_LSE"
# The reasons a speaker gives for running out of audio, and on how many items of one playback
# session it does that before a warning names it.
RAN_DRY_REASONS = ("ERROR_BUFFERING", LARGE_SYNC_ERROR_REASON)
RAN_DRY_WARNING_AT = 3
# the reason a speaker gives for losing its connection to an item
LOST_CONNECTION_REASON = "ERROR_LOST_CONNECTION"

# seconds for a woken speaker's radio to come up, and for a queue load to start it playing
WAKE_TIMEOUT = 15
WAKE_PLAY_KICK_TIMEOUT = 2
# seconds the new coordinator of a group moved outside MA gets to report the role, and
# our queue to stop playing here
MOVED_GROUP_TIMEOUT = 5
# seconds a queue released on a session eviction still counts for a coordinator move:
# the speaker may send the eviction just before the move
EVICTED_QUEUE_GRACE = 5
# seconds a speaker gets to answer for its grouping after a group change; a healthy one
# answers within 50 ms, one that lost power never does
GROUPS_REFRESH_TIMEOUT = 2
# seconds between two reads of a speaker's grouping while a group change is waited for
GROUPS_POLL_INTERVAL = 0.25
# seconds the members of a native group get to rejoin it after AirPlay playback started on
# its coordinator: Sonos drops them from the group, and a member it moves the old group to
# goes offline for up to 11 seconds
AIRPLAY_GROUP_RESTORE_TIMEOUT = 30
# seconds past an announcement's own duration to wait for the speaker to report it done
ANNOUNCEMENT_STATUS_MARGIN = 5
# clip states after which the speaker no longer plays the clip
FINISHED_CLIP_STATES = (
    AudioClipStatus.DONE,
    AudioClipStatus.DISMISSED,
    AudioClipStatus.INTERRUPTED,
    AudioClipStatus.ERROR,
)
# playback states in which a session holds its speaker
RENDERING_STATES = (PlaybackState.PLAYING, PlaybackState.PAUSED)
SESSION_EVICTED_ERROR = "ERROR_SESSION_EVICTED"
# the error a speaker reports when it is told to play while it holds nothing to play
NO_CONTENT_ERROR = "ERROR_PLAYBACK_NO_CONTENT"
# the id of the one cloud queue item a queue in flow mode plays as: no item of the queue
FLOW_ITEM_ID = "flow"
# the id of the one cloud queue item a stream that is no item of our queue plays as
STREAM_ITEM_ID = "stream"
REPEAT_ROUND_SUFFIX = re.compile(r"~r(\d+)")


class SonosPlayer(PlayerProtocol):
    """Holds the details of the (discovered) Sonosplayer."""

    _attr_external_pause_idle_timeout = EXTERNAL_PAUSE_IDLE_TIMEOUT
    # the speaker names the service it plays itself, so its source list is trusted
    _attr_trusts_reported_source = True
    # set up in setup(), with the client
    upnp: SonosSpeakerUpnp

    def __init__(
        self,
        prov: SonosPlayerProvider,
        protocol_id: str,
        discovery_info: SonosDiscoveryInfo,
        api_port: int = LOCAL_API_PORT,
        upnp_port: int = UPNP_PORT,
    ) -> None:
        """
        Initialize the SonosPlayer.

        :param prov: The Sonos provider.
        :param protocol_id: The Sonos player ID.
        :param discovery_info: The discovery info the speaker returned.
        :param api_port: The port of the speaker's local API.
        :param upnp_port: The port of the speaker's UPnP services.
        """
        super().__init__(prov, protocol_id)
        self.discovery_info = discovery_info
        self._api_port = api_port
        self._upnp_port = upnp_port
        self.connected: bool = False
        self._listen_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        mac_address = self._extract_mac_from_player_id()
        self._wol_mac = mac_address if mac_address and is_valid_mac_address(mac_address) else None
        # a speaker on mains power can be wakeable too, but does not go to sleep
        self._sleeps = (
            self._wol_mac is not None
            and _has_device_feature(discovery_info, DEVICE_FEATURE_WAKEABLE)
            and _has_device_feature(discovery_info, DEVICE_FEATURE_PORTABLE)
        )
        # a dropped connection confirmed as sleep, as opposed to a passing blip
        self._marked_asleep = False
        # the connection followed a sleep; the speaker then restores its session paused
        self._woken_from_sleep = False
        # the MA queue the loaded cloud queue serves, the playback session of it that was
        # loaded, and the version the speaker compares against to decide whether its cached
        # copy is still valid
        self.cloud_queue_id: str | None = None
        # names what is kept for the cloud queue in the path the speaker reads it under: it goes
        # with all of that to the speaker it is handed to, and is retired when another speaker
        # loads the queue
        self.cloud_queue_path_tag: str | None = None
        # whether that queue, at its load, was a group's whose stream this speaker renders as
        # its leader
        self._renders_group_queue = False
        self._loaded_session_id: str | None = None
        # whether the speaker played since the last load: until then, its report that it has
        # nothing to play is about that load, not about a play command it was given
        self._played_since_load = True
        self.cloud_queue_version: float = time.time()
        # advanced on every play_media: item ids are served suffixed with it, so a
        # reload of the item the speaker is already playing gets a fresh identity.
        # Clock-seeded (nanoseconds), so a recreated player never reuses a
        # generation the speaker may still hold items under
        self.cloud_queue_item_generation = time.time_ns()
        # the id the window last served to the speaker named at each queue position: the
        # speaker reports that id for the position, while the audio it fetches there is
        # whatever the queue holds at that position by then
        self._window_item_ids: dict[int, str] = {}
        # the position and id of that window's last item, when it said the queue goes on: the
        # speaker reads on from there as it nears the end of that item
        self._window_open_end: tuple[int, str] | None = None
        # (position, queue item served) by the id the speaker held for that position when it
        # fetched it: kept across window rebuilds, which move the items to other positions
        self._served_bindings: dict[str, tuple[int, str]] = {}
        # (report id, whether the speaker played on, milliseconds it had played) of the failures
        # already handled, so the speaker's resends are not handled again
        self.reported_playback_errors: deque[tuple[str, bool, int]] = deque(
            maxlen=REPORTED_ERROR_HISTORY
        )
        # the playback session and the items in it the speaker ran out of audio on
        self._ran_dry: tuple[str | None, set[str]] = (None, set())
        self._announcement_media: PlayerMedia | None = None
        # what the speaker told over UPnP about a URL that something else loaded on it, the
        # playback item it was read for, and the read in flight
        self._external_track: ExternalTrack | None = None
        self._external_track_key: str | None = None
        self._reading_external_track = False
        # the queue a session eviction released, and when (time.monotonic)
        self._evicted_cloud_queue: tuple[str, float] | None = None
        # the MA queue the speaker plays as one compressed stream over its stream url (flow
        # mode, or an item without an end): no cloud queue is loaded
        self._flow_queue_id: str | None = None
        # the stream of a queue in flow mode, served as the one item of the loaded cloud queue
        self._flow_media: PlayerMedia | None = None
        # a stream that is no item of our queue, as handed over: served as the one item of the
        # loaded cloud queue, and loaded again when the speaker loses it
        self._stream_media: PlayerMedia | None = None
        # when that stream was loaded again (time.monotonic), and the load it was last done for
        self._stream_restart_times: list[float] = []
        self._stream_restarted_generation: int | None = None
        # the speaker was paused in the one stream of its cloud queue, and whether it was asked
        # to be loaded again since the speaker played again by itself
        self._flow_paused = False
        self._flow_resume_asked = False
        # the playback session our queue, live source or group stream was loaded into
        self._queue_session_id: str | None = None
        # the live source or stream of a universal group that load plays, as handed over
        self._loaded_stream: PlayerMedia | None = None
        # runs while a stream without an end plays from the stream url
        self._stream_position = StreamPositionCounter()
        # hand-overs of a group the speakers moved outside MA, one per move
        self._hand_over_tasks: set[asyncio.Task[None]] = set()
        # this speaker leaves the group it leads while that group plays on, led by one of its
        # members: Music Assistant hands the queue of that group over itself
        self._stepping_out = False
        # the member the speaker names as the coordinator of the group it leaves, once it does
        self._moved_to: asyncio.Future[str] | None = None
        # the item this speaker took over from the leader of its group while it played
        self._taken_over_item_id: str | None = None
        # the members the running AirPlay group restore still has to bring back
        self._airplay_rejoin_members: set[str] = set()
        # the AirPlay session on the speaker is Music Assistant's own; the speaker keeps
        # reporting it, paused, for a while after Music Assistant stopped streaming
        self._own_airplay_session = False
        # the other speakers of this speaker's set, as last reported to the players controller
        self._reported_bonded_ids: set[str] = set()
        # whether something is connected to the line-in, None until the speaker reported it
        self._line_in_connected: bool | None = None

    @property
    def source_list(self) -> list[PlayerSource]:
        """
        Return this player's sources, with the line-in of the speakers of its household.

        A service we did not map is listed only while it plays, and so is the line-in of
        another speaker that has nothing connected to it.
        """
        # the entry of such a service can outlive the source it stands for: once a paused
        # session is given up on, the speaker keeps reporting it and rebuilds the entry
        return [
            *(
                x
                for x in self._attr_source_list
                if x.id in PLAYER_SOURCE_MAP or x.id == self._attr_active_source
            ),
            *self._household_line_ins(),
        ]

    @property
    def announcement_features(self) -> set[AnnouncementFeature]:
        """Return SUPPORTS_VOLUME and COORDINATES_START: clips honour the level and start in step."""
        return {AnnouncementFeature.SUPPORTS_VOLUME, AnnouncementFeature.COORDINATES_START}

    @property
    def fetches_files(self) -> bool:
        """Return True: a speaker pauses, resumes and seeks by asking for a part of a track."""
        return True

    @property
    def can_seek_in_file(self) -> bool:
        """Return whether the speaker reports it can seek in the item it plays now."""
        if not self.connected or (group := self.client.player.group) is None:
            return False
        return bool(group.playback_actions.raw_data.get("canSeek", False))

    @property
    def default_icy_metadata(self) -> IcyMetadata:
        """Return basic: a speaker shows the titles in a stream it plays from its stream url."""
        return IcyMetadata.BASIC

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return lossless compressed: FLAC, which a speaker gets as an HLS stream."""
        return PlaybackQuality.LOSSLESS_COMPRESSED

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: a speaker moves on by itself."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs a speaker plays, with the sample rates and bit depths of each."""
        hi_res = self._attr_device_info.model not in NON_HIRES_MODELS
        sample_rates = (44100, 48000)
        return [
            # a speaker hands on only 16 bits of a WAV to its stereo partner and group members
            PlayableFormat(ContentType.WAV, sample_rates, (16,)),
            # FLAC has no size before it is encoded: a track goes out as an HLS stream, which
            # the speaker pauses, resumes and seeks in as in a file
            PlayableFormat(
                ContentType.FLAC, sample_rates, (16, 24) if hi_res else (16,), (Delivery.HLS,)
            ),
            PlayableFormat(ContentType.MP3, sample_rates, (16,)),
        ]

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return WAV, FLAC and MP3: FLAC goes out as a live HLS stream, seconds behind the source."""
        return {
            PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
            PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
            PlaybackQuality.COMPRESSED: ContentType.MP3,
        }

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level, which plays a live source with the shortest delay."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    def live_stream_head_start(self, codec: ContentType) -> float:
        """Return a second in a lossless codec: the speaker gives up on a stream without one."""
        return STREAM_HEAD_START[PacingProfile.LOW_LATENCY] if codec.is_lossless() else 0

    @property
    def can_hand_over_session(self) -> bool:
        """Return whether the sync group this speaker leads plays on when the speaker leaves it."""
        if (
            not self.connected
            or not self._renders_group_queue
            or not self.client.player.is_coordinator
        ):
            return False
        # the member that takes the group over asks for the rest of the track it plays,
        # which only a track that is served in parts answers
        return self._plays_item_in_parts(self.group_controller)

    @property
    def hands_over_own_queue(self) -> bool:
        """Return whether its player's own queue plays on when the speaker leaves its group."""
        if not self.connected or not self.client.player.is_coordinator:
            return False
        # Sonos picks the member that leads on, which can be any of them
        return self._own_queue_plays_on(self.cloud_queue_id, self._other_group_members())

    @property
    def stops_on_pause(self) -> bool:
        """Return whether a pause would stop the speaker, which can not resume what it plays."""
        if not self.connected or self.client.player.is_passive:
            return False
        if (group := self.client.player.group) is None:
            return False
        active_source = self.player.active_source if self.player is not None else None
        if (
            active_source
            and self.mass.player_queues.get(self.mass.player_queues.queue_id_for(active_source))
            and not self._pauses_in_place(group)
        ):
            # Sonos resumes a paused track by asking for the rest of it, which only a track
            # served in parts or an HLS stream that waits for it answers: any other queue
            # item starts over and is skipped, so we stop the player instead.
            # https://github.com/music-assistant/support/issues/3758
            return True
        return not group.playback_actions.can_pause

    @property
    def group_controller(self) -> SonosGroup:
        """Get the group controller, raising if unavailable."""
        if self.client.player.group is None:
            msg = "Group controller unavailable"
            raise RuntimeError(msg)
        return self.client.player.group

    @property
    def synced_to(self) -> str | None:
        """
        Return the protocol id of the speaker this speaker is synced to (sync leader).

        If this player is not synced to another player (or is the sync leader itself),
        this should return None.
        If it is part of a (permanent) group, this should also return None.
        """
        if self.client.player.is_coordinator:
            return None
        if self.client.player.group:
            return self.client.player.group.coordinator_id
        return None

    async def setup(self) -> None:
        """Handle setup of the player."""
        assert self.device_info.ip_address is not None  # for type checking
        # connect the player first so we can fail early
        self.client = SonosLocalApiClient(
            self.device_info.ip_address, self.mass.http_session_no_ssl, self._api_port
        )
        provider = cast("SonosPlayerProvider", self._provider)
        self.upnp = SonosSpeakerUpnp(
            provider.upnp, self.device_info.ip_address, self._upnp_port, self.logger
        )
        await self._connect(False)

        # collect supported features
        _supported_features = SUPPORTED_FEATURES.copy()
        if (
            SonosCapability.AUDIO_CLIP in self.discovery_info["device"]["capabilities"]
            and self.discovery_info["device"]["modelDisplayName"]
            not in UNSUPPORTED_MODELS_NATIVE_ANNOUNCEMENTS
        ):
            _supported_features.add(PlayerFeature.PLAY_ANNOUNCEMENT)
        if not self.client.player.has_fixed_volume:
            _supported_features.add(PlayerFeature.VOLUME_SET)
            _supported_features.add(PlayerFeature.VOLUME_MUTE)
        _supported_features.add(PlayerFeature.NEXT_PREVIOUS)
        _supported_features.add(PlayerFeature.ENQUEUE)
        _supported_features.add(PlayerFeature.OPTIONS)
        # the speaker sends no event when its settings change; the first poll reads them
        self._attr_needs_poll = True
        if self._sleeps:
            _supported_features.add(PlayerFeature.POWER)
            self._attr_powered = True
        self._attr_supported_features = _supported_features

        self._attr_name = (
            self.discovery_info["device"]["name"]
            or self.discovery_info["device"]["modelDisplayName"]
        )
        self._attr_device_info.model = self.discovery_info["device"]["modelDisplayName"]
        self._attr_device_info.manufacturer = self._provider.manifest.name
        self._attr_can_group_with = {self._provider.instance_id}

        # Add identifiers for matching with other protocols (like AirPlay, DLNA)
        # The protocol_id is the Sonos UUID (e.g., RINCON_xxxxxxxxxxxx)
        self._attr_device_info.add_identifier(IdentifierType.UUID, self.protocol_id)
        # Extract MAC address from Sonos player_id (RINCON_XXXXXXXXXXXX01400)
        # The middle part contains the MAC address (last 6 bytes in hex)
        mac_address = self._extract_mac_from_player_id()
        # Only add MAC address if it's valid (not 00:00:00:00:00:00)
        if mac_address and is_valid_mac_address(mac_address):
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)

        if SonosCapability.HT_PLAYBACK in self.discovery_info["device"]["capabilities"]:
            self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_TV])
        if SonosCapability.AIRPLAY in self.discovery_info["device"]["capabilities"]:
            self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_AIRPLAY])

        self.update_attributes()
        await self.mass.players.register(self)
        if self.provider.get_protocol(self.protocol_id) is not self:
            # the attach skipped it (e.g. a disabled player or during a teardown):
            # release the connection setup opened, as only an attached protocol
            # gets detached
            await self.on_detach()

    async def on_attach(self, player: Player) -> None:
        """Handle logic when the protocol is attached to its player."""
        # register callback for state changed
        self._on_detach_callbacks.append(
            self.client.subscribe(
                self.on_player_event,
                (
                    SonosEventType.GROUP_ADDED,
                    SonosEventType.GROUP_UPDATED,
                    SonosEventType.PLAYER_UPDATED,
                ),
            )
        )
        self._on_detach_callbacks.append(
            self.client.subscribe(self._on_playback_error, SonosEventType.PLAYBACK_ERROR)
        )
        self._on_detach_callbacks.append(
            self.client.subscribe(
                self._on_group_coordinator_changed, SonosEventType.GROUP_COORDINATOR_CHANGED
            )
        )
        self._on_detach_callbacks.append(
            self.client.subscribe(self._on_session_error, SonosEventType.SESSION_ERROR)
        )
        if not self.connected and not self._marked_asleep:
            # the object attaches again after a detach closed its connection
            self.reconnect()
        self._report_bonded_speakers()

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the player."""
        # Sonos takes 44.1/48 kHz; NON_HIRES_MODELS are not verified for 24 bit, so 16 bit.
        # The defaults cover that full hardware range, so the output format only narrows
        # when the user selects fewer rates.
        hi_res = self._attr_device_info.model not in NON_HIRES_MODELS
        return [
            create_sample_rates_config_entry(
                supported_sample_rates=[44100, 48000],
                supported_bit_depths=[16, 24] if hi_res else [16],
                safe_max_sample_rate=48000,
                safe_max_bit_depth=24 if hi_res else 16,
            ),
            ConfigEntry(
                key=CONF_SHOW_DEVICE_SETTINGS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
            ),
        ]

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await super().on_detach()
        # an offline or sleeping speaker would hold up the detach until the request times out;
        # its subscription runs out on the speaker itself
        if self.connected:
            await self.upnp.unfollow()
        for task_id in (
            f"sonos_reconnect_{self.protocol_id}",
            f"restore_airplay_group_{self.protocol_id}",
            f"sonos_options_{self.protocol_id}",
        ):
            # a timer that already fired lives on as a task under the same id,
            # so both are needed to cover the pending and the running case
            self.mass.cancel_timer(task_id)
            self.mass.cancel_task(task_id)
        for task in list(self._hand_over_tasks):
            task.cancel()
        try:
            await self._disconnect()
        except Exception:
            self.logger.exception("Error disconnecting from Sonos player %s", self.name)

    async def power(self, powered: bool) -> None:
        """
        Handle POWER command on the player.

        Powering on wakes a sleeping speaker with a Wake-on-LAN packet and waits for it to
        reconnect. Powering off only updates local state: Sonos has no remote sleep command,
        the speaker sleeps on its own idle timer.

        :param powered: bool if player should be powered on or off.
        """
        if powered and not self.connected:
            await self._wake()
            self._woken_from_sleep = True
        self._attr_powered = powered
        self.update_state()

    async def on_mdns_goodbye(self) -> None:
        """Treat the speaker withdrawing its mDNS announcement as it going to sleep."""
        if not self._sleeps_as_power_off or not self.connected:
            return
        await self._disconnect()
        self._mark_asleep()
        self.update_state()

    async def on_power_cut(self) -> None:
        """Let go of the speaker, whose power was cut: it reads unavailable and is not tried."""
        if self.player is None:
            return
        task_id = f"sonos_reconnect_{self.protocol_id}"
        # a timer that already fired lives on as a task under the same id
        self.mass.cancel_timer(task_id)
        self.mass.cancel_task(task_id)
        try:
            await self._disconnect()
        finally:
            # also when the close was ended before the speaker answered it. Not once it is
            # detached, which lets go of the connection itself, nor when the speaker was
            # connected to anew meanwhile
            if self.player is not None and not self.connected:
                self._attr_available = False
                self.update_state()

    async def on_power_restored(self) -> None:
        """Connect to the speaker anew, now that its power is back and it has started up."""
        if self.player is None:
            return
        listener = self._listen_task
        not_a_player = False
        try:
            # from what a power cut leaves: a connection to the speaker as it was answers
            # nothing, and a reconnect that still runs may hang on it
            await self.on_power_cut()
            if listener is not None:
                # ended before the new connection is made, which its cleanup would take
                # for its own
                await asyncio.wait([listener])
            # a connect to a speaker that is not up hangs on its stale ARP entry, so probe first
            if await self._is_reachable() and self.player is not None:
                with contextlib.suppress(ConnectionFailed, CannotConnect, ClientError):
                    await self._connect()
        except NotAPlayer:
            # part of another player's set: connecting again fails the same way
            not_a_player = True
        finally:
            if self.player is not None and not self.connected and not not_a_player:
                # not up yet, or the wait for it was ended before it answered
                self.reconnect(5)
        if not self.connected:
            return
        if self.player is None:
            # detached while it connected: nothing else lets go of this connection
            await self._disconnect()  # type: ignore[unreachable]
            return
        self.on_player_event(None)

    async def volume_set(self, volume_level: int) -> None:
        """
        Handle VOLUME_SET command on the player.

        Will only be called if the PlayerFeature.VOLUME_SET is supported.

        :param volume_level: volume level (0..100) to set on the player.
        """
        await self.client.player.set_volume(volume_level)

    async def volume_mute(self, muted: bool) -> None:
        """
        Handle VOLUME MUTE command on the player.

        Will only be called if the PlayerFeature.VOLUME_MUTE is supported.

        :param muted: bool if player should be muted.
        """
        await self.client.player.set_volume(muted=muted)

    async def set_option(self, option_key: str, option_value: PlayerOptionValueType) -> None:
        """
        Handle SET_OPTION command on the player.

        :param option_key: The key of the PlayerOption.
        :param option_value: The new value of the PlayerOption.
        """
        option = next((x for x in SONOS_OPTIONS if x.key == option_key), None)
        if option is None or option.write is None:
            msg = f"Option {option_key} can not be set on {self.display_name}"
            raise PlayerCommandFailed(
                msg,
                translation_key="option_not_settable",
                translation_owner=self.translation_owner,
                translation_args=[option_key, self.display_name],
            )
        try:
            await option.write(self._options_device, option_value)
        except (SonosException, *UPNP_ERRORS) as err:
            msg = f"Failed to set option {option_key} on {self.display_name}: {err}"
            raise PlayerCommandFailed(
                msg,
                translation_key="option_set_failed",
                translation_owner=self.translation_owner,
                translation_args=[option_key, self.display_name],
            ) from err
        await self._update_options()

    @property
    def poll_interval(self) -> int:
        """Return the poll interval of the player options."""
        if self.upnp.follows and not any(option.polled for option in self._offered_options):
            return OPTIONS_EVENTS_POLL_INTERVAL
        return OPTIONS_POLL_INTERVAL

    async def poll(self) -> None:
        """Follow (renew) the speaker's events, and poll the options they do not cover."""
        if not self.connected:
            return
        await self.upnp.follow(self._on_upnp_change, self._event_services)
        if not self.upnp.follows:
            await self._update_options()
        elif polled := [option for option in self._offered_options if option.polled]:
            await self._update_options(polled)

    async def on_config_updated(self) -> None:
        """Handle a (changed) player config: the device settings may be offered or not."""
        if self.connected:
            self._schedule_options_read()

    async def play(self) -> None:
        """Handle PLAY command on the player."""
        if self.client.player.is_passive:
            self.logger.debug("Ignore PLAY command: Player is synced to another player.")
            return
        try:
            await self.group_controller.play()
        except FailedCommand as err:
            if self._attr_active_source is None or "groupCoordinatorChanged" in str(err):
                # only a source Sonos loaded itself can go away like this, and a coordinator
                # change is a race condition rather than a source that disappeared
                raise
            # the loaded source refused to resume, so it is not merely paused after all
            self.logger.debug(
                "Source %s on Sonos player %s can not be resumed: %s",
                self._attr_active_source,
                self.protocol_id,
                err,
            )
            if self.player is not None:
                self.player.mark_external_source_ended()
            self.update_state()

    async def stop(self) -> None:
        """Handle STOP command on the player."""
        if self.player is not None:
            self.player.mark_stop_called()
        if self.client.player.is_passive:
            self.logger.debug("Ignore STOP command: Player is synced to another player.")
            return
        await self.group_controller.stop()
        self._forget_queue()
        self._announcement_media = None
        if self._attr_playback_state == PlaybackState.PAUSED:
            # a paused speaker has no change of state to report for the stop
            self.update_attributes()
        self.update_state()

    async def pause(self) -> None:
        """
        Handle PAUSE command on the player.

        Will only be called if the player reports PlayerFeature.PAUSE is supported.
        """
        if self.client.player.is_passive:
            self.logger.debug("Ignore PAUSE command: Player is synced to another player.")
            return
        if self.stops_on_pause:
            await self.stop()
            return
        await self.group_controller.pause()

    async def next_track(self) -> None:
        """
        Handle NEXT_TRACK command on the player.

        Will only be called if the player reports PlayerFeature.NEXT_PREVIOUS
        is supported and the player is not currently playing a MA queue.
        """
        if not self.group_controller.playback_actions.can_skip:
            # the button stays while either direction works; the speaker refuses this one
            self.logger.debug("%s offers no next track, not skipping", self.display_name)
            return
        await self.group_controller.skip_to_next_track()

    async def previous_track(self) -> None:
        """
        Handle PREVIOUS_TRACK command on the player.

        Will only be called if the player reports PlayerFeature.NEXT_PREVIOUS
        is supported and the player is not currently playing a MA queue.
        """
        if not self.group_controller.playback_actions.can_skip_to_previous:
            # the button stays while either direction works; the speaker refuses this one
            self.logger.debug("%s offers no previous track, not skipping", self.display_name)
            return
        await self.group_controller.skip_to_previous_track()

    async def seek(self, position: int) -> None:
        """
        Handle SEEK command on the player.

        Seek to a specific position in the current track.
        Will only be called if the player reports PlayerFeature.SEEK is
        supported and the player is NOT currently playing a MA queue, or
        when it reports `can_seek_in_file` for the queue item it plays as a file.

        :param position: The position to seek to, in seconds.
        """
        # sonos expects milliseconds
        await self.group_controller.seek(position * 1000)

    async def set_shuffle(self, shuffle_enabled: bool) -> None:
        """
        Handle SET SHUFFLE command on the player.

        Will only be called if the player's currently active source declares
        ``can_shuffle``.

        :param shuffle_enabled: Whether the source should play its content shuffled.
        """
        await self.group_controller.set_play_modes(shuffle=shuffle_enabled)

    async def set_repeat(self, repeat_mode: RepeatMode) -> None:
        """
        Handle SET REPEAT command on the player.

        Will only be called if the player's currently active source declares
        ``can_repeat``.

        :param repeat_mode: The repeat mode the source should apply.
        """
        await self.group_controller.set_play_modes(
            repeat=repeat_mode == RepeatMode.ALL,
            repeat_one=repeat_mode == RepeatMode.ONE,
        )

    @contextlib.asynccontextmanager
    async def prepare_play_media(self) -> AsyncIterator[None]:
        """Keep the native group members of this speaker grouped across a start over AirPlay."""
        members: set[str] = set()
        leave_session = False
        to_remove: set[str] = set()
        airplay = self._airplay_output()
        if airplay is not None and self.connected and self.client.player.is_coordinator:
            native_members = set(self.client.player.group_members) - {self.protocol_id}
            # members a running restore still has to bring back belong to the group as well;
            # this start takes them over, and a removal on purpose meanwhile drops them here
            members = native_members | self._airplay_rejoin_members
            self.mass.cancel_task(f"restore_airplay_group_{self.protocol_id}")
            self._airplay_rejoin_members = members
            # A new AirPlay session makes Sonos drop the coordinator's native members, and move
            # a live group to one of them, which then hangs or restarts. So our session is left
            # first, and the members are taken out to rejoin once AirPlay plays. A derived
            # transport starts AirPlay only after this start returned: its members stay in until
            # Sonos drops them. A session that already renders keeps its members.
            if native_members and airplay.playback_state not in RENDERING_STATES:
                leave_session = True
                if self.player is not None and (
                    self.player.active_output_protocol == airplay.protocol_id
                ):
                    to_remove = native_members
        try:
            if leave_session:
                await self._leave_native_session()
            if to_remove:
                await self._remove_native_members(to_remove)
            yield
        finally:
            if members:
                self._start_airplay_group_restore(members)

    async def play_media(  # noqa: PLR0915
        self,
        media: PlayerMedia,
    ) -> None:
        """
        Handle PLAY MEDIA command on given player.

        This is called by the Player controller to start playing Media on the player,
        which can be a MA queue item/stream or a native source.
        The provider's own implementation should work out how to handle this request.

        :param media: Details of the item that needs to be played on the player.
        """
        woken = self._woken_from_sleep
        self._woken_from_sleep = False
        if self.client.player.is_passive:
            # this should be already handled by the player manager, but just in case...
            msg = (
                f"Player {self.display_name} can not "
                "accept play_media command, it is synced to another player."
            )
            raise PlayerCommandFailed(
                msg,
                translation_key="player_synced_cannot_play",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            )
        self._evicted_cloud_queue = None
        self._played_since_load = False
        # what is playing stays described until its replacement is loaded below: there are
        # awaits in between, and an empty window served in that gap stops the current queue
        self._announcement_media = None
        self.cloud_queue_item_generation += 1
        self._taken_over_item_id = None
        self.bump_cloud_queue_version()
        # a new load serves fresh positions; what the old one fetched says nothing about it
        self._served_bindings.clear()
        self._stream_position.stop()
        if (reported := self._attr_current_media) is not None and reported.queue_item_id:
            # the item reported last belongs to the replaced load: until the speaker reports
            # on this one, it would move the queue back to the item that played before
            self._attr_current_media = replace(reported, queue_item_id=None)

        if media.media_type == MediaType.ANNOUNCEMENT:
            # We cannot use play_stream_url for announcements because Sonos treats those
            # as duration less radio streams and will retry/loop them.
            media.duration = await self.mass.streams.get_announcement_duration(media)
            media.queue_item_id = "announcement"
            self._announcement_media = media
            cloud_queue_url = f"{self.mass.streams.base_url}/sonos_queue/{self.protocol_id}/v2.3/"
            try:
                await self.group_controller.play_cloud_queue(
                    cloud_queue_url,
                    item_id=self.wire_item_id(media.queue_item_id),
                )
            except Exception:
                # the speaker never got the queue, so describing one is worse than
                # admitting there is none
                self._announcement_media = None
                raise
            return

        if (route := await self._route(media)) is SonosRoute.STREAM_ITEM:
            await self._play_stream_item(media, woken)
            return
        if media.source_id and route is not SonosRoute.STREAM_URL:
            # Regular Queue item playback
            # create a sonos cloud queue and load it, into the session already playing if any
            previous_queue_id = self._playing_queue_id()
            self._queue_session_id = None
            self._flow_queue_id = None
            self._stream_media = None
            self._loaded_stream = None
            self.cloud_queue_id = media.source_id
            self._retire_other_holders(media.source_id)
            self._renders_group_queue = self._leads_group_queue(media.source_id)
            if self.cloud_queue_path_tag is None:
                self.cloud_queue_path_tag = secrets.token_hex(4)
            self._flow_media = (
                await self._flow_item_media(media) if route is SonosRoute.FLOW_ITEM else None
            )
            self._flow_paused = self._flow_resume_asked = False
            loaded_item_id = (self._flow_media or media).queue_item_id

            def _load_starts(_sonos_session_id: str) -> None:
                self._loaded_session_id = media.queue_session_id

            cloud_queue_url = (
                f"{self.mass.streams.base_url}/sonos_queue/{media.source_id}"
                f"/{self.cloud_queue_path_tag}/v2.3/"
            )
            try:
                await self.group_controller.play_cloud_queue(
                    cloud_queue_url,
                    item_id=self.wire_item_id(loaded_item_id),
                    on_session=_load_starts,
                )
            except (Exception, asyncio.CancelledError) as err:
                self._settle_failed_load(err, media.source_id, previous_queue_id)
                raise
            if not self._bind_loaded_session(media.source_id):
                return
            # only now that the speaker accepted the load: it keeps playing the old
            # audio until the cutover, but it will not act on the load while its
            # current stream connection is still open, and a response blocked in a
            # write never notices on its own that its session is gone
            if media.source_id and media.queue_session_id:
                self.mass.streams.close_superseded_streams(media.source_id, media.queue_session_id)
            if woken:
                await self._ensure_playing_after_wake()
            return

        await self._play_stream(media)

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT SOURCE command on the player.

        Will only be called if the PlayerFeature.SELECT_SOURCE is supported.

        :param source: The source(id) to select, as defined in the source_list.
        """
        # whatever the source turns out to be, it is not our queue any more
        self._forget_queue()
        self._announcement_media = None
        if device_id := _line_in_device_id(source):
            # the speaker's own line-in is the one it loads by default
            await self.group_controller.load_line_in(
                device_id=None if device_id == self.protocol_id else device_id,
                play_on_completion=True,
            )
        elif source == SOURCE_TV:
            await self.client.player.load_home_theater_playback()
        else:
            # unsupported source - try to clear the queue/player
            await self.stop()

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """
        Handle enqueuing of the next (queue) item on the player.

        Called when player reports it started buffering a queue item
        and when the queue items updated.

        A PlayerProvider implementation is in itself responsible for handling this
        so that the queue items keep playing until its empty or the player stopped.

        Will only be called if the player reports PlayerFeature.ENQUEUE is
        supported and the player is currently playing a MA queue.

        This will NOT be called if the end of the queue is reached (and repeat disabled).
        This will NOT be called if the player is using flow mode to playback the queue.

         :param media: Details of the item that needs to be enqueued on the player.
        """
        if self._flow_queue_id or self._flow_media is not None:
            # the speaker plays one stream and holds no cloud queue to read a next item from
            return
        if self._stepping_out:
            # the cloud queue went to the speaker that leads the group now
            return
        if not media.source_id or media.source_id != self.cloud_queue_id:
            # the path the speaker reads names the queue it loaded, which only a load changes
            self.logger.debug(
                "Not enqueuing on %s: it holds no cloud queue of queue %s",
                self.display_name,
                media.source_id,
            )
            return
        self._loaded_session_id = media.queue_session_id
        await self.refresh_cloud_queue()

    def wire_item_id(self, queue_item_id: str | None, generation: int | None = None) -> str | None:
        """
        Return the id a queue item is served under in the speaker's cloud queue.

        :param queue_item_id: The MA queue item id, passed through when empty.
        :param generation: The load generation to serve under, for a response that
            must stay on the generation it started with; the current one otherwise.
        """
        # The speaker caches the track it loaded per item id: reloading the item it
        # is already playing under the same id (a seek within the track) leaves it
        # waiting out its stale stream for seconds before it fetches the new one.
        # A generation suffix makes every reload cut over like a track change.
        if not queue_item_id:
            return queue_item_id
        if generation is None:
            generation = self.cloud_queue_item_generation
        return f"{queue_item_id}@{generation}"

    @staticmethod
    def bare_item_id(item_id: str) -> str:
        """
        Return the MA queue item id behind an id the speaker echoes back.

        :param item_id: The id as served to the speaker, tolerating unsuffixed ids.
        """
        return item_id.rsplit("@", 1)[0]

    def from_current_load(self, wire_item_id: str) -> bool:
        """
        Return whether an id the speaker reports belongs to the current load of the queue.

        A report from before a same-track reload carries the generation of the load the
        reload replaced; a bare id without a generation is accepted.

        :param wire_item_id: The id as the speaker reports it.
        """
        if "@" not in wire_item_id:
            return True
        generation = wire_item_id.split("@", 1)[1].split("~", 1)[0]
        return generation == str(self.cloud_queue_item_generation)

    def served_item_id(self, wire_item_id: str) -> str:
        """
        Return the queue item whose audio the speaker plays under an id it reports.

        The speaker names the item it cached for a queue position, while the audio it
        fetched for that position is whatever the queue held there at the time; the two
        differ after a queue edit the speaker has not re-read yet.

        :param wire_item_id: The id as the speaker reports it.
        """
        binding = self._served_bindings.get(wire_item_id)
        return binding[1] if binding else self.bare_item_id(wire_item_id)

    def reports_current_item(self, wire_item_id: str) -> bool:
        """
        Return whether an id the speaker reports is the item it plays now, from the current load.

        :param wire_item_id: The id as the speaker reports it.
        """
        return (
            self.current_media is not None
            and self.from_current_load(wire_item_id)
            and self.served_item_id(wire_item_id) == self.current_media.queue_item_id
        )

    @property
    def reports_own_play_time(self) -> bool:
        """
        Return whether the speaker reports the time it played itself as its position in an item.

        A speaker that took a playing group over does so until the queue is loaded on it
        anew: where it is in an item is in its playback status.
        """
        return self._taken_over_item_id is not None

    def is_served_in_parts(self, queue_item_id: str | None) -> bool:
        """
        Return whether an item of the loaded cloud queue is served to the speaker in parts.

        That is as a file or as an HLS stream with its length: the speaker pauses, resumes and
        seeks in such an item by itself.

        :param queue_item_id: The MA queue item id.
        """
        if not queue_item_id or not (queue_id := self.cloud_queue_id):
            return False
        if (queue_item := self.mass.player_queues.get_item(queue_id, queue_item_id)) is None:
            return False
        return self.mass.streams.serves_in_parts(self, queue_item)

    def on_queue_position_served(self, queue_index: int, queue_item_id: str) -> None:
        """
        Bind the audio served for a queue position to the id the speaker holds for it.

        An item the speaker asks for again while it is paused in it is loaded again where
        the speaker paused it.

        :param queue_index: The queue position the speaker fetched.
        :param queue_item_id: The queue item whose audio went out for that position.
        """
        served_before = (queue_index, queue_item_id) in self._served_bindings.values()
        # a position outside the window last served is one the speaker learnt of some other
        # way (a load that named its first item): it holds the served item's own id there
        held_id = (
            self._window_item_ids.get(queue_index)
            or self.wire_item_id(queue_item_id)
            or queue_item_id
        )
        self._served_bindings[held_id] = (queue_index, queue_item_id)
        if served_before:
            self._resume_item_asked_again(queue_item_id)

    def lost_connection_to_item_in_parts(self, reason: object, wire_item_id: str) -> bool:
        """
        Return whether the speaker reported losing its connection to an item served in parts.

        It asks for the rest of such an item again by itself. An MP3 file that ends short of its
        declared size, as one does whose end goes into a crossfade, gets this report too while
        it plays to its end.

        :param reason: The reason the speaker gave for the failure.
        :param wire_item_id: The failed item's id as the speaker reports it.
        """
        return reason == LOST_CONNECTION_REASON and self.is_served_in_parts(
            self.served_item_id(wire_item_id)
        )

    def note_failure(self, reason: object, wire_item_id: str, played_on: bool = False) -> None:
        """
        Warn once per playback session about a speaker that keeps running out of audio.

        :param reason: The reason the speaker gave for a failure.
        :param wire_item_id: The failed item's id as the speaker reports it.
        :param played_on: Whether the speaker played on in the item after the failure. A sync
            error it played on after does not count.
        """
        if reason not in RAN_DRY_REASONS or (played_on and reason == LARGE_SYNC_ERROR_REASON):
            return
        if self._ran_dry[0] != self._loaded_session_id:
            self._ran_dry = (self._loaded_session_id, set())
        ran_dry_on = self._ran_dry[1]
        if wire_item_id in ran_dry_on:
            # the speaker reports a failure in an update and again in its final report
            return
        ran_dry_on.add(wire_item_id)
        if len(ran_dry_on) == RAN_DRY_WARNING_AT:
            self.logger.warning(
                "%s keeps running out of audio: a lower playback quality needs less of its "
                "network connection",
                self.display_name,
            )

    def release_failed_item(self, wire_item_id: str, playing_on: bool = False) -> None:
        """
        Hand the source of a queue item the speaker failed to play over to the next track.

        A queue in flow mode has no next track on the speaker: its stream restarts instead.
        Nothing is released while the speaker plays on in the item, or while the queue restarts
        the load the item is from. A stream that is no item of our queue is loaded again once
        the speaker gave up on it.

        :param wire_item_id: The failed item's id as the speaker reports it.
        :param playing_on: Whether the speaker plays on in the item, as it does after a failure
            it reports in an update.
        """
        if self._plays_stream_item_as(wire_item_id):
            if not playing_on and self.from_current_load(wire_item_id):
                self._restart_stream_item()
            return
        if not (queue_id := self.cloud_queue_id):
            return
        # only the current load's wire id (or a legacy bare id) names the source the item
        # holds now: a report from before a same-track reload is about the load that the
        # reload replaced, and must not take the fresh source down with it
        if not self.from_current_load(wire_item_id):
            self.logger.debug(
                "Ignoring the failure of %s: the item has been reloaded since", wire_item_id
            )
            return
        if self._plays_flow_item_as(wire_item_id):
            # a speaker that fails on the stream stops, as on its own play after a pause
            self._restart_flow_stream()
            return
        if playing_on:
            # its source still fills what the speaker plays: a final report follows once the
            # speaker gave up on the item
            return
        queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
        if (
            queue_data is not None
            and self._loaded_session_id is not None
            and queue_data.flow_restarted_session_id == self._loaded_session_id
        ):
            # a lost radio or live stream that the queue restarts: what its source holds now
            # may be the restart's own
            return
        # the speaker moves on to the next track by itself, while the failed track's
        # source may still be filling its buffer and holding the stream slot that
        # next track needs on a music service that allows a single stream
        self.mass.create_task(
            self.mass.player_queues.release_failed_item_source(
                queue_id, self.served_item_id(wire_item_id)
            ),
            task_name=f"sonos_release_failed_item_{self.protocol_id}",
        )

    @property
    def plays_flow_item(self) -> bool:
        """Return whether the loaded cloud queue is the one stream of a queue in flow mode."""
        return self._flow_media is not None

    def on_cloud_queue_read(self, reason: str | None, wire_item_id: str | None) -> None:
        """
        Act on why the speaker reads its cloud queue, for a stream without an end that it plays.

        :param reason: The reason the speaker gives for the request.
        :param wire_item_id: The item it asks about, as the speaker reports it.
        """
        if not wire_item_id or not self.from_current_load(wire_item_id):
            return
        if self._plays_stream_item_as(wire_item_id):
            # the stream ended, was cut or stalled, and the speaker does not ask for it again;
            # a skip at the speaker has no other item to go to and is left without effect
            if reason == "queueCompleted":
                self._restart_stream_item()
            return
        if not (queue_id := self.cloud_queue_id):
            return
        if not self._plays_flow_item_as(wire_item_id):
            if reason == "queueCompleted":
                self._restart_endless_item(queue_id, self.served_item_id(wire_item_id))
            return
        if reason == "queueCompleted":
            # the stream ended, was cut or stalled, and the speaker does not ask for it
            # again: it pauses once it played what it holds
            self._restart_flow_stream()
        elif reason in ("skipNext", "skipPrev"):
            # the speaker finds no other item to skip to: the queue takes the step
            queues = self.mass.player_queues
            step = queues.next if reason == "skipNext" else queues.previous
            self.mass.create_task(
                step(queue_id), task_id=f"sonos_flow_item_skip_{self.protocol_id}"
            )

    def bump_cloud_queue_version(self) -> None:
        """
        Advance the version the speaker compares its cached queue against.

        An unchanged queueVersion reads as "nothing changed", so this must happen the moment
        the queue does: a window served in between would carry a version read as current.
        """
        self.cloud_queue_version = time.time()

    async def refresh_cloud_queue(self) -> None:
        """Signal the speaker that the queue it is playing changed."""
        self.bump_cloud_queue_version()
        if not self.connected:
            self.logger.debug("Not refreshing the cloud queue: not connected to the speaker")
            return
        group = self.client.player.group
        if group is None or not group.active_session_id:
            # the session id lives in aiosonos and does not survive a reconnect or regroup,
            # while the speaker's session (and its cached queue window) plays on - its items
            # are addressed by position, so it follows the live queue regardless
            self.logger.debug("Not refreshing the cloud queue: no active playback session known")
            return
        try:
            await self.client.api.playback_session.refresh_cloud_queue(group.active_session_id)
        except FailedCommand as err:
            # an app outside MA can take the session over, leaving us with a session id the
            # speaker no longer knows. Only a nudge is lost: it reads a live window regardless.
            self.logger.debug("Could not refresh the cloud queue: %s", err)
        else:
            self.logger.debug("Refreshed the cloud queue for session %s", group.active_session_id)

    async def build_cloud_queue_window(
        self,
        item_id: str | None,
        max_previous: int = PREVIOUS_ITEMS,
        max_upcoming: int = UPCOMING_ITEMS,
        generation: int | None = None,
    ) -> SonosQueueWindow:
        """
        Return the requested item, the one before it and the items after it, as the queue is now.

        The items are addressed by queue position, each under an id the speaker reports back;
        an item the speaker already holds an id for at another position gets an id of its own,
        and so does every round of a queue (or track) that repeats.

        :param item_id: The id the speaker asked about, as it reports it; an omitted or empty
            one asks for the start of the queue.
        :param max_previous: Ceiling on the items before the centre, if the speaker asked for
            fewer than we would otherwise serve.
        :param max_upcoming: Ceiling on the items after the centre, same.
        :param generation: The load generation to serve the ids under; the current one when
            omitted.
        """
        media = self._announcement_media or self._flow_media
        if media is None and self._stream_media is not None:
            media = await self._stream_item_media(self._stream_media)
        if media is not None:
            # an announcement is a queue of exactly one item, and so are a queue in flow mode
            # and a stream that is no item of our queue
            return SonosQueueWindow(
                items=[media],
                wire_ids=[self.wire_item_id(media.queue_item_id, generation) or media.uri],
                includes_beginning=True,
                includes_end=True,
            )
        queue_id = self.cloud_queue_id
        if not queue_id or not (queue := self.mass.player_queues.get(queue_id)):
            # nothing to describe: both ends flagged, or the speaker holds what it cached
            return SonosQueueWindow(includes_beginning=True, includes_end=True)
        loaded = self.cloud_queue_item_generation
        center_index = self._window_center_index(queue_id, queue, item_id)
        # the speaker discards a window without the id it asked about and plays on out of the
        # one it holds: the position it asked about goes out under that id, whatever sits there
        asked = (center_index, item_id) if item_id and self.from_current_load(item_id) else None
        repeat_round = self._repeat_round(asked[1]) if asked else 0

        items: list[PlayerMedia] = []
        wire_ids: list[str] = []
        positions: dict[int, str] = {}
        offset = max(0, center_index - min(PREVIOUS_ITEMS, max_previous))
        for idx in range(offset, center_index + 1):
            queue_item = self.mass.player_queues.get_item(queue_id, idx)
            if queue_item and queue_item.available:
                items.append(await self._player_media_for_speaker(queue_item, idx))
                wire_ids.append(
                    self._wire_id_at(queue_item.queue_item_id, idx, generation, asked, repeat_round)
                )
                positions[idx] = wire_ids[-1]

        # get_next_item accounts for repeat mode, so this is the item that will really
        # play next rather than whatever sits at the next index
        upcoming_positions: dict[int, str] = {}
        last_index: int | str = center_index
        last_position = center_index
        window_end: tuple[int, str] | None = None
        ends_before_flow = False
        for _ in range(min(UPCOMING_ITEMS, max_upcoming)):
            next_item = self.mass.player_queues.get_next_item(queue_id, last_index)
            if next_item is None:
                break
            next_index = self.mass.player_queues.index_by_id(queue_id, next_item.queue_item_id)
            if next_index is None:
                break
            if next_index <= last_position:
                # repeat starts the queue (or the track) over
                repeat_round += 1
            next_media = await self._player_media_for_speaker(next_item, next_index)
            if ends_before_flow := self._is_flow_url(next_media.uri):
                # a flow stream is a load of its own, which the queue starts: it follows a
                # radio station or live source, which do not end by themselves
                break
            items.append(next_media)
            wire_ids.append(
                self._wire_id_at(
                    next_item.queue_item_id, next_index, generation, asked, repeat_round
                )
            )
            # the speaker fetches ahead of the item it plays: a position this window lists
            # again in a later round is fetched for the round it reaches first
            upcoming_positions.setdefault(next_index, wire_ids[-1])
            window_end = (next_index, wire_ids[-1])
            if next_item.queue_item_id in (x.queue_item_id for x in items[-3:-1]):
                # a track or a pair that repeats itself gets one more round, not a window
                # full: the speaker is never refused the track it plays or the one before
                # it, so it would keep repeating them after repeat was switched off
                break
            last_index = next_item.queue_item_id
            last_position = next_index

        items = [
            self._media_in_round(media, wire_id)
            for media, wire_id in zip(items, wire_ids, strict=True)
        ]
        window = SonosQueueWindow(
            items=items,
            wire_ids=wire_ids,
            includes_beginning=offset == 0,
            # check after the loop in case the window filled exactly up to the last item;
            # the cloud queue ends where a flow stream follows
            includes_end=ends_before_flow
            or self.mass.player_queues.get_next_item(queue_id, last_index) is None,
        )
        if self.cloud_queue_item_generation == loaded:
            # not once the queue was loaded anew or went to another speaker meanwhile
            self._window_item_ids = positions | upcoming_positions
            self._window_open_end = None if window.includes_end else window_end
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Serving Sonos queue window for %s on player %s: %s",
            queue_id,
            self.protocol_id,
            [x.title for x in window.items],
        )
        return window

    def has_received_next_item(self, queue_item: QueueItem) -> bool:
        """
        Return whether the speaker gets the item's position in time for a crossfade into it.

        That is a position in the last cloud queue window the speaker read, or the one right
        after a window that said the queue goes on. Only a window served for the current load
        counts.

        :param queue_item: The queue item that follows the one playing out.
        """
        # a refresh is only a nudge: after a load the speaker may not re-read its queue
        # until it has fetched all audio of its window
        index = self.mass.player_queues.index_by_id(queue_item.queue_id, queue_item.queue_item_id)
        if index is None:
            return False
        if (wire_id := self._window_item_ids.get(index)) is not None:
            # whichever item it read there: a held position gets the audio the queue has there now
            return self.from_current_load(wire_id)
        # at the end of a window that said the queue goes on, the speaker reads on as early as
        # it fetches any next item, and gets whatever follows that window's last position then
        if (open_end := self._window_open_end) is None or not self.from_current_load(open_end[1]):
            return False
        next_item = self.mass.player_queues.get_next_item(queue_item.queue_id, open_end[0])
        return next_item is not None and next_item.queue_item_id == queue_item.queue_item_id

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        Group or ungroup the given child player(s) to/from this player.
        Will only be called if the PlayerFeature.SET_MEMBERS is supported.

        :param player_ids_to_add: List of player_id's to add to the group.
        :param player_ids_to_remove: List of player_id's to remove from the group.
        """
        player_ids_to_add = player_ids_to_add or []
        player_ids_to_remove = player_ids_to_remove or []
        # a member removed on purpose is not brought back by the AirPlay group restore
        self._airplay_rejoin_members.difference_update(player_ids_to_remove)
        if (
            not player_ids_to_add
            and player_ids_to_remove == [self.protocol_id]
            and (self.can_hand_over_session or self.hands_over_own_queue)
        ):
            # the group changes its leader: its members play on, led by one of them
            await self._step_out_of_group()
            return
        if self._taken_over_item_id is not None and self.client.player.is_coordinator:
            # the members of the group it took over from a leader that stepped out, which
            # it leads already
            led = self.client.player.group_members
            player_ids_to_add = [x for x in player_ids_to_add if x not in led]
        if player_ids_to_add or player_ids_to_remove:
            await self._modify_group_members(player_ids_to_add, player_ids_to_remove)

    async def ungroup(self) -> None:
        """
        Handle UNGROUP command on the player.

        Remove the player from any (sync)groups it currently is grouped to.
        If this player is the sync leader (or group player),
        all child's will be ungrouped and the group dissolved.

        Will only be called if the PlayerFeature.SET_MEMBERS is supported.
        """
        self._airplay_rejoin_members.clear()
        sonos_player = self.client.player
        if not sonos_player.is_coordinator and sonos_player.group:
            coordinator = self.provider.get_protocol(sonos_player.group.coordinator_id)
            if (
                not isinstance(coordinator, SonosPlayer)
                or not coordinator.available
                or not coordinator.connected
            ):
                # leaving a group is handled by its coordinator, so it can't succeed while
                # that coordinator is offline; creating a group is handled by this speaker
                # itself and moves it into a group of its own
                await self.client.create_group([self.protocol_id])
                return
        await sonos_player.leave_group()

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """
        Handle (native) playback of an announcement on the player.

        Will only be called if the PlayerFeature.PLAY_ANNOUNCEMENT is supported.

        :param announcement: Details of the announcement that needs to be played on the player.
        :param volume_level: The volume level to play the announcement at (0..100).
            If not set, the player should use the current volume level.
        """
        self.logger.debug(
            "Playing announcement %s on %s",
            announcement.uri,
            self.display_name,
        )
        finished = asyncio.Event()
        clip_id: str | None = None
        # listeners run after the speaker's next status already replaced the one they were
        # sent with, and the clip's id is only known once the speaker accepted it
        finished_clip_ids: set[str] = set()

        def _check_clip(event: SonosEvent | None = None) -> None:
            if event is not None:
                status = cast("AudioClipStatusEvent", event.data)
                finished_clip_ids.update(
                    clip["id"]
                    for clip in status.get("audioClips", [])
                    if clip.get("status") in FINISHED_CLIP_STATES
                )
            if clip_id and (
                clip_id in finished_clip_ids
                or self.client.player.audio_clip_status(clip_id) in FINISHED_CLIP_STATES
            ):
                finished.set()

        # Wait until the speaker reports the announcement finished playing; this is
        # helpful for people who want to play announcements in a sequence. Its expected
        # duration (plus a margin) bounds the wait should the speaker report nothing
        unsubscribe = self.client.subscribe(
            _check_clip, SonosEventType.AUDIO_CLIP_STATUS, self.protocol_id
        )
        try:
            clip = await self.client.player.play_audio_clip(
                announcement.uri, volume_level, name="Announcement"
            )
            clip_id = clip["id"]
            _check_clip()
            # finding the duration can take as long as rendering the announcement; a clip the
            # speaker reports finished (or dismissed) before that is known waits for neither
            duration_lookup = asyncio.ensure_future(
                self.mass.streams.get_announcement_duration(announcement)
            )
            finished_wait = asyncio.ensure_future(finished.wait())
            racers: list[asyncio.Future[Any]] = [duration_lookup, finished_wait]
            try:
                await asyncio.wait(racers, return_when=asyncio.FIRST_COMPLETED)
                if not finished_wait.done():
                    duration = duration_lookup.result()
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout((duration or 10) + ANNOUNCEMENT_STATUS_MARGIN):
                            await finished_wait
            finally:
                pending = [racer for racer in racers if not racer.done()]
                for racer in pending:
                    racer.cancel()
                if pending:
                    # waits the cancellations out without absorbing one of this call
                    await asyncio.wait(pending)
                if (
                    finished.is_set()
                    and duration_lookup.done()
                    and not duration_lookup.cancelled()
                    and (lookup_error := duration_lookup.exception())
                ):
                    # the clip ended first, so the failed lookup did not hold anything up
                    self.logger.debug(
                        "Could not look up the announcement duration: %s", lookup_error
                    )
        finally:
            unsubscribe()

    def on_player_event(self, event: SonosEvent | None) -> None:
        """Handle incoming event from player."""
        if self._stepping_out:
            # the members follow what this speaker reports until one of them leads the
            # group: it is read back once the speaker has left
            return
        try:
            self.update_attributes()
        except Exception:
            self.logger.exception("Failed to update player attributes")
            return
        try:
            self.update_state()
        except Exception:
            self.logger.exception("Failed to update player state")

    def update_attributes(self) -> None:  # noqa: C901, PLR0912, PLR0915
        """Update the player attributes."""
        if not self._sleeps_as_power_off:
            # for a player that sleeps as powered off, the connect and disconnect paths own this
            self._attr_available = self.connected
        if not self.connected:
            return
        self._attr_channel_layout = self._channel_layout()
        self._attr_type = (
            PlayerType.PLAYER if self._attr_channel_layout is None else PlayerType.MULTI_CHANNEL
        )
        self._report_bonded_speakers()
        # guard against the race where a volume event arrives before aiosonos'
        # async_init has populated _volume_data (the accessors raise AttributeError
        # on None). The next event re-runs once the data is there.
        try:
            has_fixed_volume = self.client.player.has_fixed_volume
            volume_muted = self.client.player.volume_muted
            volume_level = self.client.player.volume_level
        except AttributeError:
            pass
        else:
            if has_fixed_volume:
                self._attr_volume_level = 100
            elif not volume_muted or volume_level:
                self._attr_volume_level = volume_level or 0
            self._attr_volume_muted = volume_muted

        group_parent: SonosPlayer | None = None
        active_group: SonosGroup | None
        if self.client.player.is_coordinator:
            # player is group coordinator - always report native group members
            active_group = self.group_controller
            if len(self.client.player.group_members) > 1:
                self._attr_group_members = list(self.client.player.group_members)
            else:
                self._attr_group_members.clear()
            self._attr_can_group_with = {self._provider.instance_id}
            if self._taken_over_item_id and not active_group.is_subscribed:
                # the group this speaker took over is not read yet: what its former leader
                # reported holds until then
                return
        else:
            # player is group child (synced to another player)
            group_parent = cast(
                "SonosPlayer | None",
                self.provider.get_protocol(self.group_controller.coordinator_id),
            )
            if not group_parent or not group_parent.client or not group_parent.client.player:
                # handle race condition where the group parent is not yet discovered
                return
            active_group = group_parent.client.player.group
            self._attr_group_members.clear()

        if not active_group:
            # should not happen, but guard it anyways
            return

        # map playback state
        was_playing = self._attr_playback_state == PlaybackState.PLAYING
        self._attr_playback_state = PLAYBACK_STATE_MAP[active_group.playback_state]
        if active_group.playback_state == SonosPlayBackState.PLAYBACK_STATE_PLAYING:
            self._played_since_load = True

        # figure out the active source based on the container
        container_type = active_group.container_type
        active_service = self._active_service(active_group)
        container = active_group.playback_metadata.get("container")
        # a Music Assistant session we did not start, such as another server's, is not our queue
        plays_own_session = (group_parent or self)._plays_own_session(active_group)
        foreign_session = active_service == MusicService.MUSIC_ASSISTANT and not plays_own_session
        playing = self._attr_playback_state == PlaybackState.PLAYING
        # a URL that something else loaded: every load of ours names a container, and the
        # speaker names none for a bare URL
        plays_external_url = not plays_own_session and self._attr_playback_state in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        )
        if container_type != ContainerType.AIRPLAY:
            self._own_airplay_session = False
        elif self._airplay_output() is not None:
            self._own_airplay_session = True
        elif playing and not was_playing:
            # an AirPlay sender of its own, such as a phone, started playing on the speaker
            self._own_airplay_session = False
        if container_type == ContainerType.LINEIN:
            # Sonos names the speaker whose line-in plays; a member reads it from the group of
            # its coordinator
            self._attr_active_source = _playing_line_in(container)
        elif container_type in (ContainerType.HOME_THEATER_HDMI, ContainerType.HOME_THEATER_SPDIF):
            self._attr_active_source = SOURCE_TV
        elif container_type == ContainerType.AIRPLAY:
            own_tail = self._own_airplay_session and not playing
            self._attr_active_source = None if own_tail else SOURCE_AIRPLAY
        elif (
            container_type == ContainerType.STATION
            and active_service != MusicService.MUSIC_ASSISTANT
        ):
            self._attr_active_source = SOURCE_RADIO
            # add radio to source list if not yet there
            if SOURCE_RADIO not in [x.id for x in self._attr_source_list]:
                self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_RADIO])
        elif active_service == MusicService.SPOTIFY:
            self._attr_active_source = SOURCE_SPOTIFY
            # add spotify to source list if not yet there
            if SOURCE_SPOTIFY not in [x.id for x in self._attr_source_list]:
                self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_SPOTIFY])
        elif foreign_session:
            self._attr_active_source = SOURCE_MUSIC_ASSISTANT
            if SOURCE_MUSIC_ASSISTANT not in [x.id for x in self._attr_source_list]:
                self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_MUSIC_ASSISTANT])
        elif active_service == MusicService.MUSIC_ASSISTANT:
            # setting active source to None is fine
            self._attr_active_source = None
        # its playing some service we did not yet map
        elif container and container.get("service", {}).get("name"):
            self._attr_active_source = container["service"]["name"]
        elif container and container.get("name"):
            self._attr_active_source = container["name"]
        elif active_service:
            self._attr_active_source = active_service
        elif container_type:
            self._attr_active_source = container_type
        elif plays_external_url:
            self._attr_active_source = SOURCE_EXTERNAL
            if SOURCE_EXTERNAL not in [x.id for x in self._attr_source_list]:
                self._attr_source_list.append(PLAYER_SOURCE_MAP[SOURCE_EXTERNAL])
        else:
            # the player has nothing loaded at all (empty queue and no service active)
            self._attr_active_source = None

        self._reflect_source_play_modes(active_group)
        if self._attr_active_source == SOURCE_EXTERNAL:
            (group_parent or self)._read_external_track(active_group.playback_item_id)
        if group_parent is not None or self._attr_active_source != SOURCE_EXTERNAL:
            # only the coordinator of a group that plays it keeps the track
            self._external_track = None
            self._external_track_key = None

        # special case: Sonos reports PAUSED state when MA stopped playback, and only
        # plays on by itself from a pause in a stream that waits for it
        if self._attr_playback_state == PlaybackState.PAUSED and (
            self._own_airplay_session
            or (
                active_service == MusicService.MUSIC_ASSISTANT
                and not (group_parent or self)._paused_in_place(active_group)
            )
        ):
            self._attr_playback_state = PlaybackState.IDLE
        if group_parent is None and self._awaits_flow_resume(active_group, was_playing):
            # until the queue loaded the stream anew, where it was paused
            self._attr_playback_state = PlaybackState.IDLE

        # at a change of track the speaker reports the position in the next item before it
        # names that item: until it does, the position of the item it names runs on
        if not (group_parent or self)._reports_position_ahead_of_item(active_group):
            self._attr_elapsed_time = (group_parent or self)._position_counted_on(active_group)
            self._attr_elapsed_time_last_updated = time.time()
        # parse current media
        current_media = None
        if (current_item := active_group.playback_metadata.get("currentItem")) and (
            (track := current_item.get("track")) and track.get("name")
        ):
            track_images = track.get("images", [])
            track_image_url = track_images[0].get("url") if track_images else None
            track_duration_millis = track.get("durationMillis")
            current_media = PlayerMedia(
                uri=track.get("id", {}).get("objectId") or track.get("mediaUrl") or "",
                media_type=MediaType.TRACK,
                title=track["name"],
                artist=track.get("artist", {}).get("name"),
                album=track.get("album", {}).get("name"),
                duration=int(track_duration_millis / 1000) if track_duration_millis else None,
                image_url=track_image_url,
            )
            if active_service == MusicService.MUSIC_ASSISTANT and not foreign_session:
                current_media.source_id = self._attr_active_source
                # an item of a replaced load says nothing about the queue position; the
                # coordinator made the load the group plays
                if (group_parent or self).from_current_load(current_item["id"]):
                    current_media.queue_item_id = self._playing_item_id(current_item["id"])
        # radio stream info
        if container and container.get("name") and active_group.playback_metadata.get("streamInfo"):
            images = container.get("images", [])
            image_url = images[0].get("url") if images else None
            current_media = PlayerMedia(
                uri=container.get("id", {}).get("objectId") or "",
                media_type=MediaType.RADIO,
                title=active_group.playback_metadata["streamInfo"],
                album=container["name"],
                image_url=image_url,
            )
        if current_media is None and self._attr_active_source == SOURCE_EXTERNAL:
            current_media = (group_parent or self)._external_media()
        # generic info from container (also when MA is playing!)
        if container and container.get("name") and container.get("id"):
            if not current_media:
                current_media = PlayerMedia(
                    uri=container["id"]["objectId"], media_type=MediaType.UNKNOWN
                )
            if not current_media.image_url:
                images = container.get("images", [])
                current_media.image_url = images[0].get("url") if images else None
            if not current_media.title:
                current_media.title = container["name"]
            if not current_media.uri:
                current_media.uri = container["id"]["objectId"]

        if current_media and self._own_airplay_session:
            # the speaker drops the artwork of our own AirPlay session as soon as our stream
            # stops, while it still names it
            current_media.image_url = None
        elif current_media and current_media.image_url:
            current_media.image_url = self._proxied_artwork_url(current_media.image_url)

        self._attr_current_media = current_media

    def update_elapsed_time(self, elapsed_time: float | None = None) -> None:
        """Update the elapsed time of the current media."""
        if elapsed_time is not None:
            self._attr_elapsed_time = elapsed_time
        last_updated = time.time()
        self._attr_elapsed_time_last_updated = last_updated
        self.update_state()

    def reconnect(self, delay: float = 1) -> None:
        """Reconnect the player."""
        if self.mass.closing:
            return
        # use a task_id to prevent multiple reconnects
        task_id = f"sonos_reconnect_{self.protocol_id}"
        self.mass.call_later(delay, self._connect, delay, task_id=task_id)

    async def _connect(self, retry_on_fail: int = 0) -> None:
        """Connect to the Sonos player."""
        if self.mass.closing:
            return
        async with self._connect_lock:
            # a cancelled listener can linger for a cycle, so a live task alone is not
            # proof of a connection
            if self.connected and self._listen_task and not self._listen_task.done():
                self.logger.debug("Already connected to Sonos player: %s", self.protocol_id)
                return
            try:
                await self.client.connect()
            except (ConnectionFailed, CannotConnect, ClientError) as err:
                self.logger.warning("Failed to connect to Sonos player: %s", err)
                if not retry_on_fail or not self.provider.get_protocol(self.protocol_id):
                    raise
                if self._sleeps_as_power_off:
                    # a portable that stopped answering has gone to sleep; power() wakes it
                    self._mark_asleep()
                    self.update_state()
                    return
                self._attr_available = False
                self.update_state()
                self.reconnect(min(retry_on_fail + 30, 3600))
                return
            self.connected = True
            self._attr_available = True
            self.upnp.reset_timeouts()
            # a speaker that restarted lost its event subscription: the next poll makes it anew
            self.mass.create_task(self.upnp.unfollow())
            if self.upnp.player_ip != self.client.player_ip:
                provider = cast("SonosPlayerProvider", self._provider)
                self.upnp = SonosSpeakerUpnp(
                    provider.upnp, self.client.player_ip, self._upnp_port, self.logger
                )
            if self._marked_asleep:
                self._attr_powered = True
                self._marked_asleep = False
                self._woken_from_sleep = True
            self.logger.debug("Connected to player API")
            init_ready = asyncio.Event()
            # a task keeps the context it is created in: what the speaker reports is handled
            # as the server, not as the user whose command connected it
            with system_auth_context():
                self._listen_task = self.mass.create_task(
                    self._listen(init_ready),
                    task_name=f"sonos_listener_{self.protocol_id}",
                    # the listener logs its own errors, so only an expected NotAPlayer ends it
                    # with one
                    log_exceptions=False,
                )
            listen_task = self._listen_task
        # wait for the initial state fetch outside the lock: a listener that dies mid-init
        # never sets init_ready, and the reconnect it schedules needs the lock again
        await self._wait_for_listener_init(init_ready, listen_task, retry_on_fail)

    async def _listen(self, init_ready: asyncio.Event) -> None:
        """
        Listen to the speaker's events until the connection ends.

        :param init_ready: Set once the initial state of the speaker is fetched.
        :raises NotAPlayer: The speaker is part of another player's set.
        """
        reconnect = True
        try:
            await self.client.start_listening(init_ready)
        except NotAPlayer:
            # part of another player's set: connecting again fails the same way
            reconnect = False
            raise
        except Exception as err:
            if not isinstance(err, ConnectionFailed | asyncio.CancelledError):
                self.logger.exception("Error in Sonos player listener")
        finally:
            self.logger.info("Disconnected from player API")
            if self.connected and not self.mass.closing:
                await self._disconnect()
                self._attr_available = False
                self.update_state()
                if reconnect:
                    # we didn't explicitly disconnect, try to reconnect
                    # this should simply try to reconnect once and if that fails
                    # we rely on mdns to pick it up again later
                    self.reconnect(5)

    async def _wait_for_listener_init(
        self, init_ready: asyncio.Event, listen_task: asyncio.Task[None], retry_on_fail: int
    ) -> None:
        """
        Wait for the listener's initial state fetch, raising when the listener dies first.

        :raises NotAPlayer: The speaker is part of another player's set, such as the second
            speaker of a stereo pair.
        """
        init_ready_wait = self.mass.create_task(init_ready.wait())
        try:
            await asyncio.wait({init_ready_wait, listen_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            init_ready_wait.cancel()
        if init_ready.is_set():
            return
        if retry_on_fail and self.provider.get_protocol(self.protocol_id):
            # the listener's own cleanup schedules the retry, if it is worth one
            return
        if not listen_task.cancelled() and isinstance(err := listen_task.exception(), NotAPlayer):
            raise err
        msg = f"Sonos player {self.protocol_id} disconnected during initialization"
        raise ConnectionFailed(ConnectionError(msg))

    async def _disconnect(self) -> None:
        """Disconnect the client and cleanup."""
        self.connected = False
        if (
            self._listen_task
            and not self._listen_task.done()
            # the listener calls this from its own cleanup; a self-cancel would abort
            # that cleanup at its next await, before the reconnect is scheduled
            and self._listen_task is not asyncio.current_task()
        ):
            self._listen_task.cancel()
        if self.client:
            await self.client.disconnect()
        self.logger.debug("Disconnected from player API")

    def _reflect_source_play_modes(self, active_group: SonosGroup) -> None:
        """Report the source the speaker runs itself, with its play modes, on its source list."""
        # a source that stopped playing must lose its live state, so every entry starts from
        # its template again; the templates are shared between players, so never mutated.
        # a service we did not map only has an entry while the speaker plays it, so it is
        # dropped here and rebuilt below
        self._attr_source_list = [
            PLAYER_SOURCE_MAP[x.id] for x in self._attr_source_list if x.id in PLAYER_SOURCE_MAP
        ]
        if self._attr_active_source is None:
            # MA playback has no entry here, the MA queue carries its own play modes
            return
        actions = active_group.playback_actions.raw_data
        source_index = next(
            (
                index
                for index, source in enumerate(self._attr_source_list)
                if source.id == self._attr_active_source
            ),
            None,
        )
        if source_index is None:
            if self._attr_active_source in PLAYER_SOURCE_MAP or _line_in_device_id(
                self._attr_active_source
            ):
                # a mapped source this player does not offer itself, such as the line-in of
                # the coordinator it is synced to, or a line-in, listed for the household
                return
            # a service we did not map: the user can not start it from MA and its transport
            # is whatever the speaker reports for it
            source_id = str(self._attr_active_source)
            self._attr_source_list.append(
                PlayerSource(
                    id=source_id,
                    name=source_id,
                    passive=True,
                    # the speaker reports the action for its current state only
                    can_play_pause=actions.get("canPlay", False) or actions.get("canPause", False),
                    can_seek=actions.get("canSeek", False),
                    # one flag for both buttons: kept while either direction works, as the
                    # speaker offers no previous on the first track and no next on the last
                    can_next_previous=active_group.playback_actions.can_skip
                    or active_group.playback_actions.can_skip_to_previous,
                )
            )
            source_index = len(self._attr_source_list) - 1
        modes = active_group.play_modes
        repeat_mode: RepeatMode | None
        if modes.repeat is None and modes.repeat_one is None:
            # Sonos did not report a repeat mode for this source
            repeat_mode = None
        elif modes.repeat_one:
            repeat_mode = RepeatMode.ONE
        elif modes.repeat:
            repeat_mode = RepeatMode.ALL
        else:
            repeat_mode = RepeatMode.OFF
        self._attr_source_list[source_index] = replace(
            self._attr_source_list[source_index],
            can_shuffle=actions.get("canShuffle", False),
            can_repeat=actions.get("canRepeat", False),
            shuffle_enabled=modes.shuffle,
            repeat_mode=repeat_mode,
        )

    def _on_playback_error(self, event: SonosEvent) -> None:
        """Handle a playback failure the speaker reported for the item it tried to play."""
        if self.synced_to:
            # the coordinator plays for the whole group and reports for it
            return
        error = cast("PlaybackError", event.data)
        stream_server = urlparse(self.mass.streams.base_url).netloc
        if error.get("httpStatus") == 404 and error.get("serviceName") == stream_server:
            # our own stream server refused the item: a position past the end of the queue,
            # a session the queue moved past or a track that failed to stream (logged there).
            # The speaker tries each track it cached before reading the queue again, so
            # these come in bursts
            self.logger.debug(
                "Speaker %s was refused %s by the stream server",
                self.display_name,
                error.get("itemId"),
            )
            return
        self.logger.debug("Speaker %s sent playbackError %s", self.display_name, error)
        if (
            error["errorCode"] == NO_CONTENT_ERROR
            and not error.get("itemId")
            and self._played_since_load
            and (queue := self._resumable_queue()) is not None
        ):
            # told to play while it holds nothing, as after a stop: resume the player's queue,
            # as play in Music Assistant does. A speaker that can not reach the stream server
            # reports the same for each load, so a load that never played is not repeated
            self.mass.create_task(
                self._resume_stopped_queue(queue.queue_id),
                task_id=f"sonos_resume_stopped_queue_{self.protocol_id}",
            )
            return
        reason = error.get("reason")
        self.logger.log(
            logging.DEBUG
            if self.lost_connection_to_item_in_parts(reason, error.get("itemId", ""))
            else logging.WARNING,
            "Speaker %s reported %s (%s) for %s",
            self.display_name,
            error["errorCode"],
            reason or "no reason given",
            error.get("trackName") or error.get("itemId"),
        )
        self.note_failure(reason, error.get("itemId", ""))
        if item_id := error.get("itemId"):
            self.release_failed_item(item_id)

    def _on_group_coordinator_changed(self, event: SonosEvent) -> None:
        """Hand our queue to the player the speakers moved this player's group to."""
        # when the coordinator leaves its group outside Music Assistant (the Sonos app, an
        # Arc switching to TV), Sonos elects a member that carries on with a copy of what
        # played; as when the leader of a group is removed in MA, the queue follows it
        data = cast("GroupCoordinatorChanged", event.data)
        if self._stepping_out:
            # the queue is handed over already; a move Music Assistant made itself waits
            # for the member the speaker names
            if (
                (moved_to := self._moved_to) is not None
                and not moved_to.done()
                and data["groupStatus"] == GroupStatus.MOVED
                and (new_coordinator_id := data.get("playerId"))
            ):
                moved_to.set_result(new_coordinator_id)
            return
        if data["groupStatus"] != GroupStatus.MOVED or not (queue_id := self._moved_queue_id()):
            # any other group change Music Assistant made itself stops our queue first
            return
        new_coordinator_id = data.get("playerId")
        if not new_coordinator_id or new_coordinator_id == self.protocol_id:
            return
        new_coordinator = self.provider.get_protocol(new_coordinator_id)
        if (
            not isinstance(new_coordinator, SonosPlayer)
            or not new_coordinator.connected
            or new_coordinator.player is None
        ):
            self.logger.debug(
                "The group of %s moved to %s, which Music Assistant does not control",
                self.display_name,
                new_coordinator_id,
            )
            return
        generation = self.cloud_queue_item_generation
        sync_group_plays_on = self._sync_group_plays_on()
        if sync_group_plays_on or self._own_queue_plays_on(queue_id, (new_coordinator,)):
            # the speaker asks for its part of the track within a fraction of a second,
            # which is answered from what is kept for the queue
            members = self._other_group_members()
            item_id = self._playing_wire_id(self.group_controller)
            self._stepping_out = True
            self._hand_cloud_queue_to(new_coordinator, item_id)
            follow = self._follow_moved_group if sync_group_plays_on else self._move_own_queue
            hand_over = follow(new_coordinator, queue_id, members)
        else:
            hand_over = self._hand_over_moved_group(
                new_coordinator,
                queue_id,
                generation,
                new_coordinator.cloud_queue_item_generation,
            )
        # one hand-over per move: a later move (after a new play here) is not the same one
        task = self.mass.create_task(
            hand_over,
            task_id=f"sonos_hand_over_moved_group_{self.protocol_id}_{generation}",
        )
        self._hand_over_tasks.add(task)
        task.add_done_callback(self._hand_over_tasks.discard)

    async def _hand_over_moved_group(
        self,
        new_coordinator: SonosPlayer,
        queue_id: str,
        generation: int,
        new_coordinator_generation: int,
    ) -> None:
        """Hand the queue of this player's former group to the player that coordinates it now."""
        # only the player's own queue moves, as core hands over only the leader's own
        # queue; a group player's queue stops with the group instead
        own_queue = self.player is not None and queue_id == self.mass.player_queues.queue_id_for(
            self.player.player_id
        )
        if not await self._wait_for_moved_group(new_coordinator, queue_id, own_queue):
            return
        if self.cloud_queue_item_generation != generation or self._playing_queue_id() not in (
            queue_id,
            None,
        ):
            # this player was given something (else) to play in the meantime
            return
        if not self._leads_moved_group(new_coordinator):
            # it gave the role up again before this hand-over got to run
            self.logger.debug(
                "%s no longer leads the moved group, leaving it alone",
                new_coordinator.display_name,
            )
            return
        group = new_coordinator.group_controller
        if (
            new_coordinator.cloud_queue_item_generation != new_coordinator_generation
            or not self._plays_queue(group, queue_id)
        ):
            # so was the new coordinator: what it plays now is not what moved
            self.logger.debug(
                "%s plays something else by now, leaving it alone", new_coordinator.display_name
            )
            return
        self._evicted_cloud_queue = None
        self._forget_queue()
        self.update_state()
        if not own_queue:
            self.logger.info(
                "The speakers moved the group of %s to %s outside Music Assistant, "
                "stopping playback",
                self.display_name,
                new_coordinator.display_name,
            )
            await self._stop_moved_copy(new_coordinator, queue_id)
            return
        target = new_coordinator.player
        assert target is not None  # checked before the hand-over was started
        playing = PLAYBACK_STATE_MAP.get(group.playback_state) == PlaybackState.PLAYING
        self.logger.info(
            "The speakers moved the group of %s to %s outside Music Assistant, "
            "moving its queue there",
            self.display_name,
            new_coordinator.display_name,
        )
        target_queue_id = self.mass.player_queues.queue_id_for(target.player_id)
        await self.mass.player_queues.transfer_queue(queue_id, target_queue_id, auto_play=False)
        if not playing:
            return
        # the move swapped the queues of the two players: the moved queue is the coordinator's now
        target_queue_id = self.mass.player_queues.queue_id_for(target.player_id)
        # core's resume takes a queue that reads as playing at its own clock, and the new
        # coordinator's can still (its speaker plays the moved copy): start it where ours stopped
        queue = self.mass.player_queues.get(target_queue_id)
        if queue is None or (item := queue.current_item) is None:
            return
        # a radio stream cannot be started part way in
        position = 0 if item.media_type == MediaType.RADIO else int(queue.resume_pos)
        await self.mass.player_queues.play_index(target_queue_id, item.queue_item_id, position)

    async def _wait_for_moved_group(
        self, new_coordinator: SonosPlayer, queue_id: str, own_queue: bool
    ) -> bool:
        """Wait until the new coordinator leads the moved group, and our queue is done here."""
        ready = asyncio.Event()

        def _check(_event: object = None) -> None:
            if not self._leads_moved_group(new_coordinator):
                return
            # a hand-over stops a queue that still plays here, and with it whatever took
            # this player over (an Arc switched to TV): the queue follows the speaker's
            # report a moment later
            queue = self.mass.player_queues.get(queue_id)
            if own_queue and queue is not None and queue.state != PlaybackState.IDLE:
                return
            ready.set()

        unsubscribe_speaker = new_coordinator.client.subscribe(
            _check,
            (
                SonosEventType.GROUP_ADDED,
                SonosEventType.GROUP_UPDATED,
                SonosEventType.PLAYER_UPDATED,
            ),
        )
        unsubscribe_queue = self.mass.subscribe(_check, EventType.QUEUE_UPDATED, queue_id)
        # the speaker is asked for its role as well: its own groups event can be seconds late
        leads = new_coordinator.client.player
        asked = asyncio.ensure_future(
            self._poll_groups(
                (new_coordinator,),
                lambda: leads.is_coordinator,
                time.monotonic() + MOVED_GROUP_TIMEOUT,
            )
        )
        try:
            _check()
            async with asyncio.timeout(MOVED_GROUP_TIMEOUT):
                await ready.wait()
        except TimeoutError:
            self.logger.debug(
                "%s did not take over the group of %s, or its queue kept playing here",
                new_coordinator.display_name,
                self.display_name,
            )
            return False
        finally:
            asked.cancel()
            unsubscribe_speaker()
            unsubscribe_queue()
        return True

    @staticmethod
    def _leads_moved_group(new_coordinator: SonosPlayer) -> bool:
        """Return whether a player leads the group the speakers moved to it."""
        # its own connection reports the role, and then reads what the group plays, a
        # moment after the former coordinator hears of the move
        player = new_coordinator.client.player
        return (
            new_coordinator.connected
            and player is not None
            and player.is_coordinator
            and player.group is not None
            and player.group.is_subscribed
        )

    @staticmethod
    def _active_service(group: SonosGroup) -> MusicService | str | None:
        """
        Return the service a group plays, a Music Assistant queue included.

        :param group: The group, as its coordinator's connection reports it.
        """
        if active_service := group.active_service:
            return active_service
        container = group.playback_metadata.get("container")
        if container and container.get("service", {}).get("id") == MusicService.MUSIC_ASSISTANT:
            return MusicService.MUSIC_ASSISTANT
        return None

    @staticmethod
    def _plays_queue(group: SonosGroup, queue_id: str) -> bool:
        """Return whether a group plays the given MA queue, as a cloud queue or as one stream."""
        # the speaker reports the container we served: mass:<queue> for a cloud queue,
        # mass:<queue>:<item> for a stream
        container = group.playback_metadata.get("container")
        object_id = container.get("id", {}).get("objectId", "") if container else ""
        return object_id == f"mass:{queue_id}" or object_id.startswith(f"mass:{queue_id}:")

    def _playing_queue_id(self) -> str | None:
        """Return the MA queue the speaker plays, as a cloud queue or as one stream."""
        return self.cloud_queue_id or self._flow_queue_id

    def _plays_own_session(self, group: SonosGroup) -> bool:
        """
        Return whether the Music Assistant session of the group this player coordinates is ours.

        :param group: The group, as this player's connection reports it.
        """
        # the library forgets our session on a reconnect, the queue we loaded is kept until a
        # stop or an eviction
        return group.active_session_id is not None or self._playing_queue_id() is not None

    def _plays_item_in_parts(self, group: SonosGroup) -> bool:
        """
        Return whether the item a group plays out of our cloud queue is served to it in parts.

        :param group: The group, as this player's connection reports it.
        """
        wire_item_id = self._playing_wire_id(group)
        return wire_item_id is not None and self.is_served_in_parts(
            self.served_item_id(wire_item_id)
        )

    def _pauses_in_place(self, group: SonosGroup) -> bool:
        """
        Return whether the speaker resumes what a group plays out of our cloud queue by itself.

        That is an item served in parts, and an HLS stream that waits for the speaker while it
        pauses: the flow stream, or a track that has no length to declare.

        :param group: The group, as this player's connection reports it.
        """
        if (wire_item_id := self._playing_wire_id(group)) is None:
            return False
        if self._plays_flow_item_as(wire_item_id):
            assert self._flow_media is not None
            return is_hls_url(self._flow_media.uri)
        return self._item_pauses_in_place(self.served_item_id(wire_item_id))

    def _item_pauses_in_place(self, queue_item_id: str | None) -> bool:
        """
        Return whether the speaker resumes an item of the loaded cloud queue by itself.

        :param queue_item_id: The MA queue item id.
        """
        if not queue_item_id or not (queue_id := self.cloud_queue_id):
            return False
        if (queue_item := self.mass.player_queues.get_item(queue_id, queue_item_id)) is None:
            return False
        return self.mass.streams.pauses_in_place(self, queue_item)

    def _playing_wire_id(self, group: SonosGroup) -> str | None:
        """
        Return the id of the item of our current load that a group plays, as the speaker reports it.

        :param group: The group, as this player's connection reports it.
        """
        # the status names the item right after a load or a change of track, the metadata only
        # seconds later; a status id without the generation of our current load is no item of
        # ours (another source or server, or a replaced load), so the metadata decides then
        wire_item_id = group.playback_item_id
        if not wire_item_id or "@" not in wire_item_id or not self.from_current_load(wire_item_id):
            current_item = group.playback_metadata.get("currentItem")
            wire_item_id = current_item.get("id") if current_item else None
        # while a load is in flight both still describe the load it replaces
        if not wire_item_id or not self.from_current_load(wire_item_id):
            return None
        return wire_item_id

    def _reports_position_ahead_of_item(self, group: SonosGroup) -> bool:
        """
        Return whether a group reports a position in an item of our cloud queue it does not name yet.

        :param group: The group, as this player's connection reports it.
        """
        if self.cloud_queue_id is None:
            return False
        current_item = group.playback_metadata.get("currentItem")
        named_item_id = current_item.get("id") if current_item else None
        # the playback status names the item its position is in
        position_item_id = group.playback_item_id
        if not named_item_id or not position_item_id or named_item_id == position_item_id:
            return False
        # an item of a replaced load is not shown as the item that plays, so the position
        # in the new load is not read as one in it
        return self.from_current_load(named_item_id)

    def _position_counted_on(self, group: SonosGroup) -> float:
        """
        Return the position a group reports, run on where the speaker starts its count anew.

        In a stream without an end from its stream url (a radio station, a live source or a queue
        in flow mode), the speaker starts its count at 0 again at every new title in the stream:
        what it played before is added. Any other position is returned as reported.

        :param group: The group this player coordinates, as a connection reports it.
        """
        is_playing = group.playback_state == SonosPlayBackState.PLAYBACK_STATE_PLAYING
        return self._stream_position.count_on(group.position, is_playing=is_playing)

    def _paused_in_place(self, group: SonosGroup) -> bool:
        """
        Return whether a group that reports PAUSED was paused in what it resumes by itself.

        :param group: The group, as this player's connection reports it.
        """
        # a stop is reported as a pause too, also while the stop command still runs
        if self.player is None or self.player.stop_called:
            return False
        return self._pauses_in_place(group)

    def _window_center_index(self, queue_id: str, queue: PlayerQueue, item_id: str | None) -> int:
        """
        Return the queue position a cloud queue window centres on.

        :param queue_id: The id of the queue the window describes.
        :param queue: The queue the window describes.
        :param item_id: The id the speaker asked about, as it reports it.
        """
        if not item_id:
            # an omitted or empty itemId asks for the start of the queue
            return 0
        if (binding := self._served_bindings.get(item_id)) is not None:
            # the speaker names the item it cached for the position it plays, which a queue
            # edit may have moved: centre on that position, whatever sits there now
            return binding[0]
        if (
            found := self.mass.player_queues.index_by_id(queue_id, self.bare_item_id(item_id))
        ) is not None:
            return found
        # an item the queue no longer holds: answer around the playing one (not
        # index_in_buffer, which runs an item ahead with crossfade)
        if queue.current_index is not None:
            return queue.current_index
        return queue.index_in_buffer or 0

    def _wire_id_at(
        self,
        queue_item_id: str,
        index: int,
        generation: int | None,
        asked: tuple[int, str] | None,
        repeat_round: int,
    ) -> str:
        """
        Return the id to serve a queue item under at a queue position.

        :param queue_item_id: The queue item served at the position.
        :param index: The queue position.
        :param generation: The load generation to serve under; the current one when omitted.
        :param asked: The position the speaker asked about and the id it asked about there,
            which that position is served under in the repeat round of that id.
        :param repeat_round: How many times repeat started the queue over before this item.
        """
        if asked is not None and asked[0] == index and self._repeat_round(asked[1]) == repeat_round:
            return asked[1]
        wire_id = self.wire_item_id(queue_item_id, generation) or queue_item_id
        if repeat_round:
            # the speaker keys what it fetched on the item id: a round that repeats the id of
            # the round before is not fetched cleanly (skipped, or fetched twice at once)
            wire_id = f"{wire_id}~r{repeat_round}"
        binding = self._served_bindings.get(wire_id)
        if binding is None or binding[0] == index:
            return wire_id
        # the speaker holds this id for audio it fetched at another position (a queue edit
        # moved the item since): the item itself gets an identity of its own where it sits now,
        # so a report on either cannot be read as the other
        return f"{wire_id}~{index}"

    def _media_in_round(self, media: PlayerMedia, wire_id: str) -> PlayerMedia:
        """
        Return the media of a window item under the playlist url of the repeat round it plays in.

        :param media: The media of the item, with its stream url.
        :param wire_id: The id the item is served under in the window.
        """
        if not is_hls_url(media.uri):
            return media
        # the speaker reads the playlist of the item it plays again before it fetches the next
        # one, and takes the parts it has not fetched yet for more of the same play: a round
        # that shares its url with the round before would be read as more of that one
        return replace(media, uri=f"{media.uri}?{ROUND_QUERY}={self._repeat_round(wire_id)}")

    @staticmethod
    def _repeat_round(wire_item_id: str) -> int:
        """Return the repeat round an id the speaker reports was served in, 0 for the first."""
        match = REPEAT_ROUND_SUFFIX.search(wire_item_id)
        return int(match.group(1)) if match else 0

    def _playing_item_id(self, wire_item_id: str) -> str:
        """Return the queue item the speaker plays under a reported id, logging a stale one once."""
        queue_item_id = self.served_item_id(wire_item_id)
        cached_item_id = self.bare_item_id(wire_item_id)
        previous = self._attr_current_media
        if queue_item_id != cached_item_id and (
            previous is None or previous.queue_item_id != queue_item_id
        ):
            # the speaker has not re-read a queue edit yet: its metadata lags behind the
            # audio until it does, while the queue follows the audio
            self.logger.debug(
                "Position %s of queue %s now holds %s, speaker %s expected %s",
                self._served_bindings[wire_item_id][0],
                self.cloud_queue_id,
                queue_item_id,
                self.display_name,
                cached_item_id,
            )
        return queue_item_id

    def _leads_group_queue(self, queue_id: str) -> bool:
        """Return whether a queue belongs to a group whose stream this speaker renders."""
        # the queue's player plays through a protocol of its own (a sync group) that has
        # this speaker render its stream; a speaker's own queue resolves to the speaker itself
        if (
            player := self.mass.players.get_player(self.mass.player_queues.player_id_for(queue_id))
        ) is None:
            return False
        owner = player.resolve_output_protocol()
        return owner is not None and owner is not self and owner.resolve_output_protocol() is self

    def _retire_other_holders(self, queue_id: str) -> None:
        """Retire the cloud queue path of every other speaker that still holds the given queue."""
        # a speaker that dropped off the network could not be stopped, and still holds the queue:
        # its path is refused from now on, and it fails the checks before a group's hand-over
        for speaker in self.provider.protocols:
            if (
                isinstance(speaker, SonosPlayer)
                and speaker is not self
                and speaker.cloud_queue_id == queue_id
            ):
                speaker.cloud_queue_path_tag = None
                speaker._renders_group_queue = False

    def _renderer_id_for(self, media: PlayerMedia) -> str:
        """Return the renderer id of the stream urls a cloud load serves for media."""
        # an item of the queue of a player whose own protocol is this speaker, or of a group's
        # queue, is asked for under the queue, which stands for that own protocol: a group's
        # stream follows a change of its leader. A member's queue played through this speaker
        # stays with it, also once the member left
        if media.source_id and media.queue_item_id:
            queue_player = self.mass.players.get_player(
                self.mass.player_queues.player_id_for(media.source_id)
            )
            if queue_player is not None and (
                queue_player.own_protocol is self or queue_player.type == PlayerType.GROUP
            ):
                return media.source_id
        return self.protocol_id

    def _forget_queue(self) -> None:
        """Forget the MA queue or other stream the speaker played, on either path."""
        self._flow_media = None
        self._stream_media = None
        self._loaded_stream = None
        self._flow_paused = self._flow_resume_asked = False
        self.cloud_queue_id = None
        self._renders_group_queue = False
        self._flow_queue_id = None
        self._taken_over_item_id = None
        self._stream_position.stop()

    def _moved_queue_id(self) -> str | None:
        """Return the queue this player serves, or released on an eviction just before."""
        if queue_id := self._playing_queue_id():
            return queue_id
        if self._evicted_cloud_queue is None:
            return None
        queue_id, evicted_at = self._evicted_cloud_queue
        if time.monotonic() - evicted_at > EVICTED_QUEUE_GRACE:
            return None
        return queue_id

    def _on_session_error(self, event: SonosEvent) -> None:
        """Release what we play when another app or source took the speaker over."""
        error = cast("SessionError", event.data)
        if (
            error.get("errorCode") != SESSION_EVICTED_ERROR
            or error.get("sessionId") != self._queue_session_id
        ):
            return
        if queue_id := self._playing_queue_id():
            self._release_evicted_queue(queue_id)
        elif (media := self._loaded_stream) is not None:
            if media.media_type == MediaType.FLOW_STREAM:
                self._leave_evicted_group_stream(media)
            elif media.source_id and media.queue_session_id:
                self._release_evicted_source(media.source_id, media.queue_session_id)

    def _bind_loaded_session(self, queue_id: str) -> bool:
        """Tie our queue to the playback session the speaker loaded it into."""
        # an eviction counts only for the session the queue went into: the speaker
        # can report one for the session it replaces after this load has started
        self._queue_session_id = self.group_controller.active_session_id
        if self._queue_session_id is None:
            # evicted while the queue loaded: the speaker does not play it
            self._release_evicted_queue(queue_id)
            return False
        return True

    def _bind_loaded_stream(self, media: PlayerMedia) -> None:
        """Tie a live source or group stream to the playback session the speaker loaded it into."""
        # a queue that plays as one stream carries a queue item, and is bound as a queue
        if (
            media.media_type in (MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM)
            and not media.queue_item_id
            and media.source_id
            and media.queue_session_id
        ):
            self._queue_session_id = self.group_controller.active_session_id
            self._loaded_stream = media

    def _settle_failed_load(
        self,
        err: BaseException,
        queue_id: str,
        previous_queue_id: str | None,
        replaced_session_id: str | None = None,
    ) -> None:
        """Settle our queue after a load of it failed or was cancelled."""
        if isinstance(err, FailedCommand) and err.error_code == SESSION_EVICTED_ERROR:
            # the speakers carry on with what played before, so a coordinator move that
            # follows still finds that queue
            self._release_evicted_queue(previous_queue_id or queue_id)
            return
        group = self.client.player.group
        session_id = group.active_session_id if group is not None else None
        if (
            isinstance(err, (CommandTimeout, asyncio.CancelledError))
            and session_id
            and session_id != replaced_session_id
        ):
            # unanswered or cut off, the load may still have reached the speaker, which
            # then plays our queue in the session it kept
            self._queue_session_id = session_id
            return
        # the speaker never got the queue, so describing one is worse than admitting
        # there is none
        self._forget_queue()

    def _release_evicted_queue(self, queue_id: str) -> None:
        """Let go of our queue on a speaker another app or source took over."""
        # the speaker no longer plays our queue and must not be sent commands for it;
        # Music Assistant does not take it back without the user asking
        self.logger.info(
            "Another app or source took over %s, releasing the Music Assistant queue",
            self.display_name,
        )
        self._forget_queue()
        self._evicted_cloud_queue = (queue_id, time.monotonic())
        self.update_state()

    def _release_evicted_source(self, player_id: str, playback_session_id: str) -> None:
        """
        Let go of our live source on a speaker another app or source took over.

        :param player_id: The player the source is selected on.
        :param playback_session_id: The playback session of the selection our load played.
        """
        session = self.mass.players.audio_sources.get(player_id)
        if session is None or session.playback_session_id != playback_session_id:
            # given up already, or selected again since our load
            return
        # the speaker plays what took it over: it is not stopped, nor is the source loaded again
        self.logger.info(
            "Another app or source took over %s, releasing the live source", self.display_name
        )
        self._forget_queue()
        self.mass.create_task(
            self.mass.players.deselect_source(
                player_id,
                stop_playback=False,
                provider_instance_id=session.provider_instance_id,
                source_id=session.source_id,
                playback_session_id=playback_session_id,
            )
        )

    def _leave_evicted_group_stream(self, media: PlayerMedia) -> None:
        """
        Leave the stream of a universal group on a speaker another app or source took over.

        :param media: The stream of the group, as handed over.
        """
        # the speaker plays what took it over: it is not stopped, nor is the stream loaded again
        self.logger.info(
            "Another app or source took over %s, leaving the stream of its group",
            self.display_name,
        )
        self._forget_queue()
        if (group_protocol := self._universal_group_protocol(media)) is not None:
            group_protocol.leave_shared_stream(media)

    def _plays_flow_item_as(self, wire_item_id: str) -> bool:
        """Return whether an id the speaker reports is the flow stream of the loaded cloud queue."""
        return self._flow_media is not None and self.bare_item_id(wire_item_id) == FLOW_ITEM_ID

    def _plays_stream_item_as(self, wire_item_id: str) -> bool:
        """Return whether an id the speaker reports is the stream item of the loaded cloud queue."""
        return self._stream_media is not None and self.bare_item_id(wire_item_id) == STREAM_ITEM_ID

    def _restart_flow_stream(self) -> None:
        """Restart the flow stream of the loaded cloud queue where it plays now."""
        # a flow that is not finished restarts, within the limit the queue keeps for a
        # stream its player lost; a finished one ends by itself
        flow_media, queue_id = self._flow_media, self.cloud_queue_id
        if self._flow_paused:
            # paused at the speaker: no stream was lost, and the queue resumes it by itself
            return
        if flow_media is not None and queue_id and flow_media.queue_session_id:
            self.mass.player_queues.restart_lost_flow_stream(queue_id, flow_media.queue_session_id)

    def _restart_endless_item(self, queue_id: str, queue_item_id: str) -> None:
        """Restart a radio station or live source the speaker played its cloud queue out on."""
        # such a stream never ends by itself: the speaker lost it (it stops reading an
        # uncompressed stream after 4 GB) and pauses once it played what it holds
        queue_item = self.mass.player_queues.get_item(queue_id, queue_item_id)
        if (
            queue_item is not None
            and queue_item.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
            and self._loaded_session_id
        ):
            self.mass.player_queues.restart_lost_flow_stream(
                queue_id, self._loaded_session_id, queue_item_id=queue_item_id
            )

    def _awaits_flow_resume(self, group: SonosGroup, was_playing: bool) -> bool:
        """
        Return whether the speaker waits for the one stream of its cloud queue to be loaded anew.

        A speaker that was paused in a flow stream or in a stream that is no item of our queue,
        in its app or at its own buttons, can not go on in it. Once it plays again by itself
        the stream is loaded anew (the queue resumes a flow stream), which is no restart of a
        lost stream. A flow stream as HLS waits for the speaker, which goes on in it by itself.

        :param group: The group, as this player's connection reports it.
        :param was_playing: Whether this player read as playing before this report.
        """
        wire_item_id = self._playing_wire_id(group)
        if (
            wire_item_id is None
            or not (
                self._plays_flow_item_as(wire_item_id) or self._plays_stream_item_as(wire_item_id)
            )
            or self._pauses_in_place(group)
        ):
            return False
        state = PLAYBACK_STATE_MAP[group.playback_state]
        if state == PlaybackState.PAUSED and was_playing:
            self._flow_paused = True
        elif state == PlaybackState.PLAYING and self._flow_paused and not self._flow_resume_asked:
            self._flow_resume_asked = True
            flow_media, queue_id = self._flow_media, self.cloud_queue_id
            if (stream_media := self._stream_media) is not None:
                self._reload_stream_item(stream_media)
            elif flow_media is not None and queue_id and flow_media.queue_session_id:
                # a task keeps the context it is created in: the resume starts no group
                with self.mass.players.without_member_power_on():
                    self.mass.create_task(
                        self._resume_paused_flow(queue_id, flow_media.queue_session_id),
                        task_id=f"sonos_resume_paused_flow_{self.protocol_id}",
                    )
        return self._flow_paused

    async def _resume_paused_flow(self, queue_id: str, session_id: str) -> None:
        """Resume the queue where its flow stream was paused, unless it was loaded anew meanwhile."""
        async with self.mass.players.get_group_and_player_lock(
            self.mass.player_queues.player_id_for(queue_id)
        ):
            # a command or a restart that held the lock went first
            queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
            if queue_data is None or queue_data.session_id != session_id:
                return
            self.logger.debug("%s plays again after a pause, resuming its queue", self.display_name)
            await self.mass.player_queues.resume(queue_id, fade_in=False)

    def _resumable_queue(self) -> PlayerQueue | None:
        """Return the active MA queue of the player, when it does not play and has items."""
        queue = self.mass.players.get_active_queue(self.player) if self.player else None
        if queue is None or queue.state == PlaybackState.PLAYING or not queue.items:
            return None
        return queue

    async def _resume_stopped_queue(self, queue_id: str) -> None:
        """Resume a queue, unless it plays or is no longer the player's queue to resume by then."""
        async with self.mass.players.get_group_and_player_lock(
            self.mass.player_queues.player_id_for(queue_id)
        ):
            # a command that held the lock went first
            if (queue := self._resumable_queue()) is None or queue.queue_id != queue_id:
                return
            self.logger.debug(
                "%s was told to play with nothing loaded, resuming queue %s",
                self.display_name,
                queue.display_name,
            )
            await self.mass.player_queues.resume(queue_id)

    def _resume_item_asked_again(self, queue_item_id: str) -> None:
        """
        Load a queue item again where the speaker is paused in it, when it asked for it again.

        A speaker that is told at the speaker itself to play on after a pause, in an item it
        can not ask a part of, asks for the item again and would go on to the next one.

        :param queue_item_id: The queue item the speaker asked for again.
        """
        queue_id = self.cloud_queue_id
        if (
            not queue_id
            or not self.connected
            or not self.client.player.is_coordinator
            # the one item of a flow stream or stream item is loaded anew on its own path
            or self._flow_media is not None
            or self._stream_media is not None
            or (group := self.client.player.group) is None
            or (queue := self.mass.player_queues.get(queue_id)) is None
            or (queue_item := queue.current_item) is None
            # an item fetched ahead, or the one before after a skip back, is not resumed
            or queue_item.queue_item_id != queue_item_id
            # a radio station or live source the speaker gave up on is restarted on its own path
            or queue_item.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
            or not self._paused_in_item(group, queue_item_id)
            or self._item_pauses_in_place(queue_item_id)
        ):
            return
        play_start = self.mass.player_queues.current_play_start(queue_id)
        position = play_start + group.position * queue.playback_speed
        # a task keeps the context it is created in: the resume starts no group
        with self.mass.players.without_member_power_on():
            self.mass.create_task(
                self._play_item_again_at(
                    queue_id, queue_item_id, int(position), self.cloud_queue_item_generation
                ),
                task_id=f"sonos_play_item_again_{self.protocol_id}",
            )

    def _paused_in_item(self, group: SonosGroup, queue_item_id: str) -> bool:
        """
        Return whether a group reports it is paused or buffering in a queue item of our load.

        :param group: The group, as this player's connection reports it.
        :param queue_item_id: The MA queue item id.
        """
        wire_item_id = self._playing_wire_id(group)
        return (
            wire_item_id is not None
            and self.served_item_id(wire_item_id) == queue_item_id
            # a speaker that reads PLAYING asks for its own track ahead, to repeat it
            and group.playback_state
            in (
                SonosPlayBackState.PLAYBACK_STATE_PAUSED,
                SonosPlayBackState.PLAYBACK_STATE_BUFFERING,
            )
        )

    async def _play_item_again_at(
        self, queue_id: str, queue_item_id: str, position: int, generation: int
    ) -> None:
        """
        Play a queue item from a position, unless the cloud queue was loaded anew or let go meanwhile.

        :param queue_id: The queue the item is in.
        :param queue_item_id: The queue item to play.
        :param position: The position in the item to play from, in seconds.
        :param generation: The load generation of the cloud queue the item was asked for in.
        """
        async with self.mass.players.get_group_and_player_lock(
            self.mass.player_queues.player_id_for(queue_id)
        ):
            # a command that held the lock went first
            if self.cloud_queue_item_generation != generation or self.cloud_queue_id != queue_id:
                return
            self.logger.debug(
                "%s plays again after a pause, loading its track again at %s seconds",
                self.display_name,
                position,
            )
            await self.mass.player_queues.play_index(queue_id, queue_item_id, position)

    def _restart_stream_item(self) -> None:
        """Load the stream item again, for a stream the speaker lost or gave up on."""
        media, generation = self._stream_media, self.cloud_queue_item_generation
        if (
            media is None
            # paused at the speaker: no stream was lost, and its own play loads it again
            or self._flow_paused
            or self._stream_restarted_generation == generation
            or not self._wants_stream_item(media)
        ):
            return
        # bounded like the restarts of a queue's lost stream: a speaker that keeps losing it is
        # left where it stopped
        now = time.monotonic()
        restart_times = [
            t for t in self._stream_restart_times if now - t < LOST_FLOW_RESTART_WINDOW
        ]
        if len(restart_times) >= LOST_FLOW_RESTART_LIMIT:
            self.logger.warning(
                "Not loading the stream on %s again after it lost it: it did so %s times in "
                "the last %s minutes already",
                self.display_name,
                len(restart_times),
                LOST_FLOW_RESTART_WINDOW // 60,
            )
            return
        self._stream_restart_times = [*restart_times, now]
        self._stream_restarted_generation = generation
        self.logger.info("Loading the stream on %s again: the speaker lost it", self.display_name)
        self._reload_stream_item(media)

    def _reload_stream_item(self, media: PlayerMedia) -> None:
        """Load the stream item of the current load again, in a task of its own."""
        self.mass.create_task(
            self._load_stream_item_again(media, self.cloud_queue_item_generation),
            task_id=f"sonos_reload_stream_item_{self.protocol_id}",
        )

    async def _load_stream_item_again(self, media: PlayerMedia, generation: int) -> None:
        """Load the stream item again, unless it was loaded anew or is not wanted any more."""
        assert media.source_id is not None  # the route of a stream item
        async with self.mass.players.get_group_and_player_lock(
            self.mass.player_queues.player_id_for(media.source_id)
        ):
            # a command that held or waited for the lock (a stop, another source or stream)
            # went first
            if (
                self._stream_media is not media
                or self.cloud_queue_item_generation != generation
                or not self._wants_stream_item(media)
            ):
                return
            await self.play_media(media)

    def _wants_stream_item(self, media: PlayerMedia) -> bool:
        """
        Return whether the stream item is still wanted.

        A live source is while it is selected on its player and not paused there, the stream of
        a universal group while that group plays it with this speaker as one of its members.
        """
        if not media.source_id:
            return False
        if media.media_type == MediaType.FLOW_STREAM:
            group_protocol = self._universal_group_protocol(media)
            return group_protocol is not None and group_protocol.plays_shared_stream(media)
        session = self.mass.players.audio_sources.get(media.source_id)
        return (
            session is not None
            and session.playback_session_id == media.queue_session_id
            and not session.paused
        )

    async def _route(self, media: PlayerMedia) -> SonosRoute:
        """Return the way the speaker gets media: out of its cloud queue or over its stream url."""
        if not media.source_id or (
            not media.queue_item_id
            and media.media_type not in (MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM)
        ):
            return SonosRoute.STREAM_URL
        stream_url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        is_flow = self._is_flow_url(stream_url)
        if (
            media.queue_item_id
            and not is_flow
            and media.media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
        ):
            return SonosRoute.CLOUD_QUEUE
        # a stream without an end goes by the codec it really gets: a radio station or live
        # source has a playback quality setting of its own, and the stream of a universal group
        # comes in the playback quality of the speaker
        if not stream_url_codec(stream_url).is_lossless():
            return SonosRoute.STREAM_URL
        if not media.queue_item_id:
            return SonosRoute.STREAM_ITEM
        return SonosRoute.FLOW_ITEM if is_flow else SonosRoute.CLOUD_QUEUE

    @staticmethod
    def _is_flow_url(stream_url: str) -> bool:
        """Return whether a stream url is the one stream of a queue in flow mode."""
        return urlparse(stream_url).path.startswith("/flow/")

    @staticmethod
    def _compressed_stream_url(stream_url: str) -> str:
        """Return the stream url, asking for MP3 where it asks for a lossless codec."""
        parsed = urlparse(stream_url)
        path, _, extension = parsed.path.rpartition(".")
        if not path or not ContentType.try_parse(extension).is_lossless():
            return stream_url
        return parsed._replace(path=f"{path}.mp3").geturl()

    async def _flow_item_media(self, media: PlayerMedia) -> PlayerMedia:
        """Return the one cloud queue item a queue in flow mode plays as, from its first item."""
        return replace(
            media,
            uri=await self.mass.streams.resolve_stream_url(self._renderer_id_for(media), media),
            queue_item_id=FLOW_ITEM_ID,
            # the stream runs on past its first item, so it shows no track and has no end
            title="Music Assistant",
            artist=None,
            album=None,
            image_url=MASS_LOGO_ONLINE,
            duration=None,
            stream_duration=None,
        )

    async def _stream_item_media(self, media: PlayerMedia) -> PlayerMedia:
        """Return the one cloud queue item a stream that is no item of our queue plays as."""
        return replace(
            media,
            uri=await self.mass.streams.resolve_stream_url(self.protocol_id, media),
            queue_item_id=STREAM_ITEM_ID,
            duration=None,
            stream_duration=None,
        )

    async def _play_stream_item(self, media: PlayerMedia, woken: bool = False) -> None:
        """
        Play a stream that is no item of our queue as the one item of the cloud queue.

        :param media: The stream to play, as handed over.
        :param woken: Whether the speaker was just woken, and may ignore the load.
        """
        # no queue is loaded, so there is none to serve; a live source or group stream is let go
        # on an eviction of the session it is loaded into
        self._queue_session_id = None
        self._forget_queue()
        self._stream_media = media
        cloud_queue_url = f"{self.mass.streams.base_url}/sonos_queue/{self.protocol_id}/v2.3/"
        try:
            await self.group_controller.play_cloud_queue(
                cloud_queue_url, item_id=self.wire_item_id(STREAM_ITEM_ID)
            )
        except Exception:
            # the speaker never got the queue, so describing one is worse than admitting
            # there is none
            self._stream_media = None
            raise
        self._bind_loaded_stream(media)
        if woken:
            await self._ensure_playing_after_wake()

    async def _play_stream(self, media: PlayerMedia) -> None:
        """
        Play media as one stream over the speaker's stream url.

        That is a compressed stream without an end (a queue in flow mode, a radio station or
        a live source), or media that is no MA queue item.
        """
        # this path loads no cloud queue, so the speaker must not be signalled about one
        previous_queue_id = self._playing_queue_id()
        self._queue_session_id = None
        self._forget_queue()
        flow_queue_id = media.source_id if media.source_id and media.queue_item_id else None
        self._flow_queue_id = flow_queue_id
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        # the speaker plays no lossless stream without an end from its stream url, and no
        # stream that plays here has an end: a lossless one is asked for as MP3
        stream_url = self._compressed_stream_url(stream_url)
        if media.source_id and media.queue_item_id:
            object_id = f"mass:{media.source_id}:{media.queue_item_id}"
        else:
            object_id = stream_url
        container: Container = {
            "_objectType": "container",
            "name": media.title or "",
            "type": "track",
            "id": {
                "_objectType": "id",
                "objectId": object_id,
            },
            "service": {
                "_objectType": "service",
                "name": "Music Assistant",
                "id": "mass",
            },
        }
        if media.image_url:
            container["imageUrl"] = media.image_url
        # a stream always gets a session of its own, so the one held now is not ours
        held_group = self.client.player.group
        replaced_session_id = held_group.active_session_id if held_group is not None else None
        try:
            await self.group_controller.play_stream_url(stream_url, container)
        except (Exception, asyncio.CancelledError) as err:
            if flow_queue_id:
                self._settle_failed_load(err, flow_queue_id, previous_queue_id, replaced_session_id)
            raise
        if flow_queue_id and not self._bind_loaded_session(flow_queue_id):
            return
        has_no_end = media.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
        if has_no_end or self._is_flow_url(stream_url):
            self._stream_position.start()
        self._bind_loaded_stream(media)
        # same post-success sweep as the cloud-queue branch: a queue in flow mode
        # streams through here and its replaced session's response must
        # die now that the speaker accepted the new stream
        if media.source_id and media.queue_session_id:
            self.mass.streams.close_superseded_streams(media.source_id, media.queue_session_id)

    async def _player_media_for_speaker(
        self, queue_item: QueueItem, queue_index: int
    ) -> PlayerMedia:
        """Return the media for a queue item, with a position-based stream URL for this player."""
        media = await self.mass.player_queues.player_media_from_queue_item(queue_item)
        # a start moves the queue to a new session before the speaker gets to load it, and the
        # speaker acts on no load while an item it fetched waits for audio (the started track
        # can hold the only stream slot). Under the session it loaded the stream server refuses
        # such a fetch right away.
        media.queue_session_id = self._loaded_session_id
        media.uri = await self.mass.streams.resolve_stream_url(
            self._renderer_id_for(media), media, queue_index=queue_index
        )
        return media

    def _airplay_output(self) -> PlayerProtocol | None:
        """
        Return the AirPlay protocol the active output reaches this speaker over, if any.

        This is the active output itself, or the base of a derived transport (e.g. a
        Sendspin bridge).
        """
        if self.player is None or not (output_id := self.player.active_output_protocol):
            return None
        if (output := self.player.get_linked_protocol(output_id)) is None:
            return None
        airplay_id = output_id if output.protocol_domain == "airplay" else output.derived_from
        if not airplay_id or airplay_id == OUTPUT_PROTOCOL_NATIVE:
            return None
        airplay = self.mass.players.get_protocol(airplay_id)
        return airplay if airplay is not None and airplay.provider.domain == "airplay" else None

    def _airplay_session_pending(self) -> bool:
        """Return whether the AirPlay session of a derived active output does not play yet."""
        airplay = self._airplay_output()
        return (
            airplay is not None
            and self.player is not None
            and self.player.active_output_protocol != airplay.protocol_id
            and airplay.playback_state not in RENDERING_STATES
        )

    async def _leave_native_session(self) -> None:
        """Leave the session of the native group this speaker coordinates, if it is ours and live."""
        group = self.group_controller
        state = PLAYBACK_STATE_MAP.get(group.playback_state)
        if not self._plays_own_session(group) or state not in RENDERING_STATES:
            return
        self.logger.debug("Leaving the native session of %s before AirPlay starts", self.name)
        try:
            await group.stop()
        except (SonosException, ClientError, OSError) as err:
            self.logger.debug("Could not leave the native session of %s: %s", self.name, err)
            return
        self._forget_queue()

    async def _remove_native_members(self, members: set[str]) -> None:
        """Take the members out of the native group this speaker coordinates."""
        self.logger.debug(
            "Taking native group members %s out of the group of %s before AirPlay starts",
            sorted(members),
            self.name,
        )
        try:
            await self._modify_group_members([], sorted(members))
        except (SonosException, ClientError, OSError) as err:
            # the restore that follows the start brings back the members that Sonos drops
            self.logger.debug(
                "Could not take the native group members out of the group of %s: %s",
                self.name,
                err,
            )

    def _start_airplay_group_restore(self, members: set[str]) -> None:
        """Start bringing the members back into the native group, replacing a running restore."""
        self.mass.create_task(
            self._restore_airplay_group(members),
            task_id=f"restore_airplay_group_{self.protocol_id}",
            abort_existing=True,
        )

    async def _restore_airplay_group(self, members: set[str]) -> None:
        """
        Add the native group members back that an AirPlay start on this speaker took out.

        :param members: The members to keep in the group; each one is taken out once it is
            back in the group while AirPlay plays, or no longer ours to restore.
        """
        changed = asyncio.Event()

        def _on_change(_event: SonosEvent) -> None:
            changed.set()

        # a member's own connection reports when it is back online, ours when it left the group
        speakers = [self, *(self.provider.get_protocol(member_id) for member_id in members)]
        unsubscribers = [
            speaker.client.subscribe(
                _on_change,
                (
                    SonosEventType.GROUP_ADDED,
                    SonosEventType.GROUP_UPDATED,
                    SonosEventType.GROUP_REMOVED,
                    SonosEventType.PLAYER_UPDATED,
                ),
            )
            for speaker in speakers
            if isinstance(speaker, SonosPlayer)
        ]
        try:
            async with asyncio.timeout(AIRPLAY_GROUP_RESTORE_TIMEOUT):
                while members:
                    # the speaker knows at once that its members left, but holds its groups
                    # event back for seconds
                    await self._refresh_groups()
                    changed.clear()
                    await self._rejoin_returned_members(members)
                    await changed.wait()
                    # a rejoin answers with group events of its own: give the speaker's
                    # grouping a moment to settle before it is read again
                    await asyncio.sleep(GROUPS_POLL_INTERVAL)
        except TimeoutError:
            sonos_player = self.client.player
            if sonos_player.is_coordinator and (
                missing := sorted(members - set(sonos_player.group_members))
            ):
                self.logger.warning(
                    "%s did not return to the group of %s within %s seconds of starting "
                    "AirPlay playback",
                    ", ".join(
                        member.display_name
                        if isinstance(member := self.provider.get_protocol(member_id), SonosPlayer)
                        else member_id
                        for member_id in missing
                    ),
                    self.display_name,
                    AIRPLAY_GROUP_RESTORE_TIMEOUT,
                )
        finally:
            for unsubscribe in unsubscribers:
                unsubscribe()
            members.clear()

    async def _rejoin_returned_members(self, members: set[str]) -> None:
        """
        Add the members that are back online to the native group, taking the restored ones out.

        :param members: The members still to restore.
        """
        sonos_player = self.client.player
        if not sonos_player.is_coordinator:
            # the speaker is still settling into a group of its own
            return
        # Music Assistant itself may have grouped a member on the AirPlay route in the
        # meantime (a sync group re-adding it): it plays from there
        members.difference_update(self._members_on_output_route())
        returned = sorted(
            member_id
            for member_id in members
            if member_id not in sonos_player.group_members
            and isinstance(member := self.provider.get_protocol(member_id), SonosPlayer)
            and member.connected
        )
        if not returned:
            return
        self.logger.info(
            "Restoring AirPlay group for %s with members %s",
            self.name,
            returned,
        )
        try:
            # the speaker's own command: through the controller, the members would join the
            # AirPlay session on a stream of their own instead of rejoining the native group
            await self.set_members(player_ids_to_add=returned)
        except (SonosException, ClientError, OSError) as err:
            # a member the old group moved to is refused as an invalid player for a moment
            # after it reconnected; the next group or player event tries again
            self.logger.debug("Could not restore the AirPlay group of %s yet: %s", self.name, err)
            return
        if self._airplay_session_pending():
            # a derived transport starts AirPlay only after the start returned, and Sonos drops
            # the members again when it does: they stay watched until that session plays
            return
        members.difference_update(x for x in returned if x in sonos_player.group_members)

    def _members_on_output_route(self) -> set[str]:
        """Return the speakers Music Assistant groups with this one on its active output protocol."""
        if self.player is None or not (output_id := self.player.active_output_protocol):
            return set()
        if (output := self.player.attached_protocols.get(output_id)) is None:
            return set()
        return {
            own.protocol_id
            for protocol_id in output.group_members
            if (peer := self.mass.players.get_player_by_protocol(protocol_id)) is not None
            and (own := peer.own_protocol) is not None
        }

    async def _step_out_of_group(self) -> None:
        """
        Leave the native group this speaker leads, which plays on led by one of its members.

        What is kept for the cloud queue it played goes to that member. An own queue of this
        speaker's player that moves to the player of that member has moved when this returns.
        """
        item_id = self._playing_wire_id(self.group_controller)
        members = self._other_group_members()
        # read before the queue is handed over, which leaves this speaker without it
        own_queue_id = self.cloud_queue_id if self.hands_over_own_queue else None
        started = time.monotonic()
        deadline = started + MOVED_GROUP_TIMEOUT
        self._stepping_out = True
        self._moved_to = moved_to = asyncio.get_running_loop().create_future()
        # the group moves at once, while the answer of this speaker can take seconds
        leave = asyncio.ensure_future(self.client.player.leave_group())
        reports_once_alone = False
        try:
            # Sonos chooses the member that coordinates the group from here on: this speaker
            # is told which one, and the groups of every speaker show it
            await self._poll_groups(
                (self, *members),
                lambda: self._moved_group_coordinator(members) is not None,
                deadline,
                moved_to,
            )
            if (new_coordinator := self._moved_group_coordinator(members)) is not None:
                self.logger.debug(
                    "%s leads the group that %s left, %s after %.2f s",
                    new_coordinator.name,
                    self.name,
                    "named by that speaker" if moved_to.done() else "listed in the groups",
                    time.monotonic() - started,
                )
                self._hand_cloud_queue_to(new_coordinator, item_id)
                if own_queue_id is not None:
                    # it did leave: its answer is not waited for, the move of its queue is, as
                    # the caller goes on with its player (a power off stops it next)
                    leave.add_done_callback(self._log_failed_leave)
                    reports_once_alone = True
                    await self._move_own_queue(
                        new_coordinator, own_queue_id, members, leave, deadline
                    )
                    return
                await self._read_moved_group(new_coordinator, members, deadline)
                # it did leave: its answer is not waited for, and neither is its own report
                leave.add_done_callback(self._log_failed_leave)
                self.mass.create_task(
                    self._report_once_alone(leave, members, deadline),
                    task_id=f"sonos_report_once_alone_{self.protocol_id}",
                )
                reports_once_alone = True
                return
            # no member is known to lead: its answer tells whether it left at all
            await leave
            await asyncio.gather(*(speaker._refresh_groups() for speaker in (self, *members)))
        finally:
            self._moved_to = None
            if not reports_once_alone:
                leave.cancel()
                self._stepping_out = False
        self.logger.warning(
            "%s left its group, but its queue could not be handed to the speaker that "
            "leads the group now",
            self.display_name,
        )
        self.on_player_event(None)

    def _other_group_members(self) -> list[SonosPlayer]:
        """Return the connected speakers that are in the native group of this speaker with it."""
        return [
            member
            for member_id in self.client.player.group_members
            if member_id != self.protocol_id
            and isinstance(member := self.provider.get_protocol(member_id), SonosPlayer)
            and member.connected
        ]

    def _sync_group_plays_on(self) -> bool:
        """Return whether the sync group this speaker led can play on, led by another speaker."""
        group = self.client.player.group
        if not self._renders_group_queue or group is None:
            return False
        # the speaker asks for the rest of the track it plays, which only a track that is
        # served in parts answers; it takes a paused group over paused and asks for nothing
        playing = PLAYBACK_STATE_MAP.get(group.playback_state) == PlaybackState.PLAYING
        return playing and self._plays_item_in_parts(group)

    def _own_queue_plays_on(
        self, queue_id: str | None, new_coordinators: Iterable[SonosPlayer]
    ) -> bool:
        """
        Return whether the own queue of this speaker's player can play on, led by another speaker.

        :param queue_id: The queue the group of this speaker plays.
        :param new_coordinators: The speakers that lead the group now, or may lead it on.
        """
        group = self.client.player.group
        if (
            self.player is None
            or group is None
            or queue_id != self.mass.player_queues.queue_id_for(self.player.player_id)
        ):
            return False
        # the new leader asks for the rest of the track, as for a sync group; in flow mode it
        # would end the window it builds next at that track, and the music with it
        playing = PLAYBACK_STATE_MAP.get(group.playback_state) == PlaybackState.PLAYING
        return (
            playing
            and self._plays_item_in_parts(group)
            and not any(speaker.flow_mode for speaker in new_coordinators)
        )

    async def _follow_moved_group(
        self, new_coordinator: SonosPlayer, queue_id: str, members: list[SonosPlayer]
    ) -> None:
        """
        Let the sync group this speaker led play on, led by the speaker its group moved to.

        :param new_coordinator: That speaker, which holds what is kept for the queue of the group.
        :param queue_id: The queue of the sync group.
        :param members: The speakers that were in the group with this one.
        """
        deadline = time.monotonic() + MOVED_GROUP_TIMEOUT
        try:
            await self._read_moved_group(new_coordinator, members, deadline)
            if not await self._sync_group_follows(queue_id, new_coordinator):
                # as any other group the speakers moved
                await self._hand_over_moved_group(
                    new_coordinator,
                    queue_id,
                    self.cloud_queue_item_generation,
                    new_coordinator.cloud_queue_item_generation,
                )
        finally:
            # only now: the sync group reads what its leader reports
            await self._report_once_alone(None, members, deadline)

    async def _move_own_queue(
        self,
        new_coordinator: SonosPlayer,
        queue_id: str,
        members: list[SonosPlayer],
        leave: asyncio.Future[None] | None = None,
        deadline: float | None = None,
    ) -> None:
        """
        Move the own queue of this speaker's player to the player of the speaker its group moved to.

        :param new_coordinator: That speaker, which holds what is kept for the queue.
        :param queue_id: The own queue of this speaker's player.
        :param members: The speakers that were in the group with this one.
        :param leave: The leave that is under way, when Music Assistant asked for it.
        :param deadline: When to stop waiting for the speakers (time.monotonic); by default
            MOVED_GROUP_TIMEOUT from now.
        """
        player, target = self.player, new_coordinator.player
        # both checked before the hand-over was started
        assert player is not None
        assert target is not None
        queues = self.mass.player_queues
        target_queue_id = queues.queue_id_for(target.player_id)
        if deadline is None:
            deadline = time.monotonic() + MOVED_GROUP_TIMEOUT
        leads = new_coordinator.client.player
        generation = self.cloud_queue_item_generation
        new_coordinator_generation = new_coordinator.cloud_queue_item_generation
        session_id = queues.queue_data(queue_id).session_id

        def _plays_the_copy() -> bool:
            return new_coordinator.cloud_queue_item_generation == new_coordinator_generation

        async with contextlib.AsyncExitStack() as held:
            held.enter_context(queues.changing_hands(queue_id, target_queue_id))
            try:
                try:
                    # a command on either player waits, and then runs as one asked for after
                    # the move: on the queue its player holds by then, so what is asked of the
                    # speaker that left does not reach the group it left
                    async with asyncio.timeout(deadline - time.monotonic()):
                        await held.enter_async_context(
                            self.mass.players.get_playback_locks(player.player_id, target.player_id)
                        )
                except TimeoutError, ResourceBusyError:
                    self.logger.debug(
                        "A command on %s or %s still runs, leaving the queue of %s here",
                        self.display_name,
                        new_coordinator.display_name,
                        self.display_name,
                    )
                    return
                if (
                    queues.queue_id_for(player.player_id) != queue_id
                    or queues.queue_id_for(target.player_id) != target_queue_id
                ):
                    self.logger.debug(
                        "%s or %s holds another queue by now, leaving the queues where they are",
                        self.display_name,
                        new_coordinator.display_name,
                    )
                    return
                # the queue moves once that speaker leads: never to the player of a member
                await self._poll_groups((new_coordinator,), lambda: leads.is_coordinator, deadline)
                queue_data = queues.queue_data(queue_id)
                # the queue plays on in its session: not stopped, paused, cleared or started anew
                plays_in_its_session = (
                    queue_data.session_id == session_id
                    and bool(queue_data.items)
                    and not queue_data.halted_by_command
                )
                if not leads.is_coordinator:
                    self.logger.debug(
                        "%s did not take over the group of %s in time, leaving its queue here",
                        new_coordinator.display_name,
                        self.display_name,
                    )
                elif (
                    self.cloud_queue_item_generation != generation
                    or not _plays_the_copy()
                    or not plays_in_its_session
                    or queue_data.transitioning
                ):
                    # one of them was given something (else) to play in the meantime, the queue
                    # was stopped or paused, or a step within it (next, previous) has yet to
                    # play its item, which it does on the player that holds the queue when it runs
                    self.logger.debug(
                        "%s, %s or the queue was asked something else by now, leaving the queue "
                        "of %s here",
                        self.display_name,
                        new_coordinator.display_name,
                        self.display_name,
                    )
                    if _plays_the_copy() and not plays_in_its_session:
                        # no queue drives what the group still plays, which that speaker
                        # reads a moment after it reports to lead the group
                        await self._poll_groups(
                            (new_coordinator,),
                            lambda: self._leads_moved_group(new_coordinator),
                            deadline,
                        )
                        if self._leads_moved_group(new_coordinator) and _plays_the_copy():
                            await self._stop_moved_copy(new_coordinator, queue_id)
                else:
                    queues.move_playing_queue(queue_id, target_queue_id)
                    # that speaker renders the queue itself now, as after a play on its
                    # player, and this one plays nothing anymore
                    target.set_active_output_protocol(OUTPUT_PROTOCOL_NATIVE)
                    self.mass.players.schedule_active_output_protocol_clear(player)
                    self.logger.info(
                        "The speakers moved the group of %s to %s, its queue plays on there",
                        self.display_name,
                        new_coordinator.display_name,
                    )
                    new_coordinator.on_player_event(None)
                await asyncio.gather(*(member._refresh_groups() for member in members))
            finally:
                # under the locks when they are held: a command that waits for them runs once
                # this speaker reports for itself again
                await self._report_once_alone(leave, members, deadline)

    async def _stop_moved_copy(self, new_coordinator: SonosPlayer, queue_id: str) -> None:
        """
        Stop the group a speaker took over, while it still plays the copy of a queue it was handed.

        :param new_coordinator: The speaker that leads the group now.
        :param queue_id: The queue the group played when it moved.
        """
        if not self._plays_queue(new_coordinator.group_controller, queue_id):
            return
        try:
            await new_coordinator.stop()
        except FailedCommand as err:
            self.logger.warning(
                "Could not stop playback on %s: %s", new_coordinator.display_name, err
            )

    async def _sync_group_follows(self, queue_id: str, new_coordinator: SonosPlayer) -> bool:
        """
        Tell the sync group of a queue which speaker holds its session, now this speaker left it.

        :param queue_id: The queue of the sync group.
        :param new_coordinator: The speaker that holds the session.
        :return: Whether the group follows that speaker.
        """
        group_player = self.mass.players.get_player(self.mass.player_queues.player_id_for(queue_id))
        if group_player is None or (sync_group := group_player.own_protocol) is None:
            return False
        async with self.mass.players.get_player_lock(group_player.player_id):
            return await sync_group.on_session_moved(self, new_coordinator)

    async def _read_moved_group(
        self, new_coordinator: SonosPlayer, members: list[SonosPlayer], deadline: float
    ) -> None:
        """
        Let the member that leads the group this speaker left report for it, once it leads it.

        :param new_coordinator: The member that coordinates the group now.
        :param members: The speakers that were in the group with this one.
        :param deadline: When to stop waiting for it to report the role (time.monotonic).
        """
        leads = new_coordinator.client.player
        await self._poll_groups((new_coordinator,), lambda: leads.is_coordinator, deadline)
        if leads.is_coordinator:
            new_coordinator.on_player_event(None)
        await asyncio.gather(*(member._refresh_groups() for member in members))

    async def _report_once_alone(
        self, leave: asyncio.Future[None] | None, members: list[SonosPlayer], deadline: float
    ) -> None:
        """
        Report what this speaker does again, once it reports to have left the group it led.

        :param leave: The leave that is under way, when Music Assistant asked for it.
        :param members: The speakers that were in the group with this one.
        :param deadline: When to stop waiting for it (time.monotonic).
        """
        member_ids = {member.protocol_id for member in members}

        def _alone() -> bool:
            return member_ids.isdisjoint(self.client.player.group_members)

        try:
            await self._poll_groups((self,), _alone, deadline, leave)
            if not _alone():
                # its answer came first, or the wait ran out
                await self._refresh_groups()
        finally:
            self._stepping_out = False
        self.on_player_event(None)

    def _log_failed_leave(self, leave: asyncio.Future[None]) -> None:
        """Log a leave that the speaker did not answer, or answered with an error."""
        if not leave.cancelled() and (err := leave.exception()) is not None:
            self.logger.debug("%s did not answer for leaving its group: %s", self.name, err)

    def _moved_group_coordinator(self, members: list[SonosPlayer]) -> SonosPlayer | None:
        """
        Return the member that coordinates the group this speaker left, once a speaker reports it.

        :param members: The speakers that were in the group with this one.
        """
        if (moved_to := self._moved_to) is not None and moved_to.done():
            for member in members:
                if member.protocol_id == moved_to.result():
                    return member
        # the connection of each speaker lists every group of the household
        for speaker in (self, *members):
            for group in speaker.client.groups:
                if self.protocol_id in group.player_ids:
                    continue
                for member in members:
                    # a group without players is what is left of one a speaker was in before
                    if member.protocol_id == group.coordinator_id and (
                        member.protocol_id in group.player_ids
                    ):
                        return member
        return None

    async def _poll_groups(
        self,
        speakers: Iterable[SonosPlayer],
        reported: Callable[[], bool],
        deadline: float,
        or_when: asyncio.Future[Any] | None = None,
    ) -> None:
        """
        Read the grouping of speakers back until it reports what is waited for.

        :param speakers: The speakers to ask.
        :param reported: Returns whether the speakers report what is waited for.
        :param deadline: When to give up (time.monotonic).
        :param or_when: Ends the wait as well once it is done.
        """

        async def _poll(speaker: SonosPlayer) -> None:
            # asked too early a speaker answers with the group it was in, and its own groups
            # event follows seconds later
            while not reported():
                await speaker._refresh_groups()
                if not reported():
                    await asyncio.sleep(GROUPS_POLL_INTERVAL)

        if reported():
            return
        polls = [asyncio.ensure_future(_poll(speaker)) for speaker in speakers]
        try:
            await asyncio.wait(
                polls if or_when is None else (*polls, or_when),
                timeout=max(0, deadline - time.monotonic()),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for poll in polls:
                poll.cancel()

    def _hand_cloud_queue_to(self, new_coordinator: SonosPlayer, item_id: str | None) -> None:
        """
        Move what is kept for the loaded cloud queue to the speaker that plays it on.

        :param new_coordinator: The speaker that coordinates the former group of this speaker.
        :param item_id: The id of the item that plays, as the speakers report it.
        """
        # without an await: a request of the speakers is answered from all of it or none of it
        new_coordinator.cloud_queue_id = self.cloud_queue_id
        new_coordinator.cloud_queue_path_tag = self.cloud_queue_path_tag
        new_coordinator._renders_group_queue = self._renders_group_queue
        new_coordinator._loaded_session_id = self._loaded_session_id
        new_coordinator.cloud_queue_version = self.cloud_queue_version
        new_coordinator.cloud_queue_item_generation = self.cloud_queue_item_generation
        new_coordinator._window_item_ids = self._window_item_ids
        new_coordinator._window_open_end = self._window_open_end
        new_coordinator._served_bindings = self._served_bindings
        new_coordinator._taken_over_item_id = item_id
        new_coordinator._announcement_media = None
        new_coordinator._evicted_cloud_queue = None
        new_coordinator._flow_queue_id = None
        new_coordinator._flow_media = None
        new_coordinator._stream_media = None
        new_coordinator._loaded_stream = None
        # it plays a copy of the playback session, which its own connection does not hold
        new_coordinator._queue_session_id = None
        # it reports what this speaker did until its own connection has read the group
        new_coordinator._attr_playback_state = self._attr_playback_state
        new_coordinator._attr_elapsed_time = self._attr_elapsed_time
        new_coordinator._attr_elapsed_time_last_updated = self._attr_elapsed_time_last_updated
        new_coordinator._attr_current_media = self._attr_current_media
        new_coordinator._attr_active_source = self._attr_active_source
        self._forget_queue()
        self.cloud_queue_path_tag = None
        self._loaded_session_id = None
        self._queue_session_id = None
        self._window_item_ids = {}
        self._window_open_end = None
        self._served_bindings = {}
        # the ids of the load went with it: a late report on one is not about this speaker
        self.cloud_queue_item_generation += 1

    async def _modify_group_members(
        self, player_ids_to_add: list[str], player_ids_to_remove: list[str]
    ) -> None:
        """Change the members of this speaker's native group, and wait for the result."""
        await self.group_controller.modify_group_members(
            player_ids_to_add=player_ids_to_add,
            player_ids_to_remove=player_ids_to_remove,
        )
        await self._wait_for_group_members(player_ids_to_add, player_ids_to_remove)
        members = [
            member
            for protocol_id in {*player_ids_to_add, *player_ids_to_remove} - {self.protocol_id}
            if isinstance(member := self.provider.get_protocol(protocol_id), SonosPlayer)
            and member.connected
        ]
        answered = await asyncio.gather(*(member._refresh_groups() for member in members))
        # a coordinator that has not registered a member that just (re)joined answers its
        # removal without doing it, while the member itself still reports the group
        await asyncio.gather(
            *(
                member._leave_group_of(self)
                for member, refreshed in zip(members, answered, strict=True)
                if refreshed and member.protocol_id in player_ids_to_remove
            )
        )

    async def _wait_for_group_members(
        self, player_ids_to_add: list[str], player_ids_to_remove: list[str]
    ) -> None:
        """Wait until the Sonos group reports the requested members, or give up after a timeout."""
        removed = set(player_ids_to_remove) - {self.protocol_id}

        def _reported() -> bool:
            members = set(self.client.player.group_members)
            return members.issuperset(player_ids_to_add) and members.isdisjoint(removed)

        try:
            async with asyncio.timeout(5):
                while not _reported():
                    await asyncio.sleep(0.1)
        except TimeoutError:
            self.logger.debug(
                "Timed out waiting for the Sonos group of %s to report members %s",
                self.name,
                player_ids_to_add,
            )

    async def _refresh_groups(self) -> bool:
        """
        Update the grouping of this speaker from what the speaker reports right now.

        :return: Whether the speaker answered.
        """
        # a speaker knows its new group at once, but holds its groups event back for seconds,
        # and sends none at all when its group is back to what it last reported by then
        try:
            async with asyncio.timeout(GROUPS_REFRESH_TIMEOUT):
                groups = await self.client.api.groups.get_groups(self.client.household_id)
        except asyncio.CancelledError:
            if (task := asyncio.current_task()) is not None and task.cancelling():
                raise
            # a reconnect cancels the replies it still waited on, the refresh among them
            self.logger.debug("Could not refresh the groups of %s: connection closed", self.name)
            return False
        except (SonosException, ClientError, OSError, TimeoutError) as err:
            self.logger.debug("Could not refresh the groups of %s: %s", self.name, err)
            return False
        self.client._handle_groups_event(groups)
        return True

    async def _leave_group_of(self, coordinator: SonosPlayer) -> None:
        """Leave the group of the given coordinator, if this speaker still reports to be in it."""
        group = self.client.player.group
        if group is None or group.coordinator_id != coordinator.protocol_id:
            return
        try:
            async with asyncio.timeout(GROUPS_REFRESH_TIMEOUT):
                await self.client.create_group([self.protocol_id])
                await self._refresh_groups()
        except asyncio.CancelledError:
            if (task := asyncio.current_task()) is not None and task.cancelling():
                raise
            # a reconnect cancels the replies it still waited on
            self.logger.debug(
                "Could not take %s out of the group of %s: connection closed",
                self.name,
                coordinator.name,
            )
        except (SonosException, ClientError, OSError, TimeoutError) as err:
            self.logger.debug(
                "Could not take %s out of the group of %s: %s", self.name, coordinator.name, err
            )

    def _extract_mac_from_player_id(self) -> str | None:
        """
        Extract MAC address from Sonos player_id.

        Sonos player_ids follow the format RINCON_XXXXXXXXXXXX01400 where
        the middle 12 hex characters represent the MAC address.

        :return: MAC address string in XX:XX:XX:XX:XX:XX format, or None if not extractable.
        """
        # Remove RINCON_ prefix if present
        player_id = self.protocol_id.removeprefix("RINCON_")  # Remove "RINCON_"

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

    @property
    def _sleeps_as_power_off(self) -> bool:
        """Return whether the player reports sleep as powered off, MA controlling power natively."""
        return (
            self._sleeps
            and self.player is not None
            and self.player.power_control == PLAYER_CONTROL_NATIVE
        )

    def _mark_asleep(self) -> None:
        """Reflect the speaker having gone to sleep: off and idle, but still available."""
        self._attr_available = True
        self._attr_powered = False
        # a stale PAUSED would make the controller unpause the client instead of powering on
        self._attr_playback_state = PlaybackState.IDLE
        self._marked_asleep = True

    async def _wake(self) -> None:
        """Send the wake-on-LAN packet and connect once the speaker's radio answers."""
        assert self._wol_mac is not None  # for type checking
        await send_magic_packet(self._wol_mac)
        try:
            async with asyncio.timeout(WAKE_TIMEOUT):
                # a connect to a still-dark radio hangs on the stale ARP entry, so probe first
                while not await self._is_reachable():
                    await asyncio.sleep(1)
                # the same budget bounds the connect, so a stalled handshake cannot
                # hang the power command past the promised timeout
                await self._connect()
        except TimeoutError:
            msg = f"{self.display_name} did not respond to wake-on-LAN"
            raise PlayerUnavailableError(
                msg,
                translation_key="wake_on_lan_timeout",
                translation_owner=self.translation_owner,
                translation_args=[self.display_name],
            ) from None

    async def _is_reachable(self) -> bool:
        """Return whether the player API port answers a TCP connect."""
        try:
            async with asyncio.timeout(1):
                # the port aiosonos' websocket connects to
                _, writer = await asyncio.open_connection(
                    self.device_info.ip_address, self.client.port
                )
        except OSError, TimeoutError:
            return False
        writer.close()
        await writer.wait_closed()
        return True

    async def _ensure_playing_after_wake(self) -> None:
        """Nudge a woken speaker with play() when its restored paused session ignores the load."""
        deadline = time.monotonic() + WAKE_PLAY_KICK_TIMEOUT
        while time.monotonic() < deadline:
            state = PLAYBACK_STATE_MAP.get(self.group_controller.playback_state)
            if state == PlaybackState.PLAYING:
                return
            await asyncio.sleep(0.25)
        with contextlib.suppress(FailedCommand):
            await self.group_controller.play()

    def _channel_layout(self) -> ChannelLayout | None:
        """Return the channel layout of the speakers bonded into this player, None if no set."""
        device = self.discovery_info["device"]
        paired = self.client.player.is_stereo_pair
        if SonosCapability.HT_PLAYBACK in device["capabilities"]:
            front_channels = 2 if device.get("modelDisplayName") == AMP_MODEL else 3
        else:
            front_channels = 2 if paired else 1
        return get_channel_layout(
            front_channels,
            paired=paired,
            surrounds=self.client.player.has_surrounds,
            subwoofer=self.client.player.has_subwoofer,
        )

    def _report_bonded_speakers(self) -> None:
        """Report the speakers newly bonded into this player's set, whose players are removed."""
        if self.player is None or not self.connected:
            return
        bonded = set(self.client.player.bonded_player_ids)
        if added := bonded - self._reported_bonded_ids:
            self.mass.create_task(
                self.mass.players.remove_absorbed_players(self.protocol_id, sorted(added))
            )
        self._reported_bonded_ids = bonded

    @property
    def _options_device(self) -> SonosDevice:
        device = self.discovery_info["device"]
        model = device.get("modelDisplayName", "")
        return SonosDevice(self.client, self.upnp, model, device["capabilities"])

    @property
    def _offered_options(self) -> list[SonosOption]:
        """Return the options to offer: those only seen by polling only when opted in."""
        show_polled = bool(
            self.mass.config.get_protocol_value(
                self.protocol_id, CONF_SHOW_DEVICE_SETTINGS, default=False
            )
        )
        return [option for option in SONOS_OPTIONS if show_polled or not option.polled]

    async def _update_options(self, options_to_read: list[SonosOption] | None = None) -> None:
        """
        Read the offered options, or only some of them into the ones read before.

        :param options_to_read: The options to read; all offered ones when omitted.
        """
        to_read = self._offered_options if options_to_read is None else options_to_read
        previous = {option.key: option for option in self._attr_options}
        try:
            read = await read_player_options(self._options_device, self.logger, previous, to_read)
        except SonosException as err:
            # the options read last stay until the next poll
            self.logger.debug("Could not read the player options: %s", err)
            return
        if options_to_read is None:
            self._attr_options = read
        else:
            read_keys = {option.key for option in to_read}
            kept = [option for option in self._attr_options if option.key not in read_keys]
            order = {option.key: index for index, option in enumerate(SONOS_OPTIONS)}
            self._attr_options = sorted([*kept, *read], key=lambda x: order[x.key])
        self.update_state()

    def _schedule_options_read(self) -> None:
        # debounced: a slider moved in the Sonos app sends an event per step
        self.mass.call_later(
            OPTIONS_EVENT_READ_DELAY,
            self._update_options,
            task_id=f"sonos_options_{self.protocol_id}",
        )

    def _on_upnp_change(self, changes: dict[str, str]) -> None:
        if (line_in_connected := changes.get("LineInConnected")) is not None:
            self._on_line_in_connected(line_in_connected == "1")
        if self.connected and not OPTION_EVENT_VARIABLES.isdisjoint(changes):
            self._schedule_options_read()

    def _on_line_in_connected(self, connected: bool) -> None:
        if connected == self._line_in_connected:
            return
        self._line_in_connected = connected
        # the other speakers list this line-in only while something is connected to it
        for speaker in self._household_speakers():
            if speaker is not self:
                speaker.update_state()

    @property
    def _has_line_in(self) -> bool:
        return SonosCapability.LINE_IN in self.discovery_info["device"]["capabilities"]

    @property
    def _event_services(self) -> tuple[str, ...]:
        if self._has_line_in:
            return (RENDERING_CONTROL_SERVICE, AUDIO_IN_SERVICE)
        return (RENDERING_CONTROL_SERVICE,)

    def _household_speakers(self) -> list[SonosPlayer]:
        """Return the speakers of this speaker's household, itself included."""
        household_id = self.discovery_info.get("householdId")
        protocols = cast("list[SonosPlayer]", self.provider.protocols)
        return [x for x in protocols if x.discovery_info.get("householdId") == household_id]

    def _read_external_track(self, item_id: str | None) -> None:
        """
        Read what the speaker plays from a URL, once for each item the playback status names.

        :param item_id: The playback item the playback status names.
        """
        key = item_id or ""
        if key == self._external_track_key or self._reading_external_track:
            return
        self._external_track_key = key
        self._reading_external_track = True
        self.mass.create_task(self._fetch_external_track(key))

    async def _fetch_external_track(self, key: str) -> None:
        """
        Read the track over UPnP and show it, on this speaker and the members of its group.

        :param key: The playback item the track is read for.
        """
        try:
            track = await self.upnp.read_external_track()
        except UPNP_ERRORS as err:
            self.logger.debug(
                "Reading the track of %s over UPnP failed: %r", self.upnp.location, err
            )
            track = None
        finally:
            self._reading_external_track = False
        if self._attr_active_source != SOURCE_EXTERNAL:
            self._external_track_key = None
            return
        if self._external_track_key != key:
            # the source ended and another URL began while the speaker was asked: read again
            self.on_player_event(None)
            return
        self._external_track = track
        # the members of the group show what their coordinator plays
        members = (
            self.provider.get_protocol(member_id)
            for member_id in self.client.player.group_members
            if member_id != self.protocol_id
        )
        for speaker in (self, *members):
            if speaker is not None:
                cast("SonosPlayer", speaker).on_player_event(None)

    def _external_media(self) -> PlayerMedia | None:
        """Return the URL the speaker plays that something else loaded, as media."""
        if (track := self._external_track) is None:
            return None
        image_url = track.art_path
        if image_url and image_url.startswith("/"):
            image_url = f"http://{self.upnp.player_ip}:{self._upnp_port}{image_url}"
        return PlayerMedia(
            uri=track.uri,
            media_type=MediaType.TRACK,
            title=track.title,
            artist=track.artist,
            album=track.album,
            duration=track.duration,
            image_url=image_url,
        )

    def _proxied_artwork_url(self, url: str) -> str:
        """Return the artwork URL a client outside the LAN can load."""
        own_urls = tuple(
            f"{base}/"
            for base in (self.mass.webserver.base_url, self.mass.streams.base_url)
            if base
        )
        if not url.startswith("http://") or url.startswith(own_urls):
            return url
        # e.g. the speaker's own getaa URL of what a Sonos app plays, only reachable on the LAN
        image = MediaItemImage(
            type=ImageType.THUMB,
            path=url,
            provider=self.provider.instance_id,
            remotely_accessible=False,
        )
        return self.mass.metadata.get_image_url(image)

    def _household_line_ins(self) -> list[PlayerSource]:
        """
        Return the line-in of the speakers of the household, its own first.

        The line-in of another speaker is listed while something is connected to it, which is
        not known before that speaker reported it, or while it plays here.
        """
        others = (x for x in self._household_speakers() if x is not self)
        return [
            replace(
                PLAYER_SOURCE_MAP[SOURCE_LINE_IN],
                id=_line_in_source_id(speaker.protocol_id),
                owner_player_id=None if speaker is self else speaker.protocol_id,
            )
            for speaker in (self, *sorted(others, key=lambda x: x.display_name))
            if speaker._has_line_in
            and (
                speaker is self
                or speaker._line_in_connected
                or _line_in_source_id(speaker.protocol_id) == self._attr_active_source
            )
        ]


def _line_in_source_id(device_id: str) -> str:
    """Return the source id of the line-in of a speaker."""
    return f"{SOURCE_LINE_IN_OF}{device_id}"


def _line_in_device_id(source_id: str) -> str | None:
    """Return the speaker whose line-in a source id names, None for another source."""
    if source_id.startswith(SOURCE_LINE_IN_OF):
        return source_id.removeprefix(SOURCE_LINE_IN_OF)
    return None


def _playing_line_in(container: Container | None) -> str:
    """Return the source id of the line-in a group plays, by the speaker Sonos names for it."""
    # aiosonos does not declare the field yet
    device_id = cast("dict[str, Any]", container or {}).get("lineInSource")
    # without it, the line-in of no speaker in particular
    return _line_in_source_id(device_id) if device_id else SOURCE_LINE_IN


def _has_device_feature(discovery_info: SonosDiscoveryInfo, feature: str) -> bool:
    """
    Return whether a discovered speaker advertises a device feature.

    :param discovery_info: The discovery info of the speaker.
    :param feature: Name of the feature, as the speaker advertises it.
    """
    # deviceFeatures is not modeled in aiosonos
    features = cast("dict[str, Any]", discovery_info["device"]).get("deviceFeatures", [])
    return any(isinstance(x, dict) and x.get("name") == feature for x in features)
