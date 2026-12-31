"""AirPlay Player implementations."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import time
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption, ConfigValueType
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    ContentType,
    CrossfadeMode,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerOption, PlayerOptionType, PlayerOptionValueType
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import (
    ATTR_VOLUME_TARGET,
    CONF_PASSWORD,
    CONF_SYNC_ADJUST,
    OUTPUT_PROTOCOL_NATIVE,
    PlaybackMethod,
)
from music_assistant.controllers.streams.audio import overlay_active
from music_assistant.helpers.util import (
    get_ip_addresses_from_zeroconf,
    get_primary_ip_address_from_zeroconf,
    is_valid_mac_address,
)
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.models.player import (
    DeviceInfo,
    PlayerMedia,
)
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)
from music_assistant.models.setup_flow import AbortFlow
from music_assistant.models.troubleshoot import PROBLEM_OUT_OF_SYNC, TroubleshootProblem

from . import announce
from .constants import (
    AIRPLAY_AUTOMATIC_BUFFER_DEPTH_MS,
    AIRPLAY_BUFFER_DEPTHS_MS,
    AIRPLAY_DEFAULT_PORT,
    AIRPLAY_DISCOVERY_TYPE,
    AIRPLAY_HIRES_AUDIO_FORMATS,
    AIRPLAY_HIRES_FORMATS,
    AIRPLAY_HIRES_SAMPLE_RATES,
    AIRPLAY_NATIVE_START_VOLUME_PROVIDERS,
    AIRPLAY_NATIVE_VOLUME_REFRESH_TIMEOUT_S,
    AIRPLAY_PCM_FORMAT,
    AIRPLAY_REJOIN_ATTEMPT_DELAYS,
    AIRPLAY_VOLUME_DB_PER_POINT,
    AIRPLAY_VOLUME_ECHO_GRACE_S,
    AIRPLAY_VOLUME_MUTE,
    BASE_PLAYER_FEATURES,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_BUFFER_DEPTH,
    CONF_ENABLE_HIRES,
    CONF_ENCRYPTION,
    CONF_ENTRY_SYNC_ADJUST_AIRPLAY,
    CONF_HOMEPODS_ONLY,
    CONF_IGNORE_VOLUME,
    CONF_PAIR_NOW,
    CONF_PAIRING_PASSWORD,
    CONF_PAIRING_PIN,
    CONF_PASSWORD_INVALID,
    CONF_RAOP_CREDENTIALS,
    CONF_STORED_VOLUME,
    CONF_STREAMING_MODE,
    FALLBACK_VOLUME,
    LEGACY_PAIRING_BIT,
    PAIRING_PIN_FORMAT,
    PASSWORD_BIT,
    PIN_REQUIRED,
    RAOP_DEFAULT_PORT,
    RAOP_DISCOVERY_TYPE,
    STREAMING_MODE_AP2_COMPAT,
    STREAMING_MODE_AP2_NTP,
    STREAMING_MODE_AP2_PTP,
    STREAMING_MODE_AUTO,
    STREAMING_MODE_RAOP,
    StreamingProtocol,
)
from .helpers import (
    SetKind,
    airplay_volume_to_samsung_level,
    convert_airplay_volume,
    default_buffer_depth,
    default_hires_enabled,
    get_decoded_property,
    get_protocol_id,
    get_sync_offset_ms,
    is_homepod,
    is_macos_device,
    is_samsung,
    level_to_stored_volume,
    parse_airplay_features,
    parse_set_membership,
    player_id_to_mac_address,
    probe_receiver_info,
    samsung_level_to_airplay_volume,
    supports_airplay2,
)
from .stream_session import AirPlayStreamSession

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.config_entries import PlayerConfig
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant.models.player import Player
    from music_assistant.models.setup_flow import SetupSession

    from .helpers import SetMembership
    from .pairing import AirPlayPairing
    from .provider import AirPlayProvider
    from .speaker import AirPlaySpeaker
    from .stream import AirPlayStream

# Docker bridge subnet, sometimes wrongly advertised via mDNS by containerized devices.
_DOCKER_SUBNET = ipaddress.ip_network("172.17.0.0/16")


def _native_start_volume_db(domain: str, level: int) -> float:
    """
    Return the AirPlay volume (dB) a session starts at for a native level.

    :param domain: Domain of the provider of the native start protocol, a key of
        AIRPLAY_NATIVE_START_VOLUME_PROVIDERS.
    :param level: The native level, 0 to 100.
    """
    if level <= 0:
        return AIRPLAY_VOLUME_MUTE
    points_below = AIRPLAY_NATIVE_START_VOLUME_PROVIDERS[domain]
    return (level - points_below - 100) * AIRPLAY_VOLUME_DB_PER_POINT


class AirPlayPlayer(PlayerProtocol):
    """Base implementation shared by all AirPlay players."""

    def __init__(
        self,
        provider: AirPlayProvider,
        protocol_id: str,
        raop_discovery_info: AsyncServiceInfo | None,
        airplay_discovery_info: AsyncServiceInfo | None,
        address: str,
        display_name: str,
        manufacturer: str,
        model: str,
        initial_volume: int = FALLBACK_VOLUME,
        is_local_shairport: bool = False,
    ) -> None:
        """Initialize AirPlayPlayer."""
        self.raop_discovery_info = raop_discovery_info
        self.airplay_discovery_info = airplay_discovery_info
        self._is_local_shairport = is_local_shairport
        # Audio formats the receiver advertises, learned from its /info response;
        # zero until that lands (or when the device publishes no format tables).
        self.advertised_audio_formats = 0
        # Whether the receiver can be sent AAC: what its /info response lists, then what the
        # binary reports of the streams it played. None while neither told.
        self.aac_supported: bool | None = None
        self._attr_enabled_by_default = not is_macos_device(manufacturer, model)
        super().__init__(provider, protocol_id)
        self.address = address
        self.stream: AirPlayStream | None = None
        # Serializes the two paths that can put a cliairplay process on this
        # receiver (the native stream session and the Sendspin bridge), from the
        # moment either decides to displace what is published until it publishes
        # its own stream. Two processes on one receiver reset each other's RTSP
        # channel and both sessions die. Always taken INSIDE self._lock, never
        # around it: play_media holds self._lock across the whole session start,
        # which takes this lock for every member.
        self.stream_spawn_lock = asyncio.Lock()
        self.last_command_sent = 0.0
        self._volume_reports_ignored_until = 0.0
        self._lock = asyncio.Lock()
        self._transitioning = False  # Set during stream replacement to ignore stale DACP messages
        # the speakers of the set this device carries whose old players were reported
        self._reported_speaker_ids: set[str] = set()
        # set when the _airplay._tcp record said goodbye, until a fresh one arrives
        self._airplay_record_gone = False
        self._rejoin_task: asyncio.Task[None] | None = None
        # the group player the re-join goes back to, if any
        self._rejoin_group_id: str | None = None
        # set when the device announces itself on the network
        self._announced = asyncio.Event()
        # the streaming mode in which the device did not answer the PTP clock of its last stream,
        # so it played silence; None when it answered
        self.ptp_clock_stalled_mode: str | None = None
        # Set (static) player attributes
        self._attr_name = display_name
        self._attr_available = True
        mac_address = player_id_to_mac_address(protocol_id)
        self._attr_device_info = DeviceInfo(
            model=model,
            manufacturer=manufacturer,
        )
        # Only add MAC address if it's valid (not 00:00:00:00:00:00)
        if is_valid_mac_address(mac_address):
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, address)
        self._attr_device_info.add_identifier(IdentifierType.AIRPLAY_ID, protocol_id)
        self._attr_volume_level = initial_volume
        self._attr_can_group_with = {provider.instance_id}

    @property
    def type(self) -> PlayerType:
        """Return the type of the player: multi-channel for a set of more than one speaker."""
        if self._carries_speaker_pair:
            return PlayerType.MULTI_CHANNEL
        return super().type

    @property
    def channel_layout(self) -> ChannelLayout | None:
        """Return how the speakers of a set of more than one speaker are laid out."""
        if self._carries_speaker_pair:
            return ChannelLayout.STEREO
        return super().channel_layout

    @property
    def name(self) -> str | None:
        """Return the name of the player: the room for a set."""
        if (membership := self.set_membership) and membership.position == 0 and membership.name:
            return membership.name
        return super().name

    @property
    def protocol(self) -> StreamingProtocol:
        """Get the streaming protocol to use/prefer for this player."""
        # AirPlay 2 whenever the device can speak it and RAOP is not being forced;
        # RAOP for legacy receivers (or when the RAOP streaming mode is set).
        if self._is_airplay2_capable and self.streaming_mode != STREAMING_MODE_RAOP:
            return StreamingProtocol.AIRPLAY2
        return StreamingProtocol.RAOP

    @property
    def streaming_mode(self) -> str:
        """
        Return the effective per-player streaming mode.

        Automatic unless the (advanced) streaming-mode setting pins a lane the
        device actually offers; a stored value the device no longer advertises
        falls back to Automatic rather than forcing an impossible route. On
        Automatic, an AirPlay 2 shairport-sync receiver on this host uses
        compatibility mode, as it cannot share the PTP ports with this server.
        """
        value = str(self.settings.get_value(CONF_STREAMING_MODE, STREAMING_MODE_AUTO))
        offered = {option.value for option in self.streaming_mode_options}
        if value not in offered:
            value = STREAMING_MODE_AUTO
        if (
            value == STREAMING_MODE_AUTO
            and self._is_local_shairport
            and STREAMING_MODE_AP2_COMPAT in offered
        ):
            return STREAMING_MODE_AP2_COMPAT
        return value

    @property
    def streaming_mode_options(self) -> list[ConfigValueOption]:
        """
        Return the streaming-mode options this device can actually offer.

        Every option is an escape from the automatic AirPlay 2 route, gated on
        the device's own advertisements: the AirPlay 2 lanes need AirPlay 2
        capability (PTP timing additionally needs the SupportsPTP bit), and
        legacy RAOP needs an advertised _raop service to fall back to. A
        RAOP-only device has no alternative lane and keeps Automatic only,
        which hides the entry entirely.
        """
        options = [ConfigValueOption(STREAMING_MODE_AUTO, "Automatic (recommended)")]
        if not self._is_airplay2_capable:
            return options
        features = parse_airplay_features(self._advertised_features)
        if (features >> 41) & 1:
            options.append(ConfigValueOption(STREAMING_MODE_AP2_PTP, "AirPlay 2 - PTP timing"))
        options.append(ConfigValueOption(STREAMING_MODE_AP2_NTP, "AirPlay 2 - NTP timing"))
        options.append(
            ConfigValueOption(STREAMING_MODE_AP2_COMPAT, "AirPlay 2 - compatibility mode")
        )
        if self.raop_discovery_info is not None:
            options.append(ConfigValueOption(STREAMING_MODE_RAOP, "AirPlay 1 (RAOP)"))
        return options

    @property
    def protocol_override(self) -> StreamingProtocol | None:
        """
        Return the user-forced streaming protocol, or None for automatic selection.

        Only the RAOP streaming mode forces the protocol outright; the AirPlay 2
        modes stay on the AirPlay 2 protocol and pin the flow/timing through the
        binary's --protocol/--timing arguments instead. Otherwise the cliairplay
        binary resolves the route itself from the mDNS TXT records (--protocol
        auto) and the ``protocol`` property above only reflects MA's own planning
        heuristic (timing, ports).
        """
        if self.streaming_mode == STREAMING_MODE_RAOP:
            return StreamingProtocol.RAOP
        return None

    @property
    def buffer_depth_ms(self) -> int:
        """Return how deep the receiver queue (ms) is set on the AirPlay 2 route, 0 for automatic."""
        # Automatic resolves through the same device-family table that seeds the default of
        # the setting, so selecting it never downgrades a device
        return (
            cast("int", self.settings.get_value(CONF_BUFFER_DEPTH) or 0)
            or self._family_buffer_depth
        )

    @property
    def hires_playback_enabled(self) -> bool:
        """Return if 24-bit hi-res playback is possible and enabled for this player."""
        if self.carries_set:
            # the toggle of a set decides for all of its speakers, as far as their route allows
            endpoints = self.endpoints
            return (
                bool(endpoints)
                and self._hires_enabled_here
                and all(endpoint._hires_route for endpoint in endpoints)
            )
        return self._hires_enabled_here

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """
        Return ALAC, in its 24 bit sample rates while hi-res playback is enabled, and AAC.

        AAC only when every device the player is heard on can be sent it.
        """
        base_pair = (AIRPLAY_PCM_FORMAT.sample_rate, AIRPLAY_PCM_FORMAT.bit_depth)
        # Both 24-bit rates, also for a receiver that lists one: every member
        # converts the shared session audio to its own stream format (see
        # get_stream_pcm_format), and a narrower list could leave a group without
        # a common rate.
        formats = playable_formats_for(
            (ContentType.ALAC,),
            AIRPLAY_HIRES_SAMPLE_RATES if self.hires_playback_enabled else [base_pair],
        )
        if (endpoints := self.endpoints) and all(endpoint._takes_aac for endpoint in endpoints):
            formats += playable_formats_for((ContentType.AAC,), [base_pair])
        return formats

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the playable formats hold the sample rates the player plays."""
        return True

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: the audio is pushed to it."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio is pushed to it over RAOP or AirPlay 2."""
        return False

    @property
    def follows_source_play_times(self) -> bool:
        """Return True: a live source plays at the play times it gives."""
        return True

    @property
    def keeps_live_source_reserve(self) -> bool:
        """Return True: the session keeps a live source at a fixed lead."""
        return True

    @property
    def needs_setup(self) -> bool:
        """Return if the player needs setup."""
        # A stored password satisfies password protection on its own (the binary
        # authenticates with it directly; stored credentials are only its
        # fallback), so the password side is fully covered by the check above.
        if self.needs_password_setup:
            return True
        if self.homepods_only:
            # only the speakers of the set play, and they take no pairing
            return False
        if self._requires_pin_pairing():
            # Credentials for either protocol keep the player usable: the binary
            # picks the best route for the credentials it has. Re-running the setup
            # flow from the player settings offers replacing a stored pairing.
            if not (
                self.get_setup_value(CONF_AIRPLAY_CREDENTIALS)
                or self.get_setup_value(CONF_RAOP_CREDENTIALS)
            ):
                return True
        return False

    @property
    def setup_reason(self) -> str | None:
        """Return why the player needs setup, or None when it is ready to use."""
        if not self.needs_setup:
            return None
        return "password_required" if self.needs_password_setup else "pairing_required"

    @property
    def password_required(self) -> bool:
        """Return if the device announces that it is password protected."""
        # Two announcement forms, verified against live devices (including Apple
        # TVs, which raise the password bit only while a password is actually
        # set): receivers publish the password bit in sf/flags and/or the classic
        # pw boolean. Enforcement can also exist WITHOUT any announcement (stale
        # TXT after the password was enabled); that case is caught at connect
        # time via password_invalid.
        # the speakers of a set connect with the password stored on the set
        if any(speaker.password_required for speaker in self.speakers):
            return True
        if self.homepods_only:
            # the device of the set is left out of its sessions
            return False
        return self._announces_password()

    @property
    def password_invalid(self) -> bool:
        """Return if the device rejected the stored password on its last connect."""
        return bool(
            self.mass.config.get_protocol_value(self.protocol_id, CONF_PASSWORD_INVALID, False)
        )

    @property
    def needs_password_setup(self) -> bool:
        """Return if the device password still has to be entered through the setup flow."""
        # The password is only ever entered through the setup flow, so both a
        # device that announces password protection without one stored and a
        # password the device rejected must send the user back into that flow.
        if self.password_invalid:
            return True
        return self.password_required and not self.settings.get_value(CONF_PASSWORD)

    def set_password_invalid(self, invalid: bool) -> None:
        """
        Persist (or clear) the marker that the device rejected the stored password.

        :param invalid: True when the device rejected the password, False once a
            connect succeeded or a new password was stored.
        """
        if self.password_invalid == invalid:
            # keeps a successful connect from writing the config on every stream
            return
        self.mass.config.set_protocol_value(self.protocol_id, CONF_PASSWORD_INVALID, invalid)
        # needs_setup/setup_reason are part of the player's own state inputs, so a
        # plain update publishes the (dis)appeared setup action to the clients.
        self.update_state()

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of this player."""
        # PAUSE is always advertised, including while synced. This keeps the AirPlay
        # player itself as the pause control target so pause() can decide what to do:
        # a true pause for a single player, or a full session stop for a sync group
        # (see pause()). If PAUSE were dropped while grouped, the players controller
        # could fall through to a linked native player's pause (e.g. a Sonos acting as
        # an AirPlay receiver), which only pauses the sync leader while the other
        # members keep playing.
        features = {*BASE_PLAYER_FEATURES, PlayerFeature.PAUSE}
        # An announcement is mixed into the audio the player is already rendering, so
        # the feature is only offered while there is live playback to mix into. Without
        # it the players controller plays the announcement its own way, which leaves
        # the device to whatever else may be streaming to it.
        if not self.has_live_audio:
            features.discard(PlayerFeature.PLAY_ANNOUNCEMENT)
        if self.carries_home_theater:
            features.add(PlayerFeature.OPTIONS)
        return features

    @property
    def options(self) -> UniqueList[PlayerOption]:
        """Return the options of the player: for a set, whether it plays on its speakers only."""
        if not self.carries_home_theater:
            return super().options
        return UniqueList(
            [
                PlayerOption(
                    key=CONF_HOMEPODS_ONLY,
                    name="Play on HomePods only",
                    type=PlayerOptionType.BOOLEAN,
                    value=self.homepods_only,
                    translation_owner=self.translation_owner,
                )
            ]
        )

    @property
    def has_live_audio(self) -> bool:
        """Return True if the player is rendering audio an announcement can mix into."""
        if self.playback_state != PlaybackState.PLAYING:
            return False
        for endpoint in self.endpoints:
            stream = endpoint.stream
            if stream is None or stream.superseded:
                # A stream handed to a teardown stays published until its process is
                # off the receiver, and a clip mixed into it dies with it.
                continue
            if stream.running and stream.connected:
                return True
        return False

    @property
    def announcement_features(self) -> set[AnnouncementFeature]:
        """
        Return how the player announces: the clip is mixed into live audio at the given level.

        The start is lined up with the other members of a group announcement only while
        the player plays in a stream session; a Sendspin-bridged player has none.
        """
        features = {AnnouncementFeature.SUPPORTS_VOLUME, AnnouncementFeature.APPLIES_VOLUME}
        if announce.announce_session(self) is not None:
            features.add(AnnouncementFeature.COORDINATES_START)
        return features

    @property
    def can_group_with(self) -> set[str]:
        """
        Return the protocol IDs of the AirPlay players this player can group with.

        RAOP and AP2 players can group with other RAOP and/or AP2 players.
        """
        prov = cast("AirPlayProvider", self.provider)
        return {
            p.protocol_id
            for p in prov.get_players()
            # a protocol that still waits for its player is no group member yet
            if p.available and p.player is not None and p.protocol_id != self.protocol_id
        }

    @property
    def native_grouping_requires_own_stream(self) -> bool:
        """Return True: members are attached to this player's own stream session."""
        return True

    @property
    def live_session_members(self) -> list[str]:
        """Return the id's of the players the running stream session feeds."""
        # group membership is bookkeeping that outlives the session: a member can be
        # dropped from the session (write failures) or never make it in (a refused
        # late join) while still being listed as part of the group, and without a
        # session there is nobody to render with at all
        if session := self.session or self._lost_session:
            # a speaker of a set is in the session for its set
            return list(
                dict.fromkeys(
                    owner.protocol_id
                    for x in session.sync_clients
                    if x.stream and x.stream.running and (owner := x.owner)
                )
            )
        return []

    @property
    def can_hand_over_session(self) -> bool:
        """Return True: the stream session plays on for its members when its leader leaves."""
        return True

    @property
    def session(self) -> AirPlayStreamSession | None:
        """Return the stream session that carries this player's playback, None without one."""
        for endpoint in self.session_endpoints:
            if endpoint.stream and endpoint.stream.running:
                return endpoint.stream.session
        return None

    @property
    def owner(self) -> AirPlayPlayer | None:
        """Return the protocol this player plays for: itself, or the set it is a speaker of."""
        return self

    @property
    def set_membership(self) -> SetMembership | None:
        """Return the place of this device in a set of devices that plays as one player, if any."""
        membership = parse_set_membership(self.airplay_discovery_info)
        if membership is not None and membership.kind == SetKind.STEREO_PAIR:
            # the records of a pair tell no roles: which HomePod carries it is decided once
            position = cast("AirPlayProvider", self.provider).get_pair_position(
                self.protocol_id, membership.set_id
            )
            return replace(membership, position=position)
        return membership

    @property
    def carries_set(self) -> bool:
        """Return whether this device carries a set of speakers that plays as one player."""
        return (membership := self.set_membership) is not None and membership.position == 0

    @property
    def carries_home_theater(self) -> bool:
        """Return whether this device is an Apple TV that carries a home theater set."""
        return (
            (membership := self.set_membership) is not None
            and membership.position == 0
            and membership.kind == SetKind.HOME_THEATER
        )

    @property
    def speakers(self) -> list[AirPlaySpeaker]:
        """Return the available speakers of the set this device carries, by position."""
        if (membership := self.set_membership) is None or membership.position != 0:
            return []
        return cast("AirPlayProvider", self.provider).get_set_speakers(membership.set_id)

    @property
    def endpoints(self) -> list[AirPlayPlayer]:
        """Return the players whose audio is heard when this player plays in a stream session."""
        # a home theater set is heard on its speakers, whatever its Apple TV is fed
        if self.carries_home_theater:
            return list(self.speakers)
        return [self, *self.speakers]

    @property
    def silent_member(self) -> AirPlayPlayer | None:
        """
        Return the device that joins the stream sessions of this player without being heard.

        That is the Apple TV of a set, which shows what plays and takes the commands of its
        remote, unless the set plays on its speakers only. None for every other player.
        """
        if self.carries_home_theater and not self.homepods_only:
            return self
        return None

    @property
    def session_endpoints(self) -> list[AirPlayPlayer]:
        """Return every player that can carry a part of this player's playback in a session."""
        return list(dict.fromkeys([*self.endpoints, self]))

    @property
    def renders_audio(self) -> bool:
        """Return whether the audio this device is fed in a stream session is heard."""
        # an Apple TV never passes a stream on to the speakers of its set
        return not self.carries_home_theater

    @property
    def homepods_only(self) -> bool:
        """Return whether a set plays on its speakers only, without a session to its Apple TV."""
        return self.carries_home_theater and bool(
            self.mass.config.get_protocol_value(self.protocol_id, CONF_HOMEPODS_ONLY, False)
        )

    @property
    def settings(self) -> PlayerConfig:
        """Return the config whose AirPlay settings apply to the streams of this player."""
        return self.config

    @property
    def sync_offset_ms(self) -> int:
        """Return how much later than the group this player is commanded to play, in ms."""
        return get_sync_offset_ms(self.settings)

    @property
    def device_password(self) -> str | None:
        """Return the password to connect to the device with, None without one."""
        password = self.settings.get_value(CONF_PASSWORD)
        return str(password) if password else None

    @property
    def output_plan_protocol_id(self) -> str:
        """Return the id of the protocol whose output settings (such as DSP) apply to its audio."""
        return self.protocol_id

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the given player (if any)."""
        # Pairing/credentials are no longer config entries: they are collected by the
        # interactive setup flow (run_setup_flow) and stored in the player's setup_data.
        base_entries: list[ConfigEntry] = []

        # Effective RAOP state from the current (stored) streaming mode, so the
        # RAOP-only entries show/hide consistently with it.
        is_raop = self.protocol == StreamingProtocol.RAOP

        # Streaming-mode escape hatch: a per-device pin of the protocol/timing
        # lane for receivers whose automatic route misbehaves. Hidden rather
        # than omitted when the device has no lane to choose (such as before its
        # _airplay record arrives): an entry absent from the registration-time
        # config parse would drop the user's stored value until the next save.
        mode_options = self.streaming_mode_options
        base_entries.append(
            ConfigEntry(
                key=CONF_STREAMING_MODE,
                type=ConfigEntryType.STRING,
                options=mode_options,
                default_value=STREAMING_MODE_AUTO,
                hidden=len(mode_options) < 2,
                category="protocol_generic",
                advanced=True,
                requires_reload=True,
            )
        )

        # 24-bit toggle, on by default when the device lists 24-bit support (see
        # _hires_default_enabled) and switchable by hand for a receiver that
        # renders it without listing it. Hidden rather than omitted on a route
        # that cannot carry 24-bit: an entry absent from the registration-time
        # config parse would drop the user's stored value until the next save.
        base_entries.append(
            ConfigEntry(
                key=CONF_ENABLE_HIRES,
                type=ConfigEntryType.BOOLEAN,
                default_value=self._hires_default_enabled,
                hidden=not self._hires_route,
                category="protocol_generic",
                requires_reload=True,
            )
        )

        # Regular AirPlay config entries
        base_entries += [
            CONF_ENTRY_SYNC_ADJUST_AIRPLAY,
            ConfigEntry(
                key=CONF_ENCRYPTION,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                hidden=not is_raop,
                category="protocol_generic",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_PASSWORD,
                type=ConfigEntryType.SECURE_STRING,
                default_value=None,
                required=False,
                # Storage (and encryption) vehicle only: the device password is
                # entered through the setup flow, which is also what a wrong
                # password sends the user back to. A hidden entry keeps its stored
                # value across config saves (the frontend never submits it).
                hidden=True,
                category="protocol_generic",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_IGNORE_VOLUME,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                category="protocol_generic",
                advanced=True,
            ),
            # Receiver-queue depth presets. The range reaches past the standard
            # 2 s receiver buffer because that figure is only what the binary
            # assumes for a device that reports no window of its own, and the
            # deepest starving devices ask for more than the assumption. The
            # default comes from the device-family table, and Automatic resolves
            # through that same table at stream time, so selecting it never
            # downgrades an affected device.
            ConfigEntry(
                key=CONF_BUFFER_DEPTH,
                type=ConfigEntryType.INTEGER,
                options=[ConfigValueOption(depth) for depth in (0, *AIRPLAY_BUFFER_DEPTHS_MS)],
                default_value=self._family_buffer_depth,
                category="protocol_generic",
                advanced=True,
                requires_reload=True,
            ),
        ]

        return base_entries

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the problems the troubleshooter offers for a player playing through AirPlay."""
        problems = [TroubleshootProblem(PROBLEM_OUT_OF_SYNC, settings={CONF_SYNC_ADJUST: None})]
        if len(self.streaming_mode_options) > 1 and any(
            # the speakers of a set play with the streaming mode of their set
            endpoint.ptp_clock_stalled_mode == endpoint.streaming_mode
            for endpoint in self.endpoints
        ):
            # no buffer helps a speaker that does not follow the clock; which other streaming
            # mode works depends on the device, so the user picks it
            problems.append(
                TroubleshootProblem("ptp_clock_stalled", settings={CONF_STREAMING_MODE: None})
            )
        # the buffer depth applies to the AirPlay 2 route only
        elif (
            self.protocol == StreamingProtocol.AIRPLAY2
            and (deeper_depth := self._deeper_buffer_depth) is not None
        ):
            problems.append(
                TroubleshootProblem(
                    "silent_while_playing", settings={CONF_BUFFER_DEPTH: deeper_depth}
                )
            )
        return problems

    async def run_setup_flow(self, session: SetupSession) -> None:
        """
        Run the interactive setup flow for this AirPlay player (streaming pairing).

        :param session: The setup flow session used to interact with the user.
        """
        collected: dict[str, ConfigValueType] = {}
        await self._run_streaming_pairing(session, collected)
        await session.finish(collected)

    async def stop(self) -> None:
        """Send STOP command to player."""
        # an explicit stop (including power-off routed as stop) is user intent:
        # drop any pending automatic re-join
        self.cancel_group_rejoin()
        async with self._lock:
            await self._stop_locked()

    async def play(self) -> None:
        """Handle PLAY (unpause) command on the player."""
        session = self.session
        if self.group_members or self.synced_to or (session and session.parked):
            # Grouped pause parks the whole session (standby); unpausing one
            # member cannot restart the group in sync, and a parked member is
            # held with nothing being fed until a re-anchor - which ACTION=PLAY
            # does not carry, so it would report playback over silence. The park
            # outlives the group, so a player left alone by an ungroup is keyed
            # on the park itself, not on its membership. Resume via the queue
            # instead: play_media flushes and re-anchors every parked member at
            # one shared instant. The queue belongs to the player, which can also
            # carry a native protocol (for example Sonos).
            active_queue = self.mass.players.get_active_queue(self.player) if self.player else None
            if active_queue is None:
                raise PlayerCommandFailed(
                    f"Cannot resume AirPlay player {self.display_name} without an active queue"
                )
            await self.mass.player_queues.resume(active_queue.queue_id, fade_in=False)
            return
        async with self._lock:
            if self.stream and self.stream.running:
                if await self.stream.send_cli_command("ACTION=PLAY"):
                    # Resuming re-anchors playout; the binary zeroes its own
                    # re-anchor total on resume, so drop the tracked shift to
                    # keep the server and binary baselines aligned.
                    self.stream.reset_reanchor_shift()

    async def pause(self) -> None:
        """Send PAUSE command to player."""
        # a set plays in a session of its speakers, which parks like a group
        if self.group_members or self.synced_to or self.carries_set:
            # A broadcast pause cannot keep independent member processes
            # sample-aligned on resume. Instead the session is parked: every
            # member stalls but keeps its connection (and remote control), and
            # the queue's resume flushes and re-anchors over the live
            # connections — the same coordinated warm restart as seek/next.
            if (session := self.session) and await session.standby():
                return
            # Some member no longer has a live connection: full stop and let
            # the queue controller resume from the saved position.
            self.logger.debug("Sync group cannot be parked, using STOP instead of PAUSE")
            await self.stop()
            return

        async with self._lock:
            if not self.stream or not self.stream.running:
                return
            await self.stream.send_cli_command("ACTION=PAUSE")

    async def hold(self) -> None:
        """
        Park the session while what the player plays is paused, keeping its speakers connected.

        The next play_media plays on over the same connections. A speaker that lost its
        connection is stopped instead.
        """
        if (session := self.session) and await session.standby():
            return
        await self.stop()

    async def resync_live_source(self, get_position: Callable[[], float | None]) -> None:
        """
        Play on from what a live source delivers now, at its new position.

        A player that cannot re-anchor after dropping the queued audio is stopped:
        it would otherwise stay silent while it reports playing.

        :param get_position: Returns the source's position now, in seconds, or None
            when the source does not play.
        """
        # what plays now: media started while this waits for the lock (another source) is left alone
        media = self.session.media if self.session else None
        # serialised with play_media, stop and group changes, which reshape the session
        async with self._lock:
            if (session := self.session) is None or session.media is not media:
                return
            # read only now: waiting for the lock (a start in progress) moves it on
            if (position := get_position()) is None:
                return
            try:
                await session.resync_live(round(position * 1000))
            except PlayerCommandFailed as err:
                if self.session is session and session.media is media:
                    self.logger.error("%s; stopping the player", err)
                    await self._stop_locked()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on given player."""
        # the player is being (re)purposed on purpose: drop any pending
        # automatic re-join left over from an unexpected stream loss
        self.cancel_group_rejoin()
        async with self._lock:
            if self.synced_to:
                # this should not happen, but guard anyways
                raise RuntimeError("Player is synced")
            if not self.endpoints:
                raise PlayerCommandFailed(
                    f"None of the speakers of {self.display_name} can be reached"
                )
            self._attr_current_media = media

            clients = self._get_sync_clients()
            sync_clients = [endpoint for client in clients for endpoint in client.endpoints]
            # a set renders on its speakers with its own output settings (such as DSP)
            session_pcm_format = await self._get_session_pcm_format(
                list(dict.fromkeys([*clients, *sync_clients])), media
            )

            # Ignore stale DACP messages (like prevent-playback) from the old CLI
            # process while the stream is being (re)established. The finally clears
            # it even if replace/stop/start raises, so the flag never sticks and
            # leaves the player deaf to future prevent-playback messages.
            self._transitioning = True
            try:
                # Warm path: a live, compatible session absorbs the new media via a
                # flush-refill in place (seek/next never pays the reconnect cost).
                if (session := self.session) and session.can_replace(
                    sync_clients, session_pcm_format
                ):
                    audio_source = self.mass.streams.get_stream(
                        media, session_pcm_format, self.protocol_id
                    )
                    if await session.replace(audio_source, media):
                        # A seek changes no media identity, so the identity-driven
                        # metadata callback stays silent and receivers would show
                        # a stale Now Playing position; nudge every member once
                        # the queue position has settled.
                        for member in session.sync_clients:
                            self.mass.call_later(
                                1,
                                member.on_player_media_updated,
                                task_id=f"player_media_updated_{member.protocol_id}",
                            )
                        return
                    # warm replacement failed; fall through to a cold restart

                # Cold path: stop any existing stream and set up from scratch. The
                # publication is left in place: the new session's _start_client
                # stops and replaces whatever is published under the spawn lock, so
                # that teardown stays the only place a publication is dropped.
                if session := self.session:
                    await session.stop()

                # select audio source
                audio_source = self.mass.streams.get_stream(
                    media, session_pcm_format, self.protocol_id
                )

                # setup StreamSession for player (and its sync childs if any)
                provider = cast("AirPlayProvider", self.provider)
                stream_session = AirPlayStreamSession(
                    provider,
                    sync_clients,
                    session_pcm_format,
                    media,
                )
                await stream_session.start(audio_source)
            except AudioSourceRefusedError:
                # the streams controller logs the refusal and takes the source off the player
                pass
            finally:
                self._transitioning = False

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """
        Play an announcement natively, mixed over the audio the player is rendering.

        :param announcement: Details of the announcement that needs to be played.
        :param volume_level: Optional volume level for the announcement.
        """
        # The lock windows live inside the orchestration: the dispatch decision and
        # the arming hold self._lock like play_media does, while the multi-second
        # clip waits run outside it (see announce.py).
        await announce.play_announcement(self, announcement, volume_level)

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command to given player."""
        # Record before sending: the connect-time volume push reads this attribute,
        # so a send that suspends first would let that push send the stale level.
        self._attr_volume_level = volume_level
        await self._send_volume_command(self.volume_command(volume_level))
        self.update_state()
        self._sync_bridge_volume()
        # store last state in playerconfig
        self._store_volume(volume_level)

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME_MUTE command on the player."""
        self._attr_volume_muted = muted
        volume = 0 if muted else (self.volume_level or 0)
        await self._send_to_streams(self.volume_command(volume))
        self.update_state()
        self._sync_bridge_volume()

    async def set_option(self, option_key: str, option_value: PlayerOptionValueType) -> None:
        """
        Handle SET_OPTION command on the player.

        :param option_key: The key of the PlayerOption.
        :param option_value: The new value of the PlayerOption.
        """
        if option_key != CONF_HOMEPODS_ONLY or not self.carries_home_theater:
            raise PlayerCommandFailed(f"Option {option_key} can not be set on {self.display_name}")
        self.mass.config.set_protocol_value(
            self.protocol_id, CONF_HOMEPODS_ONLY, bool(option_value)
        )
        if session := self.session:
            # the music goes on: only whether the device of the set takes part in it changes
            if self.silent_member is None:
                await session.remove_silent_member(
                    self, rejoin=False, reason="set plays on its speakers only"
                )
            else:
                session.add_silent_member(self)
        cast("AirPlayProvider", self.provider).bridge_manager.update_endpoints(self.protocol_id)
        # the player compares the reported option lists, which this option is not part of
        self.update_state(force_update=True)

    async def set_members(  # noqa: C901, PLR0912
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        :param player_ids_to_add: Protocol ids of the AirPlay players to add.
        :param player_ids_to_remove: Protocol ids of the AirPlay players to remove.
        """
        async with self._lock:
            if self.synced_to:
                # this should not happen, but guard anyways
                raise RuntimeError("Player is synced, cannot set members")
            if not player_ids_to_add and not player_ids_to_remove:
                # nothing to do
                return

            stream_session = self.session
            # handle removals first
            if player_ids_to_remove:
                if self.protocol_id in player_ids_to_remove:
                    # Callers only ask for this leader alone or for the whole group at once.
                    # A partial self+subset removal would need the other requested members
                    # released here as well, instead of returning right after the leader.
                    remaining_members = [
                        member_id
                        for member_id in self._attr_group_members
                        if member_id != self.protocol_id and member_id not in player_ids_to_remove
                    ]
                    if remaining_members and (session := stream_session or self._lost_session):
                        # Members stay behind: remove only this leader client,
                        # the session continues for the remaining players
                        for endpoint in self.session_endpoints:
                            await session.remove_client(
                                endpoint, reason="leader removed from group"
                            )
                        # the members that play on got no play command for this session,
                        # so they take its media from the session itself
                        for member_id in remaining_members:
                            if member := self.provider.get_protocol(member_id):
                                member._attr_current_media = session.media
                    elif stream_session:
                        # The whole group is being removed, tear the session down
                        await stream_session.stop()
                    self._attr_group_members = []
                    self.update_state()
                    return

                for child_player in self._get_sync_clients():
                    if child_player.protocol_id in player_ids_to_remove:
                        # update group_members first to prevent race conditions
                        # where a concurrent play_media could re-include this player
                        if child_player.protocol_id in self._attr_group_members:
                            self._attr_group_members.remove(child_player.protocol_id)
                        for endpoint in child_player.session_endpoints:
                            if stream_session:
                                await stream_session.remove_client(
                                    endpoint, reason="child removed from group"
                                )
                            elif endpoint.stream and endpoint.stream.running:
                                # leader's stream is no longer running but child still has
                                # an active stream - stop it directly
                                await endpoint.stream.stop(force=True)

                # If group leader is left alone after removals, clear the group_members list
                if (
                    self._attr_group_members
                    and len(self._attr_group_members) == 1
                    and self.protocol_id in self._attr_group_members
                ):
                    self._attr_group_members = []

            # handle additions
            active_output = self.player.active_output_protocol if self.player else None
            for protocol_id in player_ids_to_add or []:
                if protocol_id == self.protocol_id or protocol_id in self.group_members:
                    # nothing to do: player is already part of the group
                    continue
                child_player_to_add: AirPlayPlayer | None = cast(
                    "AirPlayPlayer | None", self.provider.get_protocol(protocol_id)
                )
                if not child_player_to_add:
                    # should not happen, but guard against it
                    continue

                # ensure the child does not have an existing stream session active
                if child_player_to_add := cast(
                    "AirPlayPlayer | None", self.provider.get_protocol(protocol_id)
                ):
                    for endpoint in child_player_to_add.session_endpoints:
                        if (
                            child_player_to_add.playback_state == PlaybackState.PAUSED
                            and endpoint.stream
                        ):
                            # Stop the paused stream to avoid a deadlock situation
                            await endpoint.stream.stop()
                    if (
                        child_session := child_player_to_add.session
                    ) and child_session != stream_session:
                        for endpoint in child_player_to_add.session_endpoints:
                            await child_session.remove_client(
                                endpoint, reason="moving to different session"
                            )

                # add new child to the existing stream (RAOP or AirPlay2) session (if any)
                self._attr_group_members.append(protocol_id)
                if stream_session and child_player_to_add is not None:
                    # Skip add_client if the player is already streaming in this session
                    # (e.g. after a dynamic leader switch where the stream continues).
                    # The device of a set that is not heard joins after its speakers.
                    for endpoint in child_player_to_add.endpoints:
                        if endpoint not in stream_session.sync_clients:
                            await stream_session.add_client(endpoint)
                            if endpoint not in stream_session.sync_clients:
                                # a set plays on all of its speakers or not at all
                                break
                elif active_output not in (None, OUTPUT_PROTOCOL_NATIVE, self.protocol_id):
                    # Members can only be attached to this player's own stream session, which
                    # does not exist while it renders through one of its output protocols.
                    self.logger.warning(
                        "%s joined the group of %s while that player renders through another "
                        "output protocol: there is no stream session to join, so it stays silent",
                        child_player_to_add.display_name if child_player_to_add else protocol_id,
                        self.display_name,
                    )

            # Ensure group leader includes itself in group_members when it has members
            # This is required for the synced_to property to work correctly
            if self._attr_group_members and self.protocol_id not in self._attr_group_members:
                self._attr_group_members.insert(0, self.protocol_id)

            # always update the state after modifying group members
            self.update_state()

    @property
    def ignore_volume_reports(self) -> bool:
        """Return True if the device's own volume reports must not be acted on."""
        return bool(
            self.volume_echo_pending
            or self.settings.get_value(CONF_IGNORE_VOLUME)
            or self.device_info.manufacturer.lower() == "apple"
        )

    @property
    def volume_echo_pending(self) -> bool:
        """Return whether the device may still echo back a level we sent ourselves."""
        return self._volume_reports_ignored_until > time.time()

    def suppress_volume_reports(self, seconds: float = AIRPLAY_VOLUME_ECHO_GRACE_S) -> None:
        """
        Ignore the device's own volume reports for the given time.

        :param seconds: How long from now the reports are ignored; a window that is
            already open is only ever extended.
        """
        self._volume_reports_ignored_until = max(
            self._volume_reports_ignored_until, time.time() + seconds
        )

    def volume_command(self, level: int) -> str:
        """
        Return the cliairplay command that puts the device on the given level.

        :param level: The level, 0 (silent) to 100.
        """
        if level > 0 and is_samsung(self.device_info.manufacturer or ""):
            return f"VOLUME_DB={samsung_level_to_airplay_volume(level):.6f}"
        return f"VOLUME={level}"

    def level_from_airplay_volume(self, airplay_volume: float) -> int:
        """
        Return the level (0 to 100) the device is at for an AirPlay volume it reports.

        :param airplay_volume: The reported AirPlay volume in dB.
        """
        if is_samsung(self.device_info.manufacturer or ""):
            return airplay_volume_to_samsung_level(airplay_volume)
        return convert_airplay_volume(airplay_volume)

    def update_volume_from_device(self, volume: int, airplay_volume: float | None = None) -> None:
        """
        Update volume and mute from device feedback.

        :param volume: The level the device reported, on the 0-100 scale.
        :param airplay_volume: The AirPlay volume (dB) the device reported, if it gave one. It also
            tells whether the device is muted; a mute leaves the level as it is.
        """
        if self.ignore_volume_reports:
            return
        if airplay_volume is not None and airplay_volume <= AIRPLAY_VOLUME_MUTE:
            self._mute_from_device()
            return
        unmuted = airplay_volume is not None and bool(self._attr_volume_muted)
        if unmuted:
            self._attr_volume_muted = False

        # A new level goes back to the device whichever control owns the volume: a Sonos holds
        # a change made with its own controls (app, buttons, its API) until the sender sets it.
        # A repeat of the level we hold right after a command is the device confirming it.
        write_back = (
            unmuted or volume != self.volume_level or (time.time() - self.last_command_sent) > 3
        )
        self._attr_volume_level = volume
        self._store_volume(volume)
        self.update_state()
        self._sync_bridge_volume()
        if write_back and not self._attr_volume_muted:
            # Handed back exactly as reported: rounded to a whole percent it can move the device
            # a step on its own scale (a WiiM reports its level 5 as -28.65 dB, 5% puts it on 6).
            self.mass.create_task(
                self._adopt_device_volume(
                    self.volume_command(volume)
                    if airplay_volume is None
                    else f"VOLUME_DB={airplay_volume:.6f}"
                )
            )

    def set_discovery_info(self, discovery_info: AsyncServiceInfo, display_name: str) -> None:
        """
        Set/update the discovery info for the player.

        A new address of the record is only taken where no other device answers (see
        select_address).
        """
        self._attr_name = display_name
        if discovery_info.type == AIRPLAY_DISCOVERY_TYPE:
            self.airplay_discovery_info = discovery_info
            self._airplay_record_gone = False
        elif discovery_info.type == RAOP_DISCOVERY_TYPE:
            self.raop_discovery_info = discovery_info
        else:  # guard
            return
        if owner := self.owner:
            owner._announced.set()
        cur_address = self.address
        prefer_ipv6 = ":" in str(self.mass.streams.publish_ip)
        addresses = get_ip_addresses_from_zeroconf(discovery_info, prefer_ipv6=prefer_ipv6)
        if not addresses:
            # should always be set, but guard against none
            return
        new_address = addresses[0]
        select_task_id = f"select_address_{self.protocol_id}"
        if cur_address != new_address:
            # Ignore mDNS updates that replace a routable address with a Docker bridge one.
            try:
                if (
                    cur_address
                    and ipaddress.ip_address(new_address) in _DOCKER_SUBNET
                    and ipaddress.ip_address(cur_address) not in _DOCKER_SUBNET
                ):
                    self.logger.debug(
                        "Ignoring mDNS update from %s to Docker address %s",
                        cur_address,
                        new_address,
                    )
                    self.update_state()
                    return
            except ValueError:
                pass
            if (airplay_info := self.airplay_discovery_info) and airplay_info.port:
                # Another device can answer for the host name of the record, so the device
                # at the address decides. Off the discovery path; the latest record wins.
                self.mass.create_task(
                    self.select_address(addresses, airplay_info.port),
                    task_id=select_task_id,
                    abort_existing=True,
                )
            else:
                # a device without an _airplay._tcp record serves no /info to ask
                self._take_address(new_address)
        else:
            # the record confirms the current address: a check for an earlier record must not
            # move the player anymore
            self.mass.cancel_task(select_task_id)
        self.update_state()

    async def select_address(self, addresses: list[str], port: int) -> None:
        """
        Move the player to the first of the given addresses where its own device answers.

        The device at each address is asked who it is, in the given order; one that does not
        say counts as the player's own. The audio formats the device at the address taken
        advertises are learned from its answer. When another device answers at every address,
        the player keeps its current address.

        :param addresses: The addresses of an mDNS record of the device, preferred first.
        :param port: The port of the device's _airplay._tcp service.
        """
        for address in addresses:
            receiver = await probe_receiver_info(self.mass, address, port)
            if (
                receiver.device_id is not None
                and get_protocol_id(receiver.device_id) != self.protocol_id
            ):
                self.logger.debug(
                    "Not using %s for %s: another device answers there (%s)",
                    address,
                    self.display_name,
                    receiver.device_id,
                )
                continue
            if receiver.audio_formats:
                self.advertised_audio_formats = receiver.audio_formats
                self.aac_supported = receiver.lists_aac
            if address != self.address:
                self._take_address(address)
                self.update_state()
            return

    def set_airplay_record_gone(self) -> None:
        """Mark the _airplay._tcp record of the device as gone, until a fresh one arrives."""
        self._airplay_record_gone = True

    def set_state_from_stream(
        self,
        state: PlaybackState | None = None,
        elapsed_time: float | None = None,
        stream: AirPlayStream | None = None,
    ) -> None:
        """
        Set the playback state from stream (RAOP or AirPlay2).

        :param state: New playback state (or None to keep current).
        :param elapsed_time: New elapsed time (or None to keep current).
        :param stream: The stream instance sending this update (for validation).
        """
        # Ignore state updates from old/stale streams
        if stream is not None and stream != self.stream:
            return
        if stream is not None and not self.renders_audio:
            # the state of a set is the one of its speakers, which is what is heard
            return
        # The stream reclaims the device: an external (Companion-observed)
        # source snapshot can leak in during a brief stream-restart window and
        # would otherwise stick, freezing the UI on a stale "external source"
        # view while we stream. While MA streams, the stream is the sole
        # authority on this player's state.
        active_source = getattr(self, "_attr_active_source", None)
        if active_source is not None and active_source in getattr(self, "_external_source_ids", ()):
            media = getattr(self, "_attr_current_media", None)
            if media is not None and media.source_id == active_source:
                self._attr_current_media = None
            self._attr_active_source = None
        if state is not None:
            self._attr_playback_state = state
        if elapsed_time is not None:
            self._attr_elapsed_time = elapsed_time
            self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    @property
    def stream_codec(self) -> ContentType:
        """Return the codec this player is to be sent, that of its set for a speaker of one."""
        # the Apple TV of a set is not heard, so it keeps the default
        if not self.renders_audio or (owner := self.owner) is None:
            return ContentType.ALAC
        return owner.output_codec

    @property
    def stream_pcm_formats(self) -> list[AudioFormat]:
        """Return the PCM formats this player's cliairplay process takes, its default first."""
        # AAC goes out in the base format, whatever the 24-bit toggle says, and
        # the Apple TV of a set is not heard, so it keeps the base format
        if (
            not self.hires_playback_enabled
            or not self.renders_audio
            or self.stream_codec == ContentType.AAC
        ):
            return [AIRPLAY_PCM_FORMAT]
        # 24-bit: the binary expects raw s32le input on stdin (--bitdepth 24)
        # and truncates to 24-bit ALAC internally.
        # only the 24-bit rates the receiver lists (Shairport Sync decodes 48 kHz
        # only); one that lists none had 24-bit switched on by hand and gets both
        listed_rates = [
            sample_rate
            for bit, sample_rate in AIRPLAY_HIRES_FORMATS.items()
            if self.advertised_audio_formats & bit
        ] or list(AIRPLAY_HIRES_FORMATS.values())
        return [
            AudioFormat(content_type=ContentType.PCM_S32LE, sample_rate=sample_rate, bit_depth=24)
            for sample_rate in listed_rates
        ]

    def get_stream_pcm_format(self, session_pcm_format: AudioFormat) -> AudioFormat:
        """
        Return the PCM format to feed this player's cliairplay process.

        :param session_pcm_format: The PCM format of the (shared) stream session.
        """
        formats = self.stream_pcm_formats
        # an unlisted session rate falls back to the first listed one
        return next(
            (fmt for fmt in formats if fmt.sample_rate == session_pcm_format.sample_rate),
            formats[0],
        )

    @property
    def owns_volume(self) -> bool:
        """
        Return True if this output is the resolved owner of its own volume.

        AirPlay volume is the receiver's own volume: setting it writes through to the
        device and persists there after the session ends. It may therefore only be set
        when no other control owns the volume of this output.
        """
        if (player := self.player) is None:
            # not attached to a player, so there is no other interface to defer to
            return True
        return player.output_owns_volume(self.protocol_id)

    @property
    def native_start_protocol(self) -> PlayerProtocol | None:
        """
        Return the protocol whose level a session to this device starts at.

        That is the device's own protocol, whether it is native or only controls the device
        (a generic LinkPlay speaker). None when that protocol does not own the volume of this
        output, or its device keeps its own level when a session starts without one.
        """
        if (player := self.player) is None:
            return None
        if player.volume_control_for_output(self.protocol_id) != PLAYER_CONTROL_NATIVE:
            return None
        native = player.get_control_protocol(PLAYER_CONTROL_NATIVE)
        if native is None or native.provider.domain not in AIRPLAY_NATIVE_START_VOLUME_PROVIDERS:
            return None
        return native

    @property
    def native_start_volume(self) -> float | None:
        """
        Return the AirPlay volume (dB) of the native level a session starts at.

        The native level is the one of the native start protocol (see native_start_protocol).
        None when there is none, or the player is muted.
        """
        if (player := self.player) is None or player.volume_muted:
            return None
        if (native := self.native_start_protocol) is None:
            return None
        if (level := native.volume_level) is None:
            return None
        return _native_start_volume_db(native.provider.domain, level)

    def commanded_start_volume(self, since: float) -> tuple[float, float] | None:
        """
        Return the AirPlay volume (dB) of a level commanded since then, and when it was.

        A volume command given through Music Assistant after a session read its native start
        level wins over that level, which the native protocol may not report yet. None when
        no volume command went to the player since, or the session has no native start level.
        The command holds the logical level, which the device plays within the volume limits
        of the player.

        :param since: A time.monotonic() timestamp.
        """
        if (player := self.player) is None or (native := self.native_start_protocol) is None:
            return None
        target = player.extra_data.get(ATTR_VOLUME_TARGET)
        if target is None or target[1] <= since:
            return None
        level, commanded_at = target
        if level > 0:
            level = self.mass.players.scale_volume_to_device(player.player_id, level)
        return _native_start_volume_db(native.provider.domain, level), commanded_at

    async def refresh_native_start_volume(self) -> None:
        """
        Read the level a session would start at afresh, from the native start protocol.

        A protocol that only polls its device (a generic LinkPlay speaker, every 30 seconds)
        can still hold a level from before a change made on the device itself, with its remote
        or its app, and a session must not start louder than the device was turned down to.
        A device that does not answer in time starts at the level already known.
        """
        if (native := self.native_start_protocol) is None:
            return
        try:
            async with asyncio.timeout(AIRPLAY_NATIVE_VOLUME_REFRESH_TIMEOUT_S):
                await native.refresh_volume()
        except TimeoutError:
            self.logger.debug(
                "%s did not report its level in time, its session starts at the known level",
                self.display_name,
            )

    def volume_commanded_since(self, since: float) -> bool:
        """
        Return whether a volume command went to the player through Music Assistant since then.

        :param since: A time.monotonic() timestamp.
        """
        if (player := self.player) is None:
            return False
        target = player.extra_data.get(ATTR_VOLUME_TARGET)
        return target is not None and target[1] > since

    def release_foreign_mute_latch(self) -> None:
        """Clear our mute latch when another control owns the mute of this output."""
        if not self._attr_volume_muted:
            # nothing latched, so nothing that could silence this stream
            return
        if (player := self.player) is None:
            return
        if player.output_owns_mute(self.protocol_id):
            # our own mute, applied through the player
            return
        # The mute belongs to a control that does not own this output (a sibling interface,
        # the receiver itself, or nothing at all). Our mute is a latch that only an explicit
        # unmute clears, so leaving it set would report a mute we do not own and turn the
        # next volume command into a silent one.
        self._attr_volume_muted = False
        self.update_state()
        self._sync_bridge_volume()

    async def on_config_updated(self) -> None:
        """Handle logic when the player config is updated."""
        await super().on_config_updated()
        prov = cast("AirPlayProvider", self.provider)
        # not awaited: the attach of this protocol does not wait for its Sendspin bridge
        self.mass.create_task(prov.bridge_manager.evaluate_bridge(self))

    async def on_attach(self, player: Player) -> None:
        """
        Handle logic when the protocol is attached to its player.

        :param player: The player the protocol is attached to.
        """
        await super().on_attach(player)
        if self.carries_set:
            self.report_speakers()

    def report_speakers(self) -> None:
        """
        Have the players removed that the speakers of this set had before they joined it.

        Only speakers that both records name as part of the set right now are reported, each
        once while it stays in the set.
        """
        if self.player is None or not self.available or self._airplay_record_gone:
            return
        if (own := parse_set_membership(self.airplay_discovery_info)) is None:
            # the set is gone: a speaker in it once it is formed again is reported again
            self._reported_speaker_ids = set()
            return
        # What both current records tell, never an earlier record: those of a pair only name it
        # in their idle pair form, while nobody plays to it.
        if own.position is None:
            return
        provider = cast("AirPlayProvider", self.provider)
        speaker_ids = {
            speaker.protocol_id
            for speaker in self.speakers
            if (membership := parse_set_membership(speaker.airplay_discovery_info))
            and membership.position is not None
            # the room of a pair is never taken for the old player of its other HomePod
            and not (
                own.kind == SetKind.STEREO_PAIR and provider.has_stored_room(speaker.protocol_id)
            )
        }
        if added := speaker_ids - self._reported_speaker_ids:
            self.mass.create_task(
                self.mass.players.remove_absorbed_players(self.protocol_id, sorted(added))
            )
        self._reported_speaker_ids = speaker_ids

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await super().on_detach()
        provider = cast("AirPlayProvider", self.provider)
        self.cancel_group_rejoin()
        leader = provider.get_player(self.synced_to) if self.synced_to else None
        if leader and (group_id := self.group_shared_with(leader)):
            # the group player adds it again once it is back, unless its leader still lists it.
            # Under the lock of the group, so it is not taken for one that left by itself
            async with self.mass.players.get_player_lock_if_free(group_id):
                members = [x for x in leader.group_members if x != self.protocol_id]
                leader._attr_group_members = members if len(members) > 1 else []
                leader.update_state()
        if session := self.session:
            # remove this player from the stream session if it is running
            for endpoint in self.session_endpoints:
                await session.remove_client(endpoint, reason="player unloaded")
        self.stream = None
        if (
            (membership := self.set_membership)
            and membership.position == 0
            and not self.mass.players.wants_protocol(self.protocol_id)
        ):
            # the user disabled the player of a set: its speakers are players of their own again
            self.mass.create_task(provider.release_set_speakers(membership.set_id))

    async def on_remove(self) -> None:
        """Handle logic when the protocol is removed for good."""
        await cast("AirPlayProvider", self.provider).bridge_manager.remove_bridge(
            self.protocol_id, permanent=True
        )

    def group_shared_with(self, leader: AirPlayPlayer) -> str | None:
        """
        Return the id of the group player that holds both this player and the one it follows.

        :param leader: The player it follows.
        :return: None for a player that was synced by hand to a member of a group player.
        """
        # it can be detached from its player already
        player_id = self.mass.players.get_player_id_of_protocol(self.protocol_id)
        if (
            player_id
            and leader.player
            and (group_id := leader.player.active_group)
            and (group := self.mass.players.get_player(group_id))
            and (own := group.own_protocol)
            and own.counts_in(player_id)
        ):
            return group_id
        return None

    def rejoins_group(self, group_id: str) -> bool:
        """
        Return whether this protocol brings itself back to a group player it fell out of.

        :param group_id: Id of the group player.
        """
        return (
            self._rejoin_task is not None
            and not self._rejoin_task.done()
            and self._rejoin_group_id == group_id
        )

    def schedule_group_rejoin(
        self,
        candidate_ids: list[str],
        group_id: str | None = None,
        after: asyncio.Task[None] | None = None,
    ) -> None:
        """
        Schedule the automatic re-join of this player to its still-active group.

        Used when this player's stream process died unexpectedly while it was part
        of a playing sync group (e.g. the device rode out a network blackout): the
        player is re-added to the group's live session through the regular
        late-join path after a short backoff, and after that each time the device
        announces itself. Any user action on the player (or it joining a session by
        other means) cancels the re-join; when the group is no longer playing, its
        membership was changed meanwhile or the device is offline or switched off at
        its power control, the re-join is abandoned and the player simply stays idle.

        :param candidate_ids: Protocol ids of the AirPlay players that led or shared
            the group at the moment the stream was lost, used to resolve the re-join
            target (the leadership may transfer while the backoff runs).
        :param group_id: Id of the group player that held the player, if any. Its
            members are the candidates then, for as long as it holds the player.
        :param after: Task that has to be done before the attempts start.
        """
        self.cancel_group_rejoin()
        if self.player is not None and self.player.offline_by_power_control:
            return
        self.logger.info(
            "Scheduling automatic re-join of %s to its group after unexpected stream loss",
            self.display_name,
        )
        self._rejoin_group_id = group_id
        self._rejoin_task = self.mass.create_task(
            self._group_rejoin_attempts(candidate_ids, group_id, after)
        )

    def cancel_group_rejoin(self) -> None:
        """Cancel any pending automatic group re-join attempts for this player."""
        rejoin_task = self._rejoin_task
        # never self-cancel: the re-join attempt itself flows through the same
        # session (re)start paths that call this to clear stale schedules. The
        # handle also survives such a call, so a later user action can still
        # cancel the retry loop between attempts.
        if rejoin_task is None or rejoin_task is asyncio.current_task():
            return
        self._rejoin_task = None
        if not rejoin_task.done():
            rejoin_task.cancel()

    def on_player_media_updated(self) -> None:
        """Handle callback when the current media of the player is updated."""
        # the speakers of a set play the media of their set
        for speaker in self.speakers:
            speaker.on_player_media_updated()
        if not self.stream or not self.stream.running:
            return
        owner = self.owner
        metadata = owner.player.current_media if owner and owner.player else None
        if not metadata:
            return
        progress = int(metadata.corrected_elapsed_time or 0)
        self.mass.create_task(self.stream.send_metadata(progress, metadata))

    async def _stop_locked(self) -> None:
        """Stop the player; the caller holds the player lock."""
        # forward stop to the entire stream session, also one a stopped stream was part of
        if session := self.session or next(
            (
                endpoint.stream.session
                for endpoint in self.session_endpoints
                if endpoint.stream and endpoint.stream.session
            ),
            None,
        ):
            await session.stop()
        elif cast("AirPlayProvider", self.provider).bridge_manager.stop_streaming(self.protocol_id):
            # Sendspin bridge active: it tears the transport down straight
            # away and takes the player out of the Sendspin session
            pass
        elif self.stream and self.stream.running:
            # Fallback: stop protocol directly
            await self.stream.stop(force=True)
            self.stream = None
        self._attr_current_media = None
        self.update_state()

    def _store_volume(self, level: int) -> None:
        """Store the level the player starts at when it comes back."""
        self.mass.config.set_protocol_value(
            self.protocol_id,
            CONF_STORED_VOLUME,
            level_to_stored_volume(self.device_info.manufacturer or "", level),
        )

    def _mute_from_device(self) -> None:
        """Take over a mute the device reports."""
        if self._attr_volume_muted:
            # the device confirming a mute we already hold
            return
        self._attr_volume_muted = True
        self.update_state()
        self._sync_bridge_volume()
        self.mass.create_task(self._adopt_device_volume(self.volume_command(0)))

    async def _adopt_device_volume(self, command: str) -> None:
        """
        Hand the device back a level or mute it set itself.

        :param command: The cliairplay volume command.
        """
        ignored_until = self._volume_reports_ignored_until
        await self._send_to_streams(command)
        # Writing the level back is a volume command like any other and opens the echo
        # window, but this one only hands the device its own level: leaving the window
        # open would swallow the rest of a volume the user is still turning up, or the
        # unmute right after a mute. A longer window opened while this was in flight
        # (an announcement) still stands.
        if self._volume_reports_ignored_until <= time.time() + AIRPLAY_VOLUME_ECHO_GRACE_S:
            self._volume_reports_ignored_until = ignored_until

    async def _send_volume_command(self, command: str) -> None:
        """
        Send a volume command to the streams this player is heard on, unless it is muted.

        :param command: The cliairplay volume command.
        """
        if self.volume_muted is True:
            return
        await self._send_to_streams(command)

    async def _send_to_streams(self, command: str) -> None:
        """
        Send a command to the streams this player is heard on.

        :param command: The cliairplay command.
        """
        for endpoint in self.endpoints:
            if endpoint.stream and endpoint.stream.running:
                await endpoint.stream.send_cli_command(command)

    def _sync_bridge_volume(self) -> None:
        """Hand the volume and mute this protocol reports to its Sendspin bridge, if any."""
        cast("AirPlayProvider", self.provider).bridge_manager.sync_volume(self.protocol_id)

    def _get_flags(self) -> int:
        # Flags are either present via "sf" or "flags". Taken from pyatv.protocols.airplay.utils.
        # We combine flags from both RAOP and AirPlay discovery services because
        # LEGACY_PAIRING_BIT (0x200) is typically only in the RAOP service sf field
        # (e.g. Apple TV HD), while PIN_REQUIRED (0x8) may only appear in the AirPlay
        # service sf/flags field. Using only one source misses the pairing requirement.
        flags = 0
        for discovery_info in filter(None, [self.raop_discovery_info, self.airplay_discovery_info]):
            raw = (
                discovery_info.properties.get(b"sf")
                or discovery_info.properties.get(b"flags")
                or b"0x0"
            )
            with contextlib.suppress(ValueError, TypeError):
                flags |= int(raw, 16)
        return flags

    def _requires_pin_pairing(self) -> bool:
        """
        Check if this device requires pairing.

        Adapted from pyatv.protocols.airplay.utils.get_pairing_requirement.
        """
        return bool(self._get_flags() & (LEGACY_PAIRING_BIT | PIN_REQUIRED))

    def _announces_password(self) -> bool:
        """Return if the device itself announces password protection."""
        if self._get_flags() & PASSWORD_BIT:
            return True
        if raop_info := self.raop_discovery_info:
            return (raop_info.decoded_properties.get("pw") or "").lower() == "true"
        return False

    def _get_credentials_key(self, protocol: StreamingProtocol) -> str:
        """Get the config key for credentials for given protocol."""
        if protocol == StreamingProtocol.RAOP:
            return CONF_RAOP_CREDENTIALS
        return CONF_AIRPLAY_CREDENTIALS

    @property
    def _advertised_features(self) -> str | None:
        """Return the AirPlay features bitmask the device advertises via mDNS."""
        # Prefer the _airplay service's ``features``, falling back to the _raop
        # service's ``ft`` when the former is absent (some devices only populate one).
        features: str | None = None
        if self.airplay_discovery_info:
            features = self.airplay_discovery_info.decoded_properties.get(
                "features"
            ) or self.airplay_discovery_info.decoded_properties.get("ft")
        if not features and self.raop_discovery_info:
            features = self.raop_discovery_info.decoded_properties.get("ft")
        return features

    @property
    def _is_airplay2_capable(self) -> bool:
        """
        Return whether this device can stream over AirPlay 2.

        Mirrors the feature-bit test the cliairplay binary uses for its own route
        selection: a device is AirPlay 2 capable when it exposes the _airplay
        service and either advertises the AirPlay 2 feature bits or offers no RAOP
        fallback at all (i.e. it is a pure AirPlay 2 receiver).
        """
        if not self.airplay_discovery_info:
            return False
        return supports_airplay2(self._advertised_features) or not self.raop_discovery_info

    async def _run_streaming_pairing(
        self, session: SetupSession, collected: dict[str, ConfigValueType]
    ) -> None:
        """
        Pair the streaming protocol (RAOP or AirPlay 2) and collect the device password.

        The two are evaluated independently: a device that is already paired can
        still be missing its password (or have had it rejected), which is exactly
        the state a receiver ends up in when it gains password protection after
        it was set up.

        :param session: The setup flow session used to interact with the user.
        :param collected: The values collected so far; updated in place.
        """
        if self.device_password and not self.password_required:
            # A leftover password the device does not ask for. One it enforces without
            # announcing is rejected on the next connect and asked for again.
            self.mass.config.set_protocol_value(self.protocol_id, CONF_PASSWORD, None)
        if (
            self.carries_home_theater
            and self.setup_reason == "pairing_required"
            and await self._offer_homepods_only(session)
        ):
            await self.set_option(CONF_HOMEPODS_ONLY, True)
        if self.homepods_only:
            # the speakers of a set take no pairing, only the password stored on the set
            if self.needs_password_setup:
                await self._ask_device_password(session)
            return
        password_collected = await self._run_protocol_pairing(session, collected)
        if not password_collected and self.needs_password_setup:
            await self._ask_device_password(session)

    async def _run_protocol_pairing(
        self, session: SetupSession, collected: dict[str, ConfigValueType]
    ) -> bool:
        """
        Pair the streaming protocol (RAOP or AirPlay 2), unless already paired.

        When the device requires pairing this runs it, re-offering it as a skippable
        step when credentials are already stored (so a re-launched flow can replace a
        stale pairing). When the device requires no pairing, any leftover credentials
        are cleared: they would keep forcing the pair-verify route, which some
        receivers (e.g. HomePods after their password was removed) accept while
        refusing to actually output audio. The obtained credentials are added to
        ``collected`` under the protocol-specific key.

        :param session: The setup flow session used to interact with the user.
        :param collected: The values collected so far; updated in place.
        :return: Whether the device password was collected as part of the pairing.
        """
        # a password only replaces PIN pairing on the native AirPlay 2 flow
        password_pairing = self.password_required and self.protocol == StreamingProtocol.AIRPLAY2
        # a Mac that requires a password also announces PIN pairing, but pairs with its password
        pin_pairing = self._requires_pin_pairing() and not (
            password_pairing and self._announces_password()
        )
        if not (pin_pairing or password_pairing):
            for cred_key in (CONF_AIRPLAY_CREDENTIALS, CONF_RAOP_CREDENTIALS):
                if self.get_setup_value(cred_key) is not None:
                    collected[cred_key] = None
            return False
        already_paired = bool(
            self.get_setup_value(CONF_AIRPLAY_CREDENTIALS)
            or self.get_setup_value(CONF_RAOP_CREDENTIALS)
        )
        if already_paired and not await self._offer_optional_pairing(
            session, "streaming_repair_offer"
        ):
            return False

        protocol = self.protocol
        cred_key = self._get_credentials_key(protocol)
        if pin_pairing:
            step_id, field_key, field_type, field_format = (
                "pair_pin",
                CONF_PAIRING_PIN,
                ConfigEntryType.PAIRING_CODE,
                PAIRING_PIN_FORMAT,
            )
        else:
            step_id, field_key, field_type, field_format = (
                "pair_password",
                CONF_PAIRING_PASSWORD,
                ConfigEntryType.SECURE_STRING,
                None,
            )

        errors: dict[str, str] | None = None
        while True:
            # Each attempt uses a fresh session: finish_pairing() closes the live
            # subprocess/session on completion, so a rejected PIN needs a new one
            # (and the device re-shows its PIN).
            pairing = await self._prepare_streaming_pairing(protocol, pin_pairing=pin_pairing)
            try:
                values = await session.form(
                    [
                        ConfigEntry(
                            key=field_key,
                            type=field_type,
                            required=True,
                            category="protocol_generic",
                            format=field_format,
                        )
                    ],
                    step_id=step_id,
                    errors=errors,
                )
                entered_value = str(values[field_key])
                credentials = await pairing.finish_pairing(pin=entered_value)
            except PlayerCommandFailed as err:
                # leave a default-level trace: the flow swallows the error into
                # the re-served form, which support logs otherwise never show
                self.logger.warning("Pairing with %s failed: %s", self.display_name, err)
                errors = {"base": err.translation_key or str(err)}
                continue
            finally:
                # tears down the subprocess on retry, success and abort (cancellation)
                await pairing.close()
            collected[cred_key] = credentials
            if password_pairing:
                # The device password authenticates every later stream too (the
                # binary's transient leg), so keep it next to the credentials
                # instead of discarding it with the setup form.
                self._store_device_password(entered_value)
            return password_pairing

    async def _ask_device_password(self, session: SetupSession) -> None:
        """
        Ask for the device password and store it, without attempting any pairing.

        Covers the devices that have no pairing to do: a legacy RAOP receiver, and
        an already paired device whose password is missing or was rejected. There
        is no live session to validate the entry against, so a wrong password only
        surfaces on the next connect - which marks the player as needing setup again.

        :param session: The setup flow session used to interact with the user.
        """
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_PAIRING_PASSWORD,
                    type=ConfigEntryType.SECURE_STRING,
                    required=True,
                    category="protocol_generic",
                )
            ],
            step_id="pair_password",
        )
        self._store_device_password(str(values[CONF_PAIRING_PASSWORD]))

    async def _offer_optional_pairing(self, session: SetupSession, step_id: str) -> bool:
        """
        Ask whether to run the offered (optional) pairing now.

        :param session: The setup flow session used to interact with the user.
        :param step_id: The (i18n) step id describing the offered pairing.
        """
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_PAIR_NOW,
                    type=ConfigEntryType.BOOLEAN,
                    default_value=False,
                    category="protocol_generic",
                )
            ],
            step_id=step_id,
        )
        return bool(values[CONF_PAIR_NOW])

    async def _offer_homepods_only(self, session: SetupSession) -> bool:
        """
        Ask whether a set plays on its HomePods only, which takes no pairing of its Apple TV.

        :param session: The setup flow session used to interact with the user.
        """
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_HOMEPODS_ONLY,
                    type=ConfigEntryType.BOOLEAN,
                    default_value=False,
                    category="protocol_generic",
                )
            ],
            step_id="homepods_only_offer",
        )
        return bool(values[CONF_HOMEPODS_ONLY])

    async def _prepare_streaming_pairing(
        self, protocol: StreamingProtocol, *, pin_pairing: bool
    ) -> AirPlayPairing:
        """
        Build and start a streaming pairing session (the device shows its PIN).

        A failure here cannot be recovered by re-prompting the user, so it aborts the
        flow; a partially started session is torn down first.

        :param protocol: The streaming protocol to pair (RAOP or AirPlay 2).
        :param pin_pairing: Whether the device shows a PIN the user must enter.
        """
        pairing: AirPlayPairing | None = None
        started = False
        try:
            pairing = self._build_streaming_pairing(protocol)
            await pairing.start_pairing_session()
            if pin_pairing:
                await pairing.start_pin_pairing()
            started = True
        except Exception as err:
            # a failure starting the session (device unreachable, binary/system
            # issue, ...) cannot be fixed by re-prompting, so abort with a clear
            # reason instead of letting it surface as a generic internal error
            self.logger.warning("Could not start AirPlay pairing session: %s", err)
            raise AbortFlow("pairing_failed") from err
        finally:
            if not started and pairing is not None:
                await pairing.close()
        assert pairing is not None  # reached only when started, i.e. a live session
        return pairing

    def _build_streaming_pairing(self, protocol: StreamingProtocol) -> AirPlayPairing:
        """
        Build an AirPlayPairing for the given streaming protocol.

        :param protocol: The streaming protocol to pair (RAOP or AirPlay 2).
        """
        from .pairing import AirPlayPairing  # noqa: PLC0415

        # For Apple devices pairing always happens on the AirPlay port (7000) even
        # when streaming will use RAOP; the RAOP port (5000) is only for streaming.
        port: int | None = None
        if self.airplay_discovery_info:
            port = self.airplay_discovery_info.port or AIRPLAY_DEFAULT_PORT
        elif self.raop_discovery_info:
            port = self.raop_discovery_info.port or RAOP_DEFAULT_PORT
        provider = cast("AirPlayProvider", self.provider)
        device_id = provider.dacp_id
        pairing_address = self.address
        if protocol == StreamingProtocol.AIRPLAY2 and not isinstance(
            ipaddress.ip_address(pairing_address), ipaddress.IPv4Address
        ):
            if self.airplay_discovery_info:
                discovered_address = get_primary_ip_address_from_zeroconf(
                    self.airplay_discovery_info
                )
                if discovered_address and isinstance(
                    ipaddress.ip_address(discovered_address), ipaddress.IPv4Address
                ):
                    pairing_address = discovered_address
            if not isinstance(ipaddress.ip_address(pairing_address), ipaddress.IPv4Address):
                raise PlayerCommandFailed("AirPlay pairing requires an IPv4 device address")
        return AirPlayPairing(
            address=pairing_address,
            name=self.display_name,
            protocol=protocol,
            logger=self.logger,
            port=port,
            device_id=device_id,
        )

    async def _get_session_pcm_format(
        self, sync_clients: list[AirPlayPlayer], media: PlayerMedia
    ) -> AudioFormat:
        """
        Select the shared PCM format for a new stream session.

        :param sync_clients: All players that will take part in the session.
        :param media: The media that is about to be played.
        """
        queue = self.mass.player_queues.get(media.source_id) if media.source_id else None
        queue_item = (
            self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
            if media.source_id and media.queue_item_id
            else None
        )
        streamdetails = queue_item.streamdetails if queue_item else None
        crossfade_enabled = bool(
            queue
            and media.media_type == MediaType.TRACK
            and self.mass.streams.get_crossfade_mode(queue) != CrossfadeMode.DISABLED
        )
        return await self.mass.streams.audio.select_flow_pcm_format(
            self,
            start_streamdetails=streamdetails,
            crossfade_enabled=crossfade_enabled,
            overlay_active=bool(queue and overlay_active(queue)),
            fallback_sample_rate=AIRPLAY_PCM_FORMAT.sample_rate,
            output_players=sync_clients,
        )

    @property
    def _plays_outside_group(self) -> bool:
        """Return whether the player plays something of its own, on any of its protocols."""
        return (
            (player := self.player) is not None
            and player.playback_state != PlaybackState.IDLE
            and not player.synced_to
            and not player.active_group
        )

    @property
    def _lost_session(self) -> AirPlayStreamSession | None:
        """Return the session that still counts this player in after its own stream was lost."""
        for endpoint in self.session_endpoints:
            if (
                endpoint.stream
                and (session := endpoint.stream.session)
                and endpoint in session.sync_clients
            ):
                return session
        return None

    def _get_sync_clients(self) -> list[AirPlayPlayer]:
        """Get all sync clients for a player."""
        sync_clients: list[AirPlayPlayer] = []
        # we need to return the player itself too
        group_child_ids = {self.protocol_id}
        group_child_ids.update(self.group_members)
        for child_id in group_child_ids:
            if client := cast("AirPlayPlayer | None", self.provider.get_protocol(child_id)):
                sync_clients.append(client)
        return sync_clients

    async def _group_rejoin_attempts(
        self,
        candidate_ids: list[str],
        group_id: str | None = None,
        after: asyncio.Task[None] | None = None,
    ) -> None:
        """Re-join this player to its group's live session, for as long as it belongs to it."""
        if after is not None:
            await asyncio.wait([after])
        attempt = 0
        target_ids = candidate_ids
        while await self._wait_rejoin_attempt(attempt, group_id):
            attempt += 1
            if group_id is not None:
                if (group := self._group_counting_in(group_id)) is None:
                    # the group was stopped, or the player was taken out of it
                    self.logger.debug(
                        "Automatic group re-join for %s cancelled: it left its group",
                        self.display_name,
                    )
                    return
                target_ids = self._protocols_in(group)
            if (
                self.group_members
                or (self.stream and self.stream.running)
                or self.playback_state != PlaybackState.IDLE
                # synced into a group outside the original one = deliberate regroup.
                # Still pointing at an original candidate is fine: a static group
                # keeps the sync membership while only the session lost this player.
                or (self.synced_to and self.synced_to not in candidate_ids)
                or self._plays_outside_group
            ):
                # the player was grouped or repurposed by other means meanwhile
                self.logger.debug(
                    "Automatic group re-join for %s cancelled: player is active again",
                    self.display_name,
                )
                return
            if not self.available:
                # the device is offline: an attempt cannot succeed and the user
                # may well have switched it off on purpose
                self.logger.debug(
                    "Automatic group re-join for %s cancelled: player is unavailable",
                    self.display_name,
                )
                return
            if self.player is not None and (
                self.player.powered is False or self.player.offline_by_power_control
            ):
                # the protocol may read available long after the power was cut
                self.logger.debug(
                    "Automatic group re-join for %s cancelled: player is switched off",
                    self.display_name,
                )
                return
            target = self._resolve_rejoin_target(target_ids)
            if target is None:
                # the group may be between sessions (e.g. a track change); keep
                # trying until the attempts run out
                self.logger.debug(
                    "Automatic group re-join attempt %d for %s: no playing group found",
                    attempt,
                    self.display_name,
                )
                continue
            # When the sync membership survived the stream loss (a static group,
            # where membership is configuration), only the running session needs
            # healing; a group command would no-op on the existing membership.
            heal_session = target.session if self.protocol_id in target.group_members else None
            try:
                if heal_session is not None:
                    for endpoint in self.endpoints:
                        await heal_session.add_client(endpoint)
                        if endpoint not in heal_session.sync_clients:
                            # a set plays on all of its speakers or not at all
                            break
                else:
                    # Join through the target's own set_members: both ends are
                    # players of this provider, so the join never needs the
                    # visible-player translations of the controller's grouping
                    # pipeline - and that pipeline's capability gate reflects
                    # grouping state that is in flux right after a stream loss,
                    # so it may silently refuse an internal re-join.
                    await target.set_members(player_ids_to_add=[self.protocol_id])
            except Exception as err:  # noqa: BLE001 - a failed re-join attempt is retried
                self.logger.warning(
                    "Automatic re-join of %s to group of %s failed (attempt %d): %s",
                    self.display_name,
                    target.display_name,
                    attempt,
                    err,
                )
                continue
            # A late-join can also fail without raising (the player then holds
            # group membership without a live stream), so verify the session
            # actually carries this player, a set on all of its speakers, before
            # declaring success.
            if (session := self.session) and all(
                endpoint in session.sync_clients for endpoint in self.endpoints
            ):
                self.logger.info(
                    "Automatically re-joined %s to the group of %s after stream loss",
                    self.display_name,
                    target.display_name,
                )
                return
            self.logger.warning(
                "Automatic re-join of %s did not produce a running stream (attempt %d)",
                self.display_name,
                attempt,
            )
            if heal_session is None:
                # undo the group membership this attempt created so a retry (or
                # a manual regroup) starts from a clean join
                try:
                    await target.set_members(player_ids_to_remove=[self.protocol_id])
                except Exception as err:  # noqa: BLE001 - see the comment below
                    # a failed undo leaves the membership for the next attempt,
                    # which then heals the session instead of joining anew
                    self.logger.debug(
                        "Undo of failed re-join attempt for %s failed: %s",
                        self.display_name,
                        err,
                    )
        self.logger.warning(
            "Giving up on automatic group re-join for %s after %d attempt(s); "
            "the player stays idle",
            self.display_name,
            attempt,
        )

    async def _wait_rejoin_attempt(self, attempts: int, group_id: str | None) -> bool:
        """
        Wait until it makes sense to try and join the group again.

        :param attempts: How many attempts were made already.
        :param group_id: Id of the group player that held the player, if any.
        :return: Whether to try.
        """
        if attempts < len(AIRPLAY_REJOIN_ATTEMPT_DELAYS):
            # a device that was away for a moment does not announce itself
            await asyncio.sleep(AIRPLAY_REJOIN_ATTEMPT_DELAYS[attempts])
        elif group_id is None:
            return False
        else:
            # a device can announce itself because of an attempt
            await asyncio.sleep(AIRPLAY_REJOIN_ATTEMPT_DELAYS[-1])
            await self._announced.wait()
        self._announced.clear()
        return True

    def _group_counting_in(self, group_id: str) -> Player | None:
        """
        Return a group player, unless this player does not belong to its session anymore.

        :param group_id: Id of the group player.
        """
        group = self.mass.players.get_player(group_id)
        if (
            self.player is None
            or group is None
            or (own := group.own_protocol) is None
            or not own.counts_in(self.player.player_id)
            # grouped elsewhere meanwhile
            or self.player.active_group not in (None, group_id)
            or (self.player.synced_to and not own.counts_in(self.player.synced_to))
        ):
            return None
        return group

    def _protocols_in(self, group: Player) -> list[str]:
        """
        Return the ids of the AirPlay protocols of the members of a group player.

        :param group: The group player.
        """
        return [
            protocol.protocol_id
            for member_id in group.group_members
            if (member := self.mass.players.get_player(member_id)) is not None
            for protocol in member.attached_protocols.values()
            if protocol.provider is self.provider
        ]

    def _resolve_rejoin_target(self, candidate_ids: list[str]) -> AirPlayPlayer | None:
        """Resolve which player now carries the group's actively playing session."""
        for candidate_id in candidate_ids:
            candidate = self.provider.get_protocol(candidate_id)
            if candidate is None or candidate is self:
                continue
            if not isinstance(candidate, AirPlayPlayer):
                continue
            if candidate.synced_to:
                # the candidate was absorbed into another group since the loss
                # (user intent): never follow the old group's players elsewhere.
                # A leadership transfer inside the original group is still found:
                # the promoted member is itself one of the candidates.
                continue
            if not candidate.available:
                continue
            # only a PLAYING session can absorb a late joiner: a parked (paused)
            # session has no live timeline to anchor against
            if candidate.playback_state != PlaybackState.PLAYING:
                continue
            if candidate.session is None:
                continue
            return candidate
        return None

    def _store_device_password(self, password: str) -> None:
        """
        Persist a device password so every later stream can authenticate with it.

        :param password: The plaintext password entered by the user.
        """
        self.mass.config.set_protocol_value(
            self.protocol_id, CONF_PASSWORD, self.mass.config.encrypt_string(password)
        )
        # a freshly entered password deserves a clean slate: the reject marker
        # would otherwise keep the player in "needs setup" until the next connect
        self.set_password_invalid(False)

    def _take_address(self, address: str) -> None:
        """
        Make an address the one the player plays to; the caller updates the state.

        :param address: The new address of the device.
        """
        self.logger.debug(
            "Address of %s updated from %s to %s", self.display_name, self.address, address
        )
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, address)
        self.address = address

    @property
    def _carries_speaker_pair(self) -> bool:
        """Return whether this device carries a set of more than one speaker."""
        if (membership := self.set_membership) is None or membership.position != 0:
            return False
        # the Apple TV of a home theater set counts in its size
        return membership.kind == SetKind.STEREO_PAIR or membership.size > 2

    @property
    def _hires_enabled_here(self) -> bool:
        """Return whether this device itself takes 24-bit audio."""
        if not self._hires_route:
            return False
        # a stored toggle is the user's choice; without one it follows the probed formats,
        # which the config parsed at registration predates
        return bool(
            self.mass.config.get_protocol_value(
                self.protocol_id, CONF_ENABLE_HIRES, self._hires_default_enabled
            )
        )

    @property
    def _hires_route(self) -> bool:
        """Return whether the current streaming route can carry 24-bit audio."""
        # 24-bit only works over the AirPlay 2 flow, so a device that streams RAOP
        # (a legacy receiver, or the force-RAOP escape hatch) stays on the 16-bit
        # base, and so does the compat lane.
        return (
            self.protocol == StreamingProtocol.AIRPLAY2
            and self.streaming_mode != STREAMING_MODE_AP2_COMPAT
        )

    @property
    def _takes_aac(self) -> bool:
        """Return whether this device can be sent AAC on its current streaming route."""
        # only the native AirPlay 2 flow with PTP timing carries it
        if self.protocol != StreamingProtocol.AIRPLAY2 or self.streaming_mode in (
            STREAMING_MODE_AP2_COMPAT,
            STREAMING_MODE_AP2_NTP,
        ):
            return False
        if self.aac_supported is None:
            # a HomePod takes it, but does not answer the /info probe
            return is_homepod(self.device_info.manufacturer or "", self.device_info.model or "")
        return self.aac_supported

    @property
    def _hires_default_enabled(self) -> bool:
        """Return the per-device default for the 24-bit toggle."""
        # the speakers of a set are HomePods, which default to 16-bit
        if self.carries_set:
            return False
        return bool(self.advertised_audio_formats & AIRPLAY_HIRES_AUDIO_FORMATS) and (
            default_hires_enabled(self.device_info.manufacturer or "", self.device_info.model or "")
        )

    @property
    def _family_buffer_depth(self) -> int:
        """Return the buffer depth in ms the family of this device needs, 0 for automatic."""
        return default_buffer_depth(
            self.device_info.manufacturer or "",
            self.device_info.model or "",
            get_decoded_property(self.airplay_discovery_info, "fv")
            if self.airplay_discovery_info
            else None,
        )

    @property
    def _deeper_buffer_depth(self) -> int | None:
        """Return the next buffer depth in ms past the one in effect, None at the deepest."""
        depth = self.buffer_depth_ms or AIRPLAY_AUTOMATIC_BUFFER_DEPTH_MS
        return next((option for option in AIRPLAY_BUFFER_DEPTHS_MS if option > depth), None)


class GenericAirPlayPlayer(AirPlayPlayer):
    """AirPlay protocol endpoint without independent device control."""

    _attr_role = ProtocolRole.AUDIO
