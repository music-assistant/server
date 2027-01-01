"""
Sendspin Bridge for AirPlay - allows Sendspin to stream to AirPlay devices.

This module enables AirPlay devices to be controlled via the Sendspin protocol.
Sendspin handles all synchronization and timing - AirPlay is just the output.

The bridge:
1. Registers AirPlay protocols as external Sendspin clients (using MAC as client_id)
2. The Sendspin provider creates a SendspinPlayer for this external client
3. That SendspinPlayer rides on the AirPlay protocol (its underlying protocol) and is
   attached to the player of that protocol as one of its outputs
4. When grouped, Sendspin handles timing/sync, AirPlay streams audio

Audio flow:
Sendspin PushStream → BridgePlayerRole.on_audio_chunk → AirPlay CLI process, one per
device the player plays on (the player itself, or the speakers and the device of its set)
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar, cast

from aiosendspin.models.core import ClientHelloPayload
from aiosendspin.models.core import DeviceInfo as SendspinDeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, PlayerCommand
from music_assistant_models.enums import ContentType, IdentifierType, PlaybackState
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.providers.sendspin.bridge_manager import SendspinBridgeManagerBase
from music_assistant.providers.sendspin.helpers import (
    bridge_client_id_from_mac,
    holds_bridge_client,
)

from .bridge_role import AIRPLAY_BRIDGE_ROLE_ID, AirPlayBridgeRole
from .constants import (
    AIRPLAY_CLOCK_READY_LEAD_MS,
    AIRPLAY_CLOCK_READY_TIMEOUT_MS,
    AIRPLAY_GROUP_START_LEAD_MS,
    AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS,
    AIRPLAY_LIVE_LEAD_BUFFERED_MS,
    AIRPLAY_PCM_FORMAT,
    AIRPLAY_SILENT_MEMBER_REJOIN_DELAY,
    AIRPLAY_SILENT_MEMBER_RESET_WINDOW,
    AIRPLAY_SPLICE_LEAD_MARGIN_MS,
    AIRPLAY_STANDBY_TIMEOUT_MARGIN,
    StreamingProtocol,
)
from .helpers import cli_clock_time, cli_frame_size, player_id_to_mac_address
from .stream import AirPlayStream

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from aiosendspin.server import (
        ExternalStreamStartRequest,
        SendspinClient,
        SendspinGroup,
        SendspinServer,
    )
    from aiosendspin.server.roles import AudioChunk

    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.providers.sendspin.provider import SendspinProvider

    from .player import AirPlayPlayer
    from .provider import AirPlayProvider


# Upper bound on how far ahead of the audible position the bridge feeds the CLI.
# Sendspin can hand a late joiner its whole producer backlog at once (tens of
# seconds), and dumping that into the binary's stdin ahead of the start anchor
# desyncs playback. Pace writes to keep the device buffered to at most this many
# seconds of audio ahead of real time -- comfortably above the binary's own
# prefill need (the start lead plus its ~2 s buffer) yet far below a whole-track
# backlog.
MAX_DEVICE_BUFFER_SECONDS: float = 8.0

# Added to how far ahead of the audible position a CLI sends audio, for how far
# ahead of now Sendspin has to clear audio from for the CLI to give all of it
# back: the time the command needs to reach the binary.
BRIDGE_REPLACE_MARGIN_MS: int = 300

# How long to keep a connected CLI alive after a sendspin stream ends, waiting
# for the next stream (seek/next) to reuse it warm. A real stop tears down after
# this window. Comfortably longer than a sendspin stream restart, short enough
# that a genuine stop stops the device promptly.
BRIDGE_WARM_GRACE_SECONDS: float = 4.0

# Budget (ms) for a cold transport: a process spawn plus connect/session setup
# was measured at 1.66-1.83 s, and 2000 keeps a small margin over the slowest
# measurement.
BRIDGE_COLD_CONNECT_BUDGET_MS: int = 2000

# Lead (ms) reported to Sendspin so it schedules the first chunk that far ahead
# of the instant it wants audible. It has to cover getting the transport ready
# plus the floor the anchor can never undercut -- a shorter lead makes the
# anchor land past the first chunks and their audio is dropped. A cold start
# anchors as a late joiner and adds its connect budget on top of the join floor.
# A kept, already-connected CLI re-anchors on a locked clock and reports what that
# anchor needs (_BridgeTransport.warm_start_lead_ms).
BRIDGE_COLD_START_LEAD_MS: int = AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS + BRIDGE_COLD_CONNECT_BUDGET_MS

# Buffer (ms) Sendspin keeps the bridge supplied with for the whole stream, and
# the only floor a live source honours -- the start lead above is a hint Sendspin
# may ignore to keep live latency down. Every other group member plays a live
# source that much later too, so it is no more than a live source needs on a
# native stream. Which route the binary takes is unknown before it connects, so
# this is the one of a buffered stream, which needs the most.
BRIDGE_MIN_BUFFER_MS: int = AIRPLAY_LIVE_LEAD_BUFFERED_MS

# Defensive cap (µs of audio) on the backlog held while the start anchor is being
# settled. Sendspin bounds what it hands a joiner at 30 s of producer backlog, so
# a hold growing past that means the anchor never resolved; the oldest chunks are
# dropped instead of letting the backlog grow without bound.
MAX_HELD_AUDIO_US: int = 45_000_000
# Companion cap on the number of held chunks: the µs cap cannot bound a run of
# zero-duration chunks. Sits generously above the count of 25 ms frames the
# bridge role delivers across MAX_HELD_AUDIO_US.
MAX_HELD_CHUNKS: int = 4_000

# Silence is queued as repeats of one shared block when filling a hole in the
# Sendspin timeline. A timeline rebase can open a hole of tens of seconds, whose
# silence as one buffer would be megabytes built on the event loop; repeating an
# immutable block leaves only the sub-block remainder to allocate, whatever the
# hole's length. The block holds whole frames of every format the bridge plays
# (4 bytes at 16-bit, 8 at 24-bit).
SILENCE_BLOCK: bytes = bytes(176_400)

# A transport that dies again this soon after a recovery is not coming back by
# itself (a rebooting device, a receiver that accepts the connection and drops
# it again). Re-anchoring once more would only churn CLI processes, so the
# bridge gives up instead. Measured from the moment the loss is noticed, which
# includes the several seconds a cold recovery needs before audio resumes (a
# process spawn, the clock-readiness wait and the join headroom), so this sits
# far enough beyond that for a recovered transport to prove itself. The same
# window guards the session re-join below: a bridge that gives up again this
# soon after being put back was not fixed by returning it.
BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS: float = 30.0

# Delays (seconds) before each attempt to put a bridge back into the Sendspin
# group a give-up took it out of. The first clears a brief blackout or a receiver
# that was slow to answer; the second is what covers a speaker that rebooted,
# which is typically absent from mDNS for far longer than the first. Once they
# run out the player stays out and idle.
BRIDGE_REJOIN_ATTEMPT_DELAYS: tuple[int, ...] = (5, 30)

# Player state fields that mean the volume or the mute of a player moved, so the bridge
# roles of its AirPlay protocols have to follow what those report.
_VOLUME_STATE_FIELDS: frozenset[str] = frozenset({"volume_level", "volume_muted"})


def get_bridge_client_id(airplay_player: AirPlayPlayer) -> str | None:
    """
    Get the Sendspin bridge client ID for an AirPlay player.

    Uses the MAC address as the client_id to enable protocol linking.
    The Sendspin provider will create a SendspinPlayer with this client_id.

    :param airplay_player: The AirPlay player to bridge.
    :return: The MAC address for use as client_id, or None if not available.
    """
    mac = player_id_to_mac_address(airplay_player.protocol_id)
    if is_valid_mac_address(mac):
        return bridge_client_id_from_mac(mac)
    return None


def sendspin_audible_instant_to_unix_ms(
    audible_instant_us: int,
    sendspin_now_us: int,
    unix_now: float,
) -> int:
    """
    Map an audible instant on the Sendspin clock to a unix epoch millisecond.

    Sendspin schedules playback on its own monotonic clock (``server.clock.now_us()``)
    whereas the AirPlay START command uses the cliairplay unix timeline (``cli_clock_time(clock)``).
    The two clocks share no epoch, so only the *offset from now* transfers between
    them: this takes how far ``audible_instant_us`` sits in the future on the
    Sendspin clock and applies that same offset to a unix reading captured at the
    same instant. Because the offset is a delta on a single clock, the standing
    offset between the Sendspin clock and the cliairplay timeline cancels out.
    ``sendspin_now_us`` and ``unix_now`` must be sampled back to back for that
    cancellation to hold.

    :param audible_instant_us: Sendspin-clock instant the first sample must be audible.
    :param sendspin_now_us: ``sendspin_server.clock.now_us()`` captured now.
    :param unix_now: ``cli_clock_time(clock)`` captured at the same instant as sendspin_now_us.
    :return: The unix epoch millisecond that coincides with ``audible_instant_us``.
    """
    future_s = (audible_instant_us - sendspin_now_us) / 1_000_000
    return int((unix_now + future_s) * 1000)


def unix_ms_to_sendspin_audible_instant(
    unix_ms: int,
    sendspin_now_us: int,
    unix_now: float,
) -> int:
    """
    Map a unix epoch millisecond onto an audible instant on the Sendspin clock.

    The inverse of :func:`sendspin_audible_instant_to_unix_ms`, used to place the
    instant the binary acked back on the shared Sendspin timeline so chunk
    timestamps can be measured against it. It carries the same requirement:
    ``sendspin_now_us`` and ``unix_now`` must be sampled back to back, because
    only the offset from now transfers between the two clocks.

    :param unix_ms: Unix epoch millisecond to map.
    :param sendspin_now_us: ``sendspin_server.clock.now_us()`` captured now.
    :param unix_now: ``cli_clock_time(clock)`` captured at the same instant as sendspin_now_us.
    :return: The Sendspin-clock instant (µs) that coincides with ``unix_ms``.
    """
    future_s = unix_ms / 1000 - unix_now
    return sendspin_now_us + round(future_s * 1_000_000)


def device_buffer_ahead_seconds(
    start_unix_ms: int,
    bytes_written: int,
    bytes_per_second: int,
    unix_now: float,
) -> float:
    """
    Seconds of audio the CLI write cursor is buffered ahead of real time.

    Byte 0 written to the CLI is audible at ``start_unix_ms``; byte N is audible
    at ``start_unix_ms + N / bytes_per_second``. The write cursor (after
    ``bytes_written`` bytes) therefore represents that play instant, and this
    returns how far it sits ahead of ``unix_now``. The writer sleeps on the
    excess over the buffer bound so a late-join backlog is fed at ~real time
    instead of dumped into the device ahead of its start anchor.

    :param start_unix_ms: Unix-epoch ms at which byte 0 is audible.
    :param bytes_written: Bytes already written to the CLI for this stream.
    :param bytes_per_second: PCM byte rate fed to the CLI.
    :param unix_now: Current unix time in seconds.
    """
    cursor_play_time_s = start_unix_ms / 1000 + bytes_written / bytes_per_second
    return cursor_play_time_s - unix_now


def _admits(silent: _BridgeTransport, audible: list[_BridgeTransport]) -> bool:
    """
    Return whether the device of a set may start: after its speakers, and after a wait it has.

    :param silent: The transport of the device of the set.
    :param audible: The transports of its speakers.
    """
    return (
        bool(audible)
        and all(transport.anchored for transport in audible)
        and time.monotonic() >= silent.not_before
    )


def _supported_formats(airplay_player: AirPlayPlayer) -> list[SupportedAudioFormat]:
    """
    Return the PCM formats every device an AirPlay player is heard on takes now.

    As Sendspin names them, in the order of the first of those devices, its default first; the
    44.1 kHz / 16-bit base when they have none in common.

    :param airplay_player: The AirPlay player the bridge is for.
    """
    first, *others = [endpoint.stream_pcm_formats for endpoint in airplay_player.endpoints] or [[]]
    common_formats = [
        pcm_format for pcm_format in first if all(pcm_format in formats for formats in others)
    ]
    return [
        SupportedAudioFormat(
            codec=AudioCodec.PCM,
            channels=pcm_format.channels,
            sample_rate=pcm_format.sample_rate,
            bit_depth=pcm_format.bit_depth,
        )
        for pcm_format in common_formats or [AIRPLAY_PCM_FORMAT]
    ]


class SendspinAirPlayBridge:
    """
    Manages the Sendspin to AirPlay bridge for a single player.

    This class handles:
    1. Registering the AirPlay player as an external Sendspin client
    2. Creating a BridgePlayerRole to receive audio from PushStream
    3. Streaming audio via RAOP/AirPlay2 protocol to each AirPlay device the player plays on,
       through a transport per device
    """

    def __init__(
        self,
        provider: AirPlayProvider,
        airplay_player: AirPlayPlayer,
        sendspin_server: SendspinServer,
    ) -> None:
        """
        Initialize the bridge.

        :param provider: The AirPlay provider instance.
        :param airplay_player: The AirPlay player to bridge.
        :param sendspin_server: The Sendspin server to register with.
        """
        self.provider = provider
        self.mass = provider.mass
        self.airplay_player = airplay_player
        self.sendspin_server = sendspin_server
        self.logger = provider.logger.getChild(f"bridge.{airplay_player.protocol_id}")

        self._sendspin_client: SendspinClient | None = None
        self._bridge_client_id: str | None = None
        self._bridge_role: AirPlayBridgeRole | None = None
        self._is_streaming = False
        # The chunks of the current Sendspin stream its group has yet to play (Sendspin delivers
        # up to its whole buffer ahead), so a device that starts again mid-stream starts where
        # the group plays. They share their audio with the late-join cache of aiosendspin.
        self._unplayed: deque[AudioChunk] = deque()
        # A transport per device the player plays on, by protocol id: the player itself, or
        # the speakers of its set and the device of the set, which joins after them unheard.
        self._transports: dict[str, _BridgeTransport] = {}
        # Protocol ids of the devices left out of the current stream: a speaker that could not
        # join it late, and the device of a set after failing twice or ending its session itself.
        self._left_out: set[str] = set()
        # Monotonic instant a speaker of the set last set up again, which resets the session of
        # the device of the set (None when none did).
        self._speaker_set_up_at: float | None = None
        self._rejoin_task: asyncio.Task[None] | None = None
        # Monotonic instant the bridge was last put back into the group a give-up
        # took it out of (None when never). Giving up again this soon after means
        # the speaker did not hold its place, so it is left out instead.
        self._last_rejoin: float | None = None
        # Timer id for the deferred teardown on stream end. A seek/next ends the
        # sendspin stream and immediately starts a new one; deferring the CLI
        # teardown across that gap lets the next stream reuse the connected
        # binary via flush-refill instead of a cold reconnect.
        self._teardown_timer_id = f"bridge_teardown_{airplay_player.protocol_id}"
        # Whether the transports are parked for a pause, and the task that parks them,
        # which a start waits for before it resumes a kept stream.
        self._parked = False
        self._park_task: asyncio.Task[None] | None = None
        # Guards the bridge's own registration teardown. Held across the stream
        # teardown, which takes the player's stream_spawn_lock, so a start path
        # must never be wrapped in this one: that would invert the two.
        self._lock = asyncio.Lock()
        self._sync_transports()

    @property
    def is_registered(self) -> bool:
        """Return whether the bridge is registered with Sendspin."""
        return self._sendspin_client is not None

    @property
    def bridge_client_id(self) -> str | None:
        """Return the Sendspin player ID registered for this bridge."""
        return self._bridge_client_id

    @property
    def owns_airplay_stream(self) -> bool:
        """Return whether this bridge owns the current stream of a device the player plays on."""
        return any(transport.owns_stream for transport in self._transports.values())

    @property
    def sendspin_group(self) -> SendspinGroup | None:
        """Return the Sendspin group this bridge belongs to, or None when unregistered."""
        return self._sendspin_client.group if self._sendspin_client else None

    @property
    def active_shared_ptp(self) -> bool | None:
        """
        Return the shared-PTP decision this bridge's live cli process runs with.

        None when the bridge has no process carrying one, so a group member
        resolving its own start never matches a decision nothing is running. A
        process kept for a warm reuse still answers: the next stream rides it
        with the flag it was spawned with.
        """
        transports = self._transports.values()
        if self._is_streaming or any(transport.warm_eligible for transport in transports):
            return self._own_shared_ptp()
        return None

    @property
    def pcm_format(self) -> AudioFormat:
        """Return the PCM format the bridge feeds the cli processes of its devices."""
        requirements = self._bridge_role.preferred_format if self._bridge_role else None
        if requirements is None:
            return AIRPLAY_PCM_FORMAT
        return AudioFormat(
            # Sendspin hands the role a 24-bit sample in 32 bits, as the binary takes it
            content_type=(
                ContentType.PCM_S32LE if requirements.bit_depth == 24 else ContentType.PCM_S16LE
            ),
            sample_rate=requirements.sample_rate,
            bit_depth=requirements.bit_depth,
            channels=requirements.channels,
        )

    async def start(self) -> None:
        """Register the AirPlay player as an external Sendspin client."""
        self._bridge_client_id = self.provider.bridge_manager.bridge_client_id(self.airplay_player)
        if not self._bridge_client_id:
            self.logger.warning(
                "Cannot create Sendspin bridge for %s: no valid MAC address",
                self.airplay_player.display_name,
            )
            return

        hello = ClientHelloPayload(
            client_id=self._bridge_client_id,
            name=f"{self.airplay_player.display_name} (AirPlay)",
            version=1,
            # While the player@v1 role will never be used for bridges, it is required by
            # aiosendspin to parse the player@v1_support/ClientHelloPlayerSupport object
            supported_roles=[AIRPLAY_BRIDGE_ROLE_ID, "player@v1"],
            device_info=SendspinDeviceInfo(
                product_name=self.airplay_player.device_info.model,
                manufacturer=self.airplay_player.device_info.manufacturer,
            ),
            player_support=ClientHelloPlayerSupport(
                supported_formats=_supported_formats(self.airplay_player),
                buffer_capacity=1_000,
                supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
            ),
        )

        self.logger.debug(
            "Registering Sendspin bridge for %s with client_id=%s",
            self.airplay_player.display_name,
            self._bridge_client_id,
        )

        # Pre-register the AirPlay protocol id so the resulting SendspinPlayer
        # carries it as an AIRPLAY_ID identifier for cross-protocol matching,
        # and rides on the AirPlay protocol.
        if sendspin_prov := cast("SendspinProvider | None", self.mass.get_provider("sendspin")):
            sendspin_prov.register_bridge_identifiers(
                self._bridge_client_id,
                {IdentifierType.AIRPLAY_ID: self.airplay_player.protocol_id},
            )
            sendspin_prov.register_bridge_underlying_protocol(
                self._bridge_client_id, self.airplay_player.protocol_id
            )

        self._sendspin_client = self.sendspin_server.register_external_player(
            hello, on_stream_start=self._on_stream_start
        )

        # Role is created by register_external_player via the factory registry.
        # Retrieve it and wire up the bridge callbacks.
        roles = self._sendspin_client.roles_by_family("player")
        if roles:
            self._bridge_role = cast("AirPlayBridgeRole", roles[0])
            self._bridge_role.set_callbacks(
                on_audio_chunk=self._on_audio_chunk,
                on_volume_change=self._on_volume_change,
                on_mute_change=self._on_mute_change,
                on_stream_start=self._on_bridge_stream_start,
                on_stream_end=self._on_bridge_stream_end,
                on_stream_clear=self._on_bridge_stream_clear,
                on_explicit_stop=self._on_bridge_explicit_stop,
                on_hold=self._on_bridge_hold,
                initial_volume=self.airplay_player.volume_level or 25,
                initial_muted=bool(self.airplay_player.volume_muted),
            )
            self._bridge_role.take_timed_clears(
                self._on_bridge_stream_clear_from, self._replace_lead_ms
            )
            self._bridge_role.follow_formats(lambda: _supported_formats(self.airplay_player))
            # its default format, until Sendspin prefers another one for a session
            self._bridge_role.set_preferred_format(None)
            self._refresh_bridge_timing()

        self.logger.info(
            "Sendspin bridge registered for %s (client_id=%s)",
            self.airplay_player.display_name,
            self._bridge_client_id,
        )

    async def stop(self) -> None:
        """Stop and unregister the Sendspin bridge."""
        self.mass.cancel_timer(self._teardown_timer_id)
        self._cancel_rejoin()
        async with self._lock:
            await self._stop_streaming()
            if self._sendspin_client and self._bridge_client_id:
                # another bridge of the device can have registered the same client since
                if holds_bridge_client(
                    self.mass, self._bridge_client_id, self.airplay_player.protocol_id
                ):
                    await self.sendspin_server.remove_client(self._bridge_client_id)
                self._sendspin_client = None
                self._bridge_role = None

        self.logger.debug("Sendspin bridge stopped for %s", self.airplay_player.display_name)

    def sync_role_volume_state(self) -> None:
        """
        Adopt the AirPlay player's volume and mute into the bridge role.

        The role is what the Sendspin protocol of the bridge reports, so without this
        a change made on the AirPlay side -- the device's own volume feedback, or a
        mute released when a stream starts -- would leave the player showing a
        level and mute state the speaker is not at.
        """
        if not self._bridge_role:
            return
        # Both sides hold the device-scale level, so a value read back here compares
        # equal to the one the role just sent instead of bouncing between the two.
        self._bridge_role.update_player_state(
            volume=self.airplay_player.volume_level,
            muted=bool(self.airplay_player.volume_muted),
        )

    def stop_streaming(self) -> None:
        """
        Stop feeding the speaker because the user asked for it.

        Unlike a Sendspin stream ending -- which keeps the connected binary warm
        for a moment so the next track can ride it -- an explicit stop tears the
        transport down straight away, so the device stops instead of playing out
        the seconds it still has buffered. The bridge leaves the session with it,
        without lining up a return, so the visible player stops reporting
        playback the speaker is no longer producing.
        """
        self.mass.cancel_timer(self._teardown_timer_id)
        self._cancel_rejoin()
        # Nothing is being fed and no transport is left playing one out, so there
        # is no playback here for a stop to end (and no session to leave over it).
        leaves_session = self._is_streaming or any(
            transport.stream is not None for transport in self._transports.values()
        )
        self._release_streaming()
        if leaves_session:
            self.mass.create_task(self._leave_sendspin_session(rejoin=False))

    def update_endpoints(self) -> None:
        """Have a stream that plays follow the devices the player plays on, which changed."""
        if not self._is_streaming:
            # the next stream starts on the devices there are by then
            return
        added = self._sync_transports()
        if self._abandon_unheard():
            return
        for transport in added:
            transport.joining_late = True
            transport.restart_mid_stream()
        if any(not transport.silent for transport in added):
            self._renew_silent_retry()

    def _refresh_bridge_timing(self) -> None:
        """
        Push the AirPlay startup lead and ongoing buffer to the bridge role.

        The lead is how far ahead of the audible instant Sendspin schedules the
        first chunk; a kept, already-connected CLI needs less of it than a cold
        one, and the bridge reports what the most demanding of its CLIs needs.
        Sendspin also keeps a clear of the audio from a time on that far ahead,
        so the lead follows the CLI processes while a stream plays: the shorter
        one once they play, the longer one again when one starts over.
        """
        if self._bridge_role is None:
            return
        audible = [transport for transport in self._transports.values() if not transport.silent]
        if self._can_reuse_stream_warm():
            lead_ms = max(transport.warm_start_lead_ms for transport in audible)
        else:
            lead_ms = BRIDGE_COLD_START_LEAD_MS
        self._bridge_role.set_timing(
            required_lead_time_ms=lead_ms,
            min_buffer_ms=max(
                (transport.min_buffer_ms for transport in audible), default=BRIDGE_MIN_BUFFER_MS
            ),
        )

    def _can_reuse_stream_warm(self) -> bool:
        """Return whether the next Sendspin stream can ride the cli processes of the bridge."""
        # the device of a set joins after its speakers, so it never holds them up
        audible = [transport for transport in self._transports.values() if not transport.silent]
        return bool(audible) and all(transport.can_reuse_warm() for transport in audible)

    def _resolve_shared_ptp(self) -> bool:
        """
        Decide whether a cli process about to be spawned attaches to the shared PTP clock.

        The devices of one bridge play in one group, on the decision a live process of the
        bridge already runs with.
        """
        if (decision := self._own_shared_ptp()) is not None:
            return decision
        return self.provider.bridge_manager.resolve_shared_ptp(self)

    def _own_shared_ptp(self) -> bool | None:
        """Return the shared-PTP decision a cli process of the bridge runs with, None without."""
        return next(
            (
                transport.use_shared_ptp
                for transport in self._transports.values()
                if transport.use_shared_ptp is not None
            ),
            None,
        )

    def _on_stream_start(self, request: ExternalStreamStartRequest) -> None:
        """
        Handle stream start request from Sendspin server.

        Called when Sendspin wants to play audio to this bridge player.
        aiosendspin handles role lifecycle (on_connect, push stream join).
        We clean up any previous stream state before starting a new one.
        """
        self.logger.debug("Sendspin stream start request for %s", self.airplay_player.display_name)
        # Each Sendspin stream gets its own recovery budget: a loss on the
        # previous one says nothing about the device's health on this one. This
        # is settled before anything can return early, so no stream ever
        # inherits the previous one's verdict.
        for transport in self._transports.values():
            transport.reset_recovery()
        # Joining a session by any means supersedes a pending re-join.
        self._cancel_rejoin()
        if not self.airplay_player.available:
            self.logger.warning(
                "Cannot start Sendspin stream for %s: player not available",
                self.airplay_player.display_name,
            )
            return
        # A new stream arrived within the grace window: cancel the deferred
        # teardown so the previous stream's still-connected CLI survives to be
        # reused via flush-refill instead of cold-restarting.
        self.mass.cancel_timer(self._teardown_timer_id)
        self._left_out.clear()
        self._sync_transports()
        # Bridge outlives config changes, so re-read the current timing values.
        self._refresh_bridge_timing()
        for transport in self._transports.values():
            transport.reset_for_stream()
        self._is_streaming = True
        self._parked = False

    def _on_bridge_stream_start(self) -> None:
        """
        Start the writer task when the PushStream notifies us the stream has started.

        Called via the BridgePlayerRole.on_stream_start callback when the
        PushStream begins delivering audio chunks.
        """
        self._restart_transport()

    def _restart_transport(self) -> None:
        """
        Release the current transports and arm fresh ones for the next chunk.

        Leaves the bridge unanchored with running writers, so the next chunk
        Sendspin delivers starts the transports and anchors each where that chunk
        sits on the group's timeline. A warm-eligible stream is the exception:
        it is kept so the new media rides its flush-refill instead.
        """
        self._unplayed.clear()
        # A teardown deferred by an earlier stream end would otherwise fire into
        # the transports armed here, so it is dropped along with the old ones.
        self.mass.cancel_timer(self._teardown_timer_id)
        self._sync_transports()
        if not self.airplay_player.endpoints:
            # a set none of whose speakers is on the network has nothing to play on
            self.logger.warning(
                "Cannot start Sendspin stream for %s: none of its speakers is on the network",
                self.airplay_player.display_name,
            )
            self._abandon_streaming()
            return
        self._is_streaming = True
        for transport in self._transports.values():
            transport.restart()

    def _on_volume_change(self, volume: int) -> None:
        """Forward volume changes to the AirPlay player."""
        # The level is already on the AirPlay device's scale, so it is applied as-is.
        # Where the role is the player's volume control - while the bridge streams, its
        # Sendspin protocol is the player's active output - a volume from Music Assistant
        # arrives here having passed the controller and been scaled into the player's
        # min/max range, so routing it back through cmd_volume_set would scale it a second
        # time and return over the same route, settling the speaker below the level
        # that was asked for. A volume a Sendspin controller set never passed the
        # player at all: that is an externally changed volume like any other, clamped
        # to the limits on the player's state update.
        self.mass.create_task(self.airplay_player.volume_set(volume))

    def _on_mute_change(self, muted: bool) -> None:
        """Forward mute changes to the AirPlay player."""
        # Applied here for the same reason as the volume above. A mute has no scale
        # to get wrong, but it would come straight back through the role, and an
        # unchanged mute is not a command the controller drops.
        self.mass.create_task(self.airplay_player.volume_mute(muted))

    def _on_bridge_stream_clear(self) -> None:
        """Drop the audio kept for the stream: Sendspin cleared it, so its group will not play it."""
        self._unplayed.clear()

    def _on_bridge_stream_clear_from(self, from_us: int) -> None:
        """
        Drop the audio from a time on, which Sendspin delivers again with other audio in it.

        :param from_us: The server-clock time Sendspin delivers the audio again from.
        """
        self._unplayed = deque(chunk for chunk in self._unplayed if chunk.timestamp_us < from_us)
        for transport in self._transports.values():
            transport.clear_from(from_us)

    def _replace_lead_ms(self) -> int:
        """Return how far ahead of now (ms) audio has to be cleared from for no device to play it."""
        lead_ms = max(
            (transport.replace_lead_ms for transport in self._transports.values()), default=0
        )
        return lead_ms + BRIDGE_REPLACE_MARGIN_MS if lead_ms else 0

    def _on_bridge_stream_end(self) -> None:
        """
        Handle the sendspin stream ending: defer the CLI teardown briefly.

        A stream end that is immediately followed by a new stream (a seek or
        next-track on setups that end the stream for those) would force every
        such switch through a cold reconnect if the CLI were torn down here;
        instead the connected binary is kept alive for a short grace window so
        the next stream can reuse it via flush-refill. If no new stream arrives
        within the window, the deferred cleanup kills the CLI so AirPlay stops
        instead of draining its buffer. A stop the user asked for skips the
        window through _on_bridge_explicit_stop, and a pause parks the devices
        for the pause timeout through _on_bridge_hold.
        """
        self._is_streaming = False
        self._unplayed.clear()
        for transport in self._transports.values():
            transport.end_stream()
        if self._parked:
            # the paused stream ending once more: the park keeps its own window
            return
        if self._transport_state_empty():
            # A stream end with no transport behind it (an explicit stop already
            # tore it down, or no chunk ever started one): nothing to keep warm
            # and nothing to defer.
            self.logger.debug(
                "Sendspin stream ended for %s with no transport to keep warm",
                self.airplay_player.display_name,
            )
            return
        self.logger.debug(
            "Sendspin stream ended for %s; keeping the CLI warm for %.0fs",
            self.airplay_player.display_name,
            BRIDGE_WARM_GRACE_SECONDS,
        )
        self.mass.call_later(
            BRIDGE_WARM_GRACE_SECONDS, self._deferred_cleanup, task_id=self._teardown_timer_id
        )

    def _on_bridge_explicit_stop(self) -> None:
        """
        Tear the transport down at once for a stop the user asked for.

        The stream end preceding this callback armed the warm grace window,
        which exists for a next track to ride the connected binary. Nothing
        follows an explicit stop, and the device holds seconds of buffered
        audio, so waiting the window out would play out what the user asked to
        end. The bridge stays registered in its group, so a later play includes
        this speaker again.
        """
        self.mass.cancel_timer(self._teardown_timer_id)
        self._parked = False
        if self._is_streaming:
            # A new stream already took the bridge over; the transport belongs to it now.
            return
        if self._transport_state_empty():
            return
        self.logger.debug(
            "Explicit stop for %s: tearing the transport down without the warm grace",
            self.airplay_player.display_name,
        )
        self._schedule_cleanup()

    def _on_bridge_hold(self) -> None:
        """
        Park the transport for a pause, keeping its connections for the resume.

        The devices stop playing at once, and the next stream resumes on the kept
        connections as a seek does. Without a next stream, the transport is torn down
        once the pause timed out. A speaker that cannot be parked has the transport
        torn down at once, as for an explicit stop.
        """
        if self._is_streaming or self._parked or self._transport_state_empty():
            return
        if not self._can_reuse_stream_warm() or any(
            transport.start_in_progress and not transport.silent
            for transport in self._transports.values()
        ):
            # a speaker that is still starting could send its START after the standby
            self._on_bridge_explicit_stop()
            return
        self.logger.debug("Hold for %s: parking the transport", self.airplay_player.display_name)
        self._parked = True
        streams: dict[_BridgeTransport, AirPlayStream] = {}
        for transport in self._transports.values():
            if (
                (stream := transport.stream) is None
                or not transport.warm_eligible
                or transport.start_in_progress
            ):
                # only the device of a set gets here: it joins again with the next stream
                transport.release()
                continue
            transport.park()
            streams[transport] = stream
        self._park_task = self.mass.create_task(self._park(streams))
        # The stop that ends a pause does not always reach the bridge, so it lets go once
        # the pause timed out. This replaces the grace window of the stream end.
        self.mass.call_later(
            self.mass.player_queues.pause_timeout,
            self._deferred_cleanup,
            task_id=self._teardown_timer_id,
        )

    async def _park(self, streams: dict[_BridgeTransport, AirPlayStream]) -> None:
        """
        Put the streams of the parked transports in standby.

        :param streams: The stream of each parked transport.
        """
        # bounded as a native park is: past the pause timeout the binary ends by itself
        standby_timeout_ms = (
            self.mass.player_queues.pause_timeout + AIRPLAY_STANDBY_TIMEOUT_MARGIN
        ) * 1000
        results = await asyncio.gather(
            *(stream.standby(standby_timeout_ms) for stream in streams.values()),
            return_exceptions=True,
        )
        if not self._parked:
            # a new stream or an explicit stop took the bridge over meanwhile
            return
        missed = [
            transport
            for transport, delivered in zip(streams, results, strict=True)
            if delivered is not True
        ]
        if any(not transport.silent for transport in missed):
            self.logger.warning(
                "Could not park %s for the pause, stopping it instead",
                self.airplay_player.display_name,
            )
            self._on_bridge_explicit_stop()
            return
        for transport in missed:
            transport.release()

    def _transport_state_empty(self) -> bool:
        """Return whether no transport of the bridge holds a stream, writer or pending start."""
        return all(transport.is_idle for transport in self._transports.values())

    def _deferred_cleanup(self) -> None:
        """
        Run the teardown a stream end deferred, unless a new stream took the bridge over.

        cancel_timer cannot recall a handle that already fired, so a stream
        arriving right at the end of the grace window leaves this call on its
        way. Tearing down here would cancel that stream's writer and drain its
        queue, leaving the speaker silent for its whole track.
        """
        if self._is_streaming:
            return
        self._schedule_cleanup()

    def _schedule_cleanup(self) -> None:
        """Detach the current stream resources and tear them down in the background."""
        self._parked = False
        for transport in self._transports.values():
            transport.schedule_cleanup()

    def _abandon_streaming(self) -> None:
        """
        Give up on this stream: stop accepting chunks and tear the transport down.

        Sendspin reports playback from the group's own state, so a bridge that
        stops feeding its speaker would otherwise hold the visible player on
        PLAYING while nothing is audible. The bridge leaves the session instead,
        so that silence reaches the player.
        """
        self._release_streaming()
        self.mass.create_task(self._leave_sendspin_session())

    def _yield_to_other_sender(self) -> None:
        """Leave the receiver to the sender that took it over, and the group it played in."""
        self.logger.info(
            "%s was taken over by another AirPlay sender, leaving the Sendspin session",
            self.airplay_player.display_name,
        )
        self._release_streaming()
        self.mass.create_task(self._leave_group_or_session())

    async def _leave_group_or_session(self) -> None:
        """Take the speaker out of its group, or end its own session when it plays alone."""
        players = self.mass.players
        player = self.airplay_player.player
        leader: Player | None = None
        if self.bridge_client_id and (bridge_client := players.get_protocol(self.bridge_client_id)):
            if bridge_client.synced_to:
                leader = players.get_player_by_protocol(bridge_client.synced_to)
            elif len(bridge_client.group_members) > 1:
                # a client that plays alone lists itself as its only member
                leader = player
        if leader is None or player is None:
            await self._leave_sendspin_session(rejoin=False)
            return
        if player.active_group:
            # the other sender takes it out of its group player, as a user does
            async with players.get_group_and_player_lock(player.player_id):
                # unless a command that came first restarted the stream
                if not self._is_streaming:
                    await players.cmd_ungroup(player.player_id)
            return
        # Leaving the Sendspin group directly ends a leader's session for every member.
        # The controller hands the queue to a remaining member instead.
        async with players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK):
            await players._handle_set_members(leader, player_ids_to_remove=[player.player_id])

    def _release_streaming(self) -> None:
        """Stop accepting chunks and hand the current transports to the cleanup path."""
        self._is_streaming = False
        self._unplayed.clear()
        for transport in self._transports.values():
            transport.release()

    async def _leave_sendspin_session(self, *, rejoin: bool = True) -> None:
        """
        Take the bridge out of Sendspin playback and line up its return.

        A shared group plays on without this speaker, led by another member when
        this speaker led it, and the bridge is given a bounded attempt to re-join
        it so a device that was only briefly away comes back on its own. A solo
        group has nothing to re-join: leaving is what stops it. Either way the
        client stays registered, so the player survives to be grouped again.

        :param rejoin: Whether to line up a return to the group the bridge left.
            False for a stop the user asked for, which is not a failure to
            recover the speaker from.
        """
        if not (client := self._sendspin_client):
            return
        # Captured before leaving, which is what moves the client to a solo group.
        group = client.group
        if not (rejoin and await self._hand_over_led_session()):
            try:
                previous_group_id = await client.quiesce_to_solo_stopped()
            except Exception as err:  # noqa: BLE001 - library code, the speaker stays registered
                self.logger.warning(
                    "Could not take %s out of its Sendspin session: %s",
                    self.airplay_player.display_name,
                    err,
                )
                return
            if previous_group_id is None:
                return
        # Whichever way this give-up goes, an older schedule must not outlive it.
        self._cancel_rejoin()
        if not rejoin:
            return
        last_rejoin = self._last_rejoin
        if (
            last_rejoin is not None
            and time.monotonic() - last_rejoin < BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS
        ):
            self.logger.warning(
                "%s gave up again within %.0fs of being re-joined, leaving it out of the group",
                self.airplay_player.display_name,
                BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS,
            )
            return
        self._rejoin_task = self.mass.create_task(self._rejoin_attempts(group))

    async def _hand_over_led_session(self) -> bool:
        """
        Take the speaker out of the Sendspin session it leads, which plays on for its members.

        :return: Whether the session was handed over, or a new stream took the speaker back.
        """
        players = self.mass.players
        player = self.airplay_player.player
        if (
            player is None
            or not self.bridge_client_id
            or not (session := players.get_protocol(self.bridge_client_id))
            or session.synced_to
            # a client that plays alone lists itself as its only member
            or len(session.group_members) <= 1
        ):
            return False
        # Leaving the Sendspin group directly ends a leader's session for every member.
        # The group player or the controller hands it to a remaining member instead.
        try:
            async with players.get_group_and_player_lock(player.player_id):
                # unless a command that came first restarted the stream
                if self._is_streaming:
                    return True
                # or the group broke up meanwhile
                if session.synced_to or len(session.group_members) <= 1:
                    return False
                await players.handle_session_leader_loss(player, session)
        except Exception as err:  # noqa: BLE001 - the speaker still leaves the session itself
            self.logger.warning(
                "Could not hand the Sendspin session of %s over to its group: %s",
                self.airplay_player.display_name,
                err,
            )
            return False
        return True

    async def _rejoin_attempts(self, group: SendspinGroup) -> None:
        """
        Put the bridge back into the group a give-up took it out of.

        :param group: The Sendspin group the bridge left.
        """
        max_attempts = len(BRIDGE_REJOIN_ATTEMPT_DELAYS)
        for attempt, delay in enumerate(BRIDGE_REJOIN_ATTEMPT_DELAYS, start=1):
            await asyncio.sleep(delay)
            if not (client := self._sendspin_client):
                return
            if len(client.group.clients) > 1 or client.group.has_active_stream:
                # given a group or a stream of its own meanwhile: re-joining
                # would take the speaker away from whatever it was just given,
                # and adding it elsewhere stops the session it is playing
                self.logger.debug(
                    "Not re-joining %s: it is in use again already",
                    self.airplay_player.display_name,
                )
                return
            if any(transport.streams_elsewhere for transport in self._transports.values()):
                # the speaker is streaming natively: the re-join would restart
                # the transport and tear down a session that is not the bridge's
                self.logger.debug(
                    "Not re-joining %s: it is streaming outside the bridge",
                    self.airplay_player.display_name,
                )
                return
            if (player := self.airplay_player.player) and player.offline_by_power_control:
                # switched off on purpose, whatever the protocol still reads
                self.logger.debug(
                    "Not re-joining %s: it is switched off",
                    self.airplay_player.display_name,
                )
                return
            if not self.airplay_player.available:
                # a speaker that rebooted is missing from discovery for a while
                # after it starts answering again, so this is worth another go
                self.logger.debug(
                    "Not re-joining %s yet: the speaker is offline",
                    self.airplay_player.display_name,
                )
                continue
            if not group.clients:
                self.logger.debug(
                    "Not re-joining %s: the group it left no longer exists",
                    self.airplay_player.display_name,
                )
                return
            if not group.has_active_stream:
                # a re-join brings the speaker back into a stream that plays on without it
                self.logger.debug(
                    "Not re-joining %s: the group it left no longer plays",
                    self.airplay_player.display_name,
                )
                return
            try:
                await group.add_client(client)
            except Exception as err:  # noqa: BLE001 - a failed re-join attempt is retried
                self.logger.warning(
                    "Could not re-join %s to its Sendspin group (attempt %d/%d): %s",
                    self.airplay_player.display_name,
                    attempt,
                    max_attempts,
                    err,
                )
                continue
            # Stamped where the speaker actually rejoins, not where the attempt
            # was scheduled, so the guard holds whatever the delays above are.
            self._last_rejoin = time.monotonic()
            self.logger.info("Re-joined %s to its Sendspin group", self.airplay_player.display_name)
            return
        self.logger.warning(
            "Giving up on re-joining %s to its Sendspin group after %d attempt(s); "
            "the player stays idle",
            self.airplay_player.display_name,
            max_attempts,
        )

    def _cancel_rejoin(self) -> None:
        """Drop any pending attempt to re-join the Sendspin group."""
        rejoin_task = self._rejoin_task
        # never self-cancel: a re-join announces itself through the same
        # stream-start path that clears stale schedules. The handle also
        # survives such a call, so a later user action can still cancel the
        # retry loop between attempts.
        if rejoin_task is None or rejoin_task is asyncio.current_task():
            return
        self._rejoin_task = None
        if not rejoin_task.done():
            rejoin_task.cancel()

    def _on_audio_chunk(self, chunk: AudioChunk) -> None:
        """Handle audio chunk from Sendspin PushStream."""
        transports = list(self._transports.values())
        audible = [transport for transport in transports if not transport.silent]
        for transport in transports:
            if not self._is_streaming:
                # also when a speaker gave up, and the set with it
                return
            if transport.silent and not transport.starting and not _admits(transport, audible):
                # the device of a set joins once its speakers play: its session resets when
                # its SETUP precedes the one of a speaker (measured)
                continue
            transport.on_chunk(chunk)
        if self._is_streaming:
            # kept after the transports took it, or one restarting on it would get it twice
            self._keep_unplayed(chunk)

    def _keep_unplayed(self, chunk: AudioChunk) -> None:
        """
        Keep a chunk until the group played it, and drop the kept chunks it played already.

        :param chunk: The chunk Sendspin delivered.
        """
        unplayed = self._unplayed
        unplayed.append(chunk)
        now_us = self.sendspin_server.clock.now_us()
        while unplayed and unplayed[0].timestamp_us + unplayed[0].duration_us <= now_us:
            unplayed.popleft()

    def _unplayed_after(self, instant_us: int) -> list[AudioChunk]:
        """
        Return the kept chunks that end after an instant, in the order Sendspin delivered them.

        :param instant_us: The instant on the Sendspin clock.
        """
        return [
            chunk for chunk in self._unplayed if chunk.timestamp_us + chunk.duration_us > instant_us
        ]

    async def _stop_streaming(self) -> None:
        """Stop streaming (internal, called with lock held)."""
        self._is_streaming = False
        self._unplayed.clear()
        await asyncio.gather(*(transport.stop() for transport in self._transports.values()))

    def _sync_transports(self) -> list[_BridgeTransport]:
        """
        Keep a transport for every device the player plays on, and release the others.

        :return: The transports that were added.
        """
        endpoints = list(self.airplay_player.endpoints)
        if member := self.airplay_player.silent_member:
            endpoints.append(member)
        # a device that left the player gets a new chance when it comes back
        self._left_out.intersection_update(endpoint.protocol_id for endpoint in endpoints)
        wanted = {
            endpoint.protocol_id: endpoint
            for endpoint in endpoints
            if endpoint.protocol_id not in self._left_out
        }
        for protocol_id, transport in list(self._transports.items()):
            if wanted.get(protocol_id) is not transport.endpoint:
                del self._transports[protocol_id]
                transport.release()
        added = [
            _BridgeTransport(self, endpoint)
            for protocol_id, endpoint in wanted.items()
            if protocol_id not in self._transports
        ]
        for transport in added:
            self._transports[transport.endpoint.protocol_id] = transport
        return added

    def _on_transport_failed(self, transport: _BridgeTransport) -> None:
        """
        Handle a transport that could not start or keep its stream.

        A speaker that fails ends the stream of its set: a set plays on all of its speakers
        or not at all. A speaker that comes back while its set plays and fails before it joins
        is left out instead, until it comes back again; the set stops when no speaker is left in
        the stream. The device of a set never stops its speakers: it is added once more after a
        short wait, and left out of the stream when it fails again. One that ended its session
        itself (another sender took it over, or it went to sleep) is left out at once, unless a
        speaker of its set just set up again, which ends that session too.

        :param transport: The transport that failed.
        """
        if not transport.silent:
            if transport.joining_late:
                self.logger.warning(
                    "%s could not join, %s plays on without it",
                    transport.endpoint.display_name,
                    self.airplay_player.display_name,
                )
                self._leave_out(transport)
                self._abandon_unheard()
            else:
                self._abandon_streaming()
            return
        if (stream := transport.stream) is not None and stream.receiver_closed:
            set_up_at = self._speaker_set_up_at
            if set_up_at is None or (
                time.monotonic() - set_up_at >= AIRPLAY_SILENT_MEMBER_RESET_WINDOW
            ):
                self.logger.info(
                    "%s ended its session, its speakers play on without it",
                    transport.endpoint.display_name,
                )
                self._leave_out(transport)
                return
        if transport.retried:
            self.logger.warning(
                "%s failed again, its speakers play on without it",
                transport.endpoint.display_name,
            )
            self._leave_out(transport)
            return
        transport.retried = True
        transport.restart()
        # a session to an Apple TV that reset stays up when opened some seconds later (measured)
        transport.not_before = time.monotonic() + AIRPLAY_SILENT_MEMBER_REJOIN_DELAY

    def _leave_out(self, transport: _BridgeTransport) -> None:
        """
        Leave a device out of the current stream, until it leaves the player and comes back.

        :param transport: The transport of the device.
        """
        self._left_out.add(transport.endpoint.protocol_id)
        self._transports.pop(transport.endpoint.protocol_id, None)
        transport.release()

    def _abandon_unheard(self) -> bool:
        """
        Give up on the stream when none of the devices left in it is heard.

        :return: Whether the stream was given up on.
        """
        if any(not transport.silent for transport in self._transports.values()):
            return False
        self.logger.info(
            "No speaker of %s is left in its stream, it stops playing",
            self.airplay_player.display_name,
        )
        self._abandon_streaming()
        return True

    def _renew_silent_retry(self) -> None:
        """Give the device of a set its retry back: a speaker that sets up again resets it."""
        if not (
            silent := [transport for transport in self._transports.values() if transport.silent]
        ):
            return
        self._speaker_set_up_at = time.monotonic()
        for transport in silent:
            transport.retried = False


class SendspinBridgeManager(SendspinBridgeManagerBase[SendspinAirPlayBridge]):
    """Manages Sendspin bridges for all AirPlay players."""

    bridge_priority: ClassVar[int] = 20

    def resolve_shared_ptp(self, bridge: SendspinAirPlayBridge) -> bool:
        """
        Return whether a bridge's next cli process attaches to the shared PTP clock.

        One Sendspin group must not mix the two timing sources: a member that
        does not attach times itself off NTP instead, which the binary anchors
        differently from PTP, and the two drift audibly apart. Bridges in a group
        can start minutes apart and keep a warm process across a track change, so
        the decision its group already runs on wins; only a group without one
        asks the daemon.

        The daemon is read as it stands rather than waited for (unlike a native
        sync group, which can afford the wait): a bridge's start lead is fixed
        before this point, so waiting here would push its anchor past the audio
        Sendspin already scheduled. A group starting inside the daemon's spawn
        window therefore degrades to NTP together, for that session.

        :param bridge: The bridge about to spawn a cli process.
        """
        decision = self.group_shared_ptp(bridge)
        if decision is None:
            decision = cast("AirPlayProvider", self.provider).ptp_daemon_ready
        return decision

    def group_shared_ptp(self, bridge: SendspinAirPlayBridge) -> bool | None:
        """
        Return the shared-PTP decision the rest of a bridge's Sendspin group runs on.

        None when no other member of the group has a cli process carrying one,
        which leaves the bridge free to decide for the group itself.

        :param bridge: The bridge asking about its group.
        """
        if not (group := bridge.sendspin_group):
            return None
        for sibling in self._bridges.values():
            if sibling is bridge or sibling.sendspin_group is not group:
                continue
            if (decision := sibling.active_shared_ptp) is not None:
                return decision
        return None

    def get_transport_command_target(self, protocol_id: str) -> str | None:
        """
        Return the player whose Sendspin session controls an AirPlay bridge.

        :param protocol_id: The id of the AirPlay protocol reporting the command.
        :return: The id of the player of the Sendspin sync leader of the bridge client,
            else of the player the bridge client belongs to; None when Sendspin does not
            currently control the AirPlay protocol.
        """
        if not (bridge := self._bridges.get(protocol_id)):
            return None
        if not bridge.owns_airplay_stream:
            return None
        if not (bridge_client_id := bridge.bridge_client_id):
            return None
        if not (bridge_client := self.mass.players.get_protocol(bridge_client_id)):
            return None
        if (sync_leader_id := bridge_client.synced_to) and (
            sync_leader := self.mass.players.get_player_by_protocol(sync_leader_id)
        ):
            return sync_leader.player_id
        return bridge_client.player.player_id if bridge_client.player else None

    def stop_streaming(self, protocol_id: str) -> bool:
        """
        Stop streaming for a bridged AirPlay protocol.

        :param protocol_id: The id of the AirPlay protocol.
        :return: True if a bridge was found and stopped, False otherwise.
        """
        if bridge := self._bridges.get(protocol_id):
            bridge.stop_streaming()
            return True
        return False

    def sync_volume(self, protocol_id: str) -> None:
        """
        Adopt the volume and mute an AirPlay protocol reports into its bridge.

        Call it whenever the AirPlay protocol's own volume or mute changed, such as by
        the device's volume feedback: the bridge client reports what its bridge role
        holds, which is the volume of the player while it plays over Sendspin.

        :param protocol_id: The id of the AirPlay protocol.
        """
        if bridge := self._bridges.get(protocol_id):
            bridge.sync_role_volume_state()

    def update_endpoints(self, protocol_id: str) -> None:
        """
        Have the bridge of an AirPlay protocol follow the devices its player plays on.

        Call it when those changed: a speaker of its set came, went or changed, or the set
        took its device in or out.

        :param protocol_id: The id of the AirPlay protocol.
        """
        if bridge := self._bridges.get(protocol_id):
            bridge.update_endpoints()

    def qualifies(self, player: PlayerProtocol) -> bool:
        """Return whether an AirPlay player qualifies for a Sendspin bridge."""
        return get_bridge_client_id(cast("AirPlayPlayer", player)) is not None

    def _own_client_id(self, player: PlayerProtocol) -> str | None:
        """Return the Sendspin client_id a bridge gives the device of an AirPlay player."""
        return get_bridge_client_id(cast("AirPlayPlayer", player))

    def _create_bridge(self, player: PlayerProtocol) -> SendspinAirPlayBridge:
        """Create a bridge instance for an AirPlay player."""
        sendspin_server = self.sendspin_server
        assert sendspin_server is not None  # guaranteed by _lifecycle_allows_bridge
        return SendspinAirPlayBridge(
            cast("AirPlayProvider", self.provider),
            cast("AirPlayPlayer", player),
            sendspin_server,
        )

    def _on_player_state_updated(
        self, updated_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Follow a player with the bridges of its AirPlay protocols: its volume and its outputs."""
        if changed_values.keys() & _VOLUME_STATE_FIELDS:
            for protocol_id in updated_player.attached_protocols:
                self.sync_volume(protocol_id)
        super()._on_player_state_updated(updated_player, changed_values)


class _BridgeTransport:
    """
    The stream a bridge feeds one AirPlay device: its anchor on the Sendspin timeline and writer.

    The device is the bridged player itself or a device it plays on: a speaker of its set, or
    the device of the set, which is fed silence and gets no volume.
    """

    def __init__(self, bridge: SendspinAirPlayBridge, endpoint: AirPlayPlayer) -> None:
        """
        Initialize the transport.

        :param bridge: The bridge the transport belongs to.
        :param endpoint: The AirPlay device the transport feeds.
        """
        self.endpoint = endpoint
        self.mass = bridge.mass
        self.logger = bridge.logger
        self._bridge = bridge
        # For the device of a set: whether it was added once more after failing in this
        # stream, and the monotonic instant before which it does not start again.
        self.retried = False
        self.not_before = 0.0
        # Whether the transport joins a stream that plays already and is not anchored yet.
        self.joining_late = False
        self._airplay_stream: AirPlayStream | None = None
        # Shared-PTP decision the transport's current cli process was spawned with
        # (None when no process carries one). A warm reuse keeps the flag baked
        # into that process, so the group matches what is really running instead
        # of deciding again per stream.
        self._use_shared_ptp: bool | None = None
        # Frames handed to the CLI since the start anchor. Byte 0 of that stream is
        # audible at _drop_until_us and the device plays on at a fixed rate, so this
        # counter is also the write cursor's position on the Sendspin timeline.
        self._queued_frames: int = 0
        self._drop_until_us: int = 0
        # Playout shift (seconds) already folded into the anchor from the binary's
        # own mid-stream re-anchors. The binary zeroes its running total on every
        # START, so this baseline is cleared wherever the anchor is (re)established.
        self._applied_shift_seconds: float = 0.0
        # Whether a folded playout shift is still being trimmed off the content.
        # Distinguishes the realignment that correction produces from Sendspin
        # timeline drift, which is the only one worth reporting.
        self._absorbing_shift: bool = False
        # Unix-epoch ms at which byte 0 written to the CLI is audible (0 = unset).
        # Used to pace writes so the device buffer stays bounded (see _cli_writer).
        self._start_unix_ms: int = 0
        # What the CLI process had been written when its stream was anchored, plus the
        # audio taken back from it since: the bytes written beyond it are the audio the
        # CLI holds from the anchor on.
        self._anchor_bytes_written: int = 0
        self._write_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._writer_task: asyncio.Task[None] | None = None
        # The start that currently owns the transport. Every step of the start path
        # compares itself against this to tell whether it may still touch the
        # transport, so it is published before that task runs (see on_chunk).
        self._airplay_stream_start_task: asyncio.Task[None] | None = None
        self._airplay_stream_ready = asyncio.Event()
        # Whether the current stream has been anchored with its first START.
        self._started = False
        # Whether _drop_until_us reflects the instant the binary acked. Until it
        # does, arriving chunks are held instead of placed.
        self._anchor_settled = False
        # Chunks delivered while the anchor is still being negotiated. Held as
        # chunks rather than queued bytes because _align_chunk places bytes
        # relative to _drop_until_us, which the ack is about to move.
        self._held_chunks: deque[AudioChunk] = deque()
        # Running total of the held chunks' duration, kept alongside the deque so
        # the cap does not re-sum the whole backlog on every chunk.
        self._held_us: int = 0
        self._cleanup_task: asyncio.Task[None] | None = None
        # Monotonic instant of the last recovery from a lost transport (None when
        # none happened yet), used to tell a one-off loss from a flapping device.
        self._last_transport_recovery: float | None = None

    @property
    def silent(self) -> bool:
        """Return whether the device is not heard: the device of a set, which is fed silence."""
        return not self.endpoint.renders_audio

    @property
    def stream(self) -> AirPlayStream | None:
        """Return the stream the transport feeds, None without one."""
        return self._airplay_stream

    @property
    def use_shared_ptp(self) -> bool | None:
        """Return the shared-PTP decision the cli process of the transport runs with."""
        return self._use_shared_ptp

    @property
    def owns_stream(self) -> bool:
        """Return whether the transport owns the current stream of its device."""
        return self._airplay_stream is not None and self.endpoint.stream is self._airplay_stream

    @property
    def streams_elsewhere(self) -> bool:
        """Return whether the device plays a stream that is not the transport's."""
        return self.endpoint.stream is not None and not self.owns_stream

    @property
    def anchored(self) -> bool:
        """Return whether the stream of the transport plays on the Sendspin timeline."""
        return self._anchor_settled

    @property
    def replace_lead_ms(self) -> int:
        """Return how far ahead of now (ms) the CLI can still give back audio, 0 without a CLI."""
        if (stream := self._airplay_stream) is None:
            return 0
        # a negative sync offset has the device play that much ahead of the timeline
        return stream.delivery_lead_ms - min(0, self.endpoint.sync_offset_ms)

    @property
    def warm_start_lead_ms(self) -> int:
        """Return the least lead (ms) at which a restart on the kept CLI plays its first audio."""
        # the flush ahead of the START takes its time out of the lead
        return self._warm_anchor_lead_ms(self._airplay_stream) + BRIDGE_REPLACE_MARGIN_MS

    @property
    def min_buffer_ms(self) -> int:
        """Return how far ahead of the timeline of the group (ms) the device is fed at least."""
        # A deeper receiver queue that is set for the device has to be filled. It is reported
        # before the stream starts: more buffer from then on moves the audio of the group.
        depth_ms = (
            self.endpoint.buffer_depth_ms
            if self.endpoint.protocol == StreamingProtocol.AIRPLAY2
            else 0
        )
        # a negative sync offset has the device play earlier than the group
        return max(BRIDGE_MIN_BUFFER_MS, depth_ms) - min(0, self.endpoint.sync_offset_ms)

    @property
    def starting(self) -> bool:
        """Return whether a start was set off for the current stream."""
        return self._airplay_stream_start_task is not None

    @property
    def start_in_progress(self) -> bool:
        """Return whether the start set off for the current stream has not finished yet."""
        return (task := self._airplay_stream_start_task) is not None and not task.done()

    @property
    def warm_eligible(self) -> bool:
        """Return whether the stream can absorb a new stream via flush-refill."""
        return self._stream_is_warm_eligible()

    @property
    def is_idle(self) -> bool:
        """Return whether the transport holds no stream, writer or pending start."""
        return (
            self._airplay_stream is None
            and self._writer_task is None
            and self._airplay_stream_start_task is None
        )

    def can_reuse_warm(self) -> bool:
        """
        Return whether the next Sendspin stream can ride the current cli process.

        On top of the process being reusable, it has to play the format the bridge
        plays now, and the shared-PTP flag it was spawned with has to still be the
        one its group runs on: a bridge regrouped onto the other timing source needs
        a fresh process to change that flag.
        """
        stream = self._airplay_stream
        if stream is None or not self._stream_is_warm_eligible():
            return False
        if stream.pcm_format != self._bridge.pcm_format or not stream.plays_chosen_codec:
            # the binary plays the format and codec it was spawned with
            return False
        if self._use_shared_ptp is None:
            # A legacy RAOP process carries no timing decision, so it cannot be
            # on the wrong one and respawning it would change nothing.
            return True
        group_decision = self._bridge.provider.bridge_manager.group_shared_ptp(self._bridge)
        return group_decision is None or group_decision == self._use_shared_ptp

    def reset_recovery(self) -> None:
        """Give the transport a fresh recovery budget, as every Sendspin stream gets one."""
        self._last_transport_recovery = None
        self.retried = False
        self.not_before = 0.0
        self.joining_late = False

    def reset_for_stream(self) -> None:
        """Release what the previous Sendspin stream left, except a stream to reuse warm."""
        # Capture and detach old stream resources before scheduling their cleanup.
        # This prevents the async cleanup from accidentally destroying the new
        # stream's resources, which reuse the same instance variables. A warm-
        # eligible stream is kept out of the snapshot entirely so it survives
        # into the new stream instead of being torn down.
        keep_stream = self.can_reuse_warm()
        old_stream = None if keep_stream else self._airplay_stream
        old_writer_task = self._writer_task
        old_stream_start_task = self._airplay_stream_start_task

        if not keep_stream:
            if old_stream is not None:
                old_stream.superseded = True
            self._airplay_stream = None
            # The player's reference is left in place either way: a native
            # session is the start task's to stop before it spawns, and the
            # bridge's own old stream stays published until the cleanup below
            # actually has it off the receiver.
            self._use_shared_ptp = None
        self._writer_task = None
        self._airplay_stream_start_task = None
        self._airplay_stream_ready.clear()

        if old_stream or old_writer_task or old_stream_start_task:
            prev_cleanup = self._cleanup_task
            self._cleanup_task = self.mass.create_task(
                self._cleanup_old_stream(
                    old_stream, old_writer_task, old_stream_start_task, prev_cleanup
                )
            )

        self._queued_frames = 0
        self._drop_until_us = 0
        self._start_unix_ms = 0
        self._started = keep_stream
        self._anchor_settled = False
        self._held_chunks.clear()
        self._held_us = 0

    def restart(self) -> None:
        """
        Release the current stream and arm a fresh one for the next chunk.

        Leaves the transport unanchored with a running writer, so the next chunk
        Sendspin delivers starts a stream and anchors it where that chunk sits on
        the group's timeline. A warm-eligible stream is the exception: it is kept
        so the new media rides its flush-refill instead.
        """
        # The stream might not yet be cleaned up completely (on rapid skips for example).
        # A warm-eligible stream is kept out of the snapshot so it survives into the
        # new stream instead of being torn down (see can_reuse_warm).
        keep_stream = self.can_reuse_warm()
        old_stream = None if keep_stream else self._airplay_stream
        old_writer_task = self._writer_task
        old_stream_start_task = self._airplay_stream_start_task

        if not keep_stream:
            if old_stream is not None:
                old_stream.superseded = True
            self._airplay_stream = None
            # Left published for the start task or the cleanup to clear, exactly
            # as in reset_for_stream.
            self._use_shared_ptp = None
        self._writer_task = None
        self._airplay_stream_start_task = None

        if old_stream or old_writer_task or old_stream_start_task:
            prev_cleanup = self._cleanup_task
            self._cleanup_task = self.mass.create_task(
                self._cleanup_old_stream(
                    old_stream, old_writer_task, old_stream_start_task, prev_cleanup
                )
            )

        self._airplay_stream_ready.clear()
        self._queued_frames = 0
        self._drop_until_us = 0
        self._start_unix_ms = 0
        self._started = keep_stream
        self._anchor_settled = False
        self._held_chunks.clear()
        self._held_us = 0
        if not keep_stream:
            self._bridge._refresh_bridge_timing()
        # Drain stale audio data from the previous stream
        while not self._write_queue.empty():
            self._write_queue.get_nowait()
        self._writer_task = self.mass.create_task(self._cli_writer())
        self.logger.info(
            "Bridge writer started for %s, awaiting first chunk",
            self.endpoint.display_name,
        )

    def restart_mid_stream(self) -> None:
        """
        Release the current stream and start a fresh one where a late joiner starts.

        The fresh stream starts on the audio the bridge still holds from that instant on, or
        on the next chunk Sendspin delivers when it holds none. The device of a set is only
        armed for the next chunk: it starts where its speakers play, once they do.
        """
        self.restart()
        if self.silent:
            return
        # where Sendspin starts a cold late joiner: a lost stream no longer runs, and an added
        # transport has none
        join_us = self._bridge.sendspin_server.clock.now_us() + BRIDGE_COLD_START_LEAD_MS * 1000
        if chunks := self._bridge._unplayed_after(join_us):
            self._set_off_start(chunks[0])
            for chunk in chunks:
                self._hold_chunk(chunk)

    def end_stream(self) -> None:
        """Forget the write cursor of a Sendspin stream that ended."""
        self._queued_frames = 0

    def clear_from(self, from_us: int) -> None:
        """
        Drop the audio from a server-clock time on, which Sendspin delivers again.

        Audio the CLI was written already is taken back from it. What the CLI sent to the
        device by then plays as it was, and the audio delivered again follows it in time.

        :param from_us: The server-clock time Sendspin delivers the audio again from.
        """
        if not self._anchor_settled:
            self._held_chunks = deque(
                chunk for chunk in self._held_chunks if chunk.timestamp_us < from_us
            )
            self._held_us = sum(chunk.duration_us for chunk in self._held_chunks)
            return
        pcm_format = self._bridge.pcm_format
        cut_frames = max(
            0, round((from_us - self._drop_until_us) * pcm_format.sample_rate / 1_000_000)
        )
        if cut_frames >= self._queued_frames:
            return
        bytes_per_frame = cli_frame_size(pcm_format)
        written_frames = self._written_bytes() // bytes_per_frame
        keep_bytes = max(0, cut_frames - written_frames) * bytes_per_frame
        for _ in range(self._write_queue.qsize()):
            data = self._write_queue.get_nowait()
            if data is None:
                self._write_queue.put_nowait(None)
            elif keep_bytes:
                self._write_queue.put_nowait(data[:keep_bytes])
                keep_bytes -= min(keep_bytes, len(data))
        self._queued_frames = cut_frames
        if cut_frames < written_frames and (stream := self._airplay_stream) is not None:
            tail_bytes = (written_frames - cut_frames) * bytes_per_frame
            # the tail as of now: the writer goes on from the cut, with no write in between
            take_back = stream.replace_written_audio(tail_bytes)
            self._anchor_bytes_written += tail_bytes
            self.mass.create_task(
                self._take_back_written_audio(
                    stream, self._airplay_stream_start_task, tail_bytes, take_back
                )
            )

    def on_chunk(self, chunk: AudioChunk) -> None:
        """Handle an audio chunk from the Sendspin PushStream of the bridge."""
        # Detect a done/failed protocol start task and stop streaming
        if self._airplay_stream_start_task is not None and self._airplay_stream_start_task.done():
            exc = (
                self._airplay_stream_start_task.exception()
                if not self._airplay_stream_start_task.cancelled()
                else None
            )
            if self._airplay_stream_start_task.cancelled() or exc:
                self.logger.warning(
                    "Protocol start task failed for %s, stopping streaming",
                    self.endpoint.display_name,
                )
                self._bridge._on_transport_failed(self)
                return

        if self._transport_lost():
            stream = self._airplay_stream
            if not self.silent and stream is not None and stream.receiver_closed:
                # another sender took the receiver over: it is left to that sender, and a set
                # plays on all of its speakers or not at all
                self._bridge._yield_to_other_sender()
                return
            if not self._recover_transport():
                return

        if self._airplay_stream_start_task is None:
            self._set_off_start(chunk)

        if not self._anchor_settled:
            # The binary has not acked its anchor yet, and that ack moves
            # _drop_until_us. Hold the chunk instead of placing it against a
            # reference that is about to change.
            self._hold_chunk(chunk)
            return

        self._absorb_playout_shift()

        # Drop chunks that end entirely before the target start time.
        chunk_end_us = chunk.timestamp_us + chunk.duration_us
        if self._drop_until_us and chunk_end_us <= self._drop_until_us:
            return

        self._align_chunk(chunk)

    def schedule_cleanup(self) -> None:
        """
        Detach the current stream resources and tear them down in the background.

        The detach is synchronous, so the teardown works on what the bridge held
        at this instant instead of reading the fields back across its awaits, by
        which time a new stream may own them.
        """
        stream, writer_task, start_task = self._detach_stream_state()
        prev_cleanup = self._cleanup_task
        self._cleanup_task = self.mass.create_task(
            self._cleanup_old_stream(stream, writer_task, start_task, prev_cleanup)
        )

    def release(self) -> None:
        """Stop feeding the device and hand the current stream to the cleanup path."""
        self._use_shared_ptp = None
        self._held_chunks.clear()
        self._held_us = 0
        self.schedule_cleanup()
        # unblock a writer still waiting for a stream that will never be ready
        self._airplay_stream_ready.set()

    def park(self) -> None:
        """Stop feeding the device and drop the audio queued for it, keeping its stream."""
        if (writer_task := self._writer_task) is not None:
            self._writer_task = None
            writer_task.cancel()
        while not self._write_queue.empty():
            self._write_queue.get_nowait()

    async def stop(self) -> None:
        """Stop feeding the device and tear its stream down."""
        stream, writer_task, start_task = self._detach_stream_state()
        await self._cleanup_old_stream(stream, writer_task, start_task)

    def _stream_is_warm_eligible(self) -> bool:
        """
        Return whether the current AirPlayStream can absorb a new stream via flush-refill.

        A kept stream must still be running, already connected, and already
        anchored with its first START. Every streaming route rides the same
        persistent stdin flush-refill.
        """
        stream = self._airplay_stream
        return stream is not None and stream.running and stream.connected and self._started

    def _resolve_shared_ptp(self) -> bool | None:
        """
        Decide whether the cli process about to be spawned attaches to the shared PTP clock.

        None for a player that does not stream native AirPlay 2, whose process
        carries no timing decision for the group to match.
        """
        if self.endpoint.protocol != StreamingProtocol.AIRPLAY2:
            return None
        return self._bridge._resolve_shared_ptp()

    async def _start_protocol_from_chunk(self) -> None:
        """Start the AirPlay CLI process and protocol."""
        try:
            # Ensure the old CLI process is fully stopped before starting a new one.
            # Without this, both old and new processes could try to connect to the
            # same AirPlay device simultaneously. Awaited BEFORE the spawn lock
            # below and never under it: the cleanup takes that same lock, so the
            # two orders cannot be swapped.
            cleanup = self._cleanup_task
            if cleanup and not cleanup.done():
                await cleanup
            # the standby of a parked stream lands before the flush that resumes it
            park = self._bridge._park_task
            if park and not park.done():
                await asyncio.shield(park)

            if asyncio.current_task() is not self._airplay_stream_start_task:
                # A newer stream start owns the transport and everything it holds:
                # neither the kept stream nor the receiver is this task's to touch.
                return

            # The native start path takes the same lock around its own displace-
            # connect-publish sequence, so the two can no longer interleave into
            # two cli processes on one receiver.
            async with self.endpoint.stream_spawn_lock:
                if asyncio.current_task() is not self._airplay_stream_start_task:
                    # A newer stream start took the transport over while this one
                    # waited for the spawn lock.
                    return

                # A player stream the bridge does not own is a live native session
                # being displaced by this start. Stop it before the new process
                # pairs with the receiver: two cli processes on one receiver reset
                # each other's RTSP channel and both sessions die.
                displaced_stream = self.endpoint.stream
                if displaced_stream is not None and displaced_stream is not self._airplay_stream:
                    await self._stop_displaced_stream(displaced_stream)
                    if self.endpoint.stream is displaced_stream:
                        self.endpoint.stream = None
                    if asyncio.current_task() is not self._airplay_stream_start_task:
                        # A newer stream start took the transport over while the
                        # displaced session was being stopped.
                        return

                # A kept, still-connected stream (see _stream_is_warm_eligible,
                # checked by the stream-start callbacks) absorbs the new media via a
                # flush-refill on the SAME cli stdin instead of a cold reconnect.
                kept_stream = self._airplay_stream
                if kept_stream is not None:
                    if await self._start_warm_stream(kept_stream):
                        return
                    if asyncio.current_task() is not self._airplay_stream_start_task:
                        # Not a failure: a newer stream start owns the transport and the
                        # kept stream, so neither is this task's to tear down.
                        return
                    # Warm handover failed - tear down the kept stream and fall through
                    # to the cold path below, which spawns a fresh process.
                    with suppress(Exception):
                        await kept_stream.stop(force=True)
                    self._airplay_stream = None
                    if self.endpoint.stream is kept_stream:
                        self.endpoint.stream = None
                    self._use_shared_ptp = None

                # On a rapid skip, _on_bridge_stream_start snapshots self._airplay_stream
                # for cleanup. If we assigned it earlier, the new stream would be missed
                # and leaked. Only publish once connect() succeeds and this task is current.
                await self._start_cold_stream(
                    AirPlayStream(self.endpoint, pcm_format=self._bridge.pcm_format)
                )
        except Exception as err:  # noqa: BLE001 - a failed start is logged and cleaned up
            self.logger.error(
                "Failed to start AirPlay protocol for %s: %s",
                self.endpoint.display_name,
                err,
            )
            if asyncio.current_task() is not self._airplay_stream_start_task:
                # A newer stream start owns the transport: its backlog, writer gate
                # and stream must survive this task's failure untouched.
                self.logger.debug(
                    "Superseded AirPlay start for %s failed, leaving the newer stream alone",
                    self.endpoint.display_name,
                )
                return
            self._bridge._on_transport_failed(self)

    async def _stop_displaced_stream(self, stream: AirPlayStream) -> None:
        """
        Release the speaker from a session the bridge is taking it away from.

        Lets a failure to release the transport propagate, so the caller never
        adds a second cli process to a receiver that is still serving one.

        :param stream: The stream currently published on the AirPlay player.
        """
        # Only the transport and its session are this method's: native group membership
        # belongs to the player controller, which releases it in the grouping command that
        # hands the speaker over.
        if stream.running:
            # An idle player keeps its last stream published, so only a live one
            # is worth reporting as displaced.
            self.logger.debug(
                "Stopping the session already running on %s before bridging it to Sendspin",
                self.endpoint.display_name,
            )
        await stream.stop(force=True)
        if stream.session is None:
            return
        try:
            # Bookkeeping only, the transport is already gone: this releases the
            # speaker from the session's client list and ends a session left
            # without clients, so its audio source is not left running.
            await stream.session.remove_client(self.endpoint, reason="displaced by sendspin bridge")
        except Exception as err:  # noqa: BLE001 - bookkeeping only, the transport is already gone
            self.logger.warning(
                "Could not release %s from its previous session: %s",
                self.endpoint.display_name,
                err,
            )

    async def _start_cold_stream(self, stream: AirPlayStream) -> bool:
        """
        Connect a fresh bridge transport and anchor its first START.

        :param stream: New AirPlay stream to start.
        :return: True when the stream is anchored, False when superseded.
        """
        if asyncio.current_task() is not self._airplay_stream_start_task:
            # A newer stream start owns the transport. The stream handed in is not
            # connected yet, so there is nothing to tear down: returning here
            # keeps a second session off the receiver and leaves the timing
            # decision the newer start recorded alone.
            return False
        try:
            # Resolving and recording the decision never awaits, so two bridges
            # starting together cannot both find their group still undecided.
            self._use_shared_ptp = self._resolve_shared_ptp()
            # A cold connect is the only path that can still act on the latch, so the
            # release belongs here: a kept process never reaches this point.
            self.endpoint.release_foreign_mute_latch()
            await stream.connect(self._use_shared_ptp)
            await stream.wait_for_connection()
            if asyncio.current_task() is not self._airplay_stream_start_task:
                await stream.stop(force=True)
                return False
            self._airplay_stream = stream
            self.endpoint.stream = stream
            if await self._anchor_stream(stream, warm=False):
                return True
            # A superseded cold stream is this task's to tear down: it was
            # connected here and no other start owns it (unlike the warm path,
            # where the kept stream belongs to the newer start). Only unpublish
            # what still points at it, so a newer owner's assignment survives.
            with suppress(Exception):
                await stream.stop(force=True)
            if self._airplay_stream is stream:
                self._airplay_stream = None
            if self.endpoint.stream is stream:
                self.endpoint.stream = None
            return False
        except BaseException:
            with suppress(Exception):
                await stream.stop(force=True)
            raise

    async def _start_warm_stream(self, stream: AirPlayStream) -> bool:
        """
        Flush a kept, still-connected stream and resume it on the new track.

        The stream is flushed in place (the binary's input ring and stdin
        drained) while its connection stays alive, then the new PCM is fed into
        the SAME cli stdin and re-anchored with a single START. Returns True once
        resumed; any failure returns False so the caller falls back to a cold
        restart.

        :param stream: The kept AirPlayStream to flush and resume.
        """
        try:
            if not await stream.flush():
                return False
            if asyncio.current_task() is not self._airplay_stream_start_task:
                # A newer stream start owns the transport; leave the stream to it.
                return False
            return await self._anchor_stream(stream, warm=True)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - any failure falls back to a cold restart
            self.logger.warning(
                "Warm handover failed for %s (%r), falling back to a cold restart",
                self.endpoint.display_name,
                err,
            )
            return False

    async def _anchor_stream(self, stream: AirPlayStream, *, warm: bool) -> bool:
        """
        Anchor a connected stream on the Sendspin timeline and release the writer.

        Commands the START, then maps the bridge's content onto the instant the
        binary acked rather than the one that was asked for, so the device plays
        the same audio at the same time as the rest of the Sendspin group. The
        writer stays blocked until that mapping is in place.

        :param stream: The connected AirPlay stream to anchor.
        :param warm: True when re-anchoring a kept, still-connected stream, whose
            queued audio the new anchor has to clear.
        :return: True when the stream is anchored, False when superseded.
        """
        # A stalled receiver is anchored anyway, like a group start and unlike a
        # late joiner: a joiner is dropped because the session plays on without
        # it, while here it would stop the speaker - and a stall is not evidence
        # enough for that (a receiver that begins probing late still comes
        # good). The stream itself warns about the stall once.
        _, ready_at_unix_ms = await stream.wait_clock_ready(
            timeout=AIRPLAY_CLOCK_READY_TIMEOUT_MS / 1000
        )
        sendspin_now_us = self._bridge.sendspin_server.clock.now_us()
        unix_now = cli_clock_time(self.mass.timeline_clock)
        now_ms = int(unix_now * 1000)
        # The instant Sendspin wants the first chunk we hold to be audible; the
        # anchor never precedes it, so nothing Sendspin scheduled is thrown away.
        first_chunk_unix_ms = sendspin_audible_instant_to_unix_ms(
            self._drop_until_us, sendspin_now_us, unix_now
        )
        adjust_ms = self.endpoint.sync_offset_ms
        floor_ms = self._warm_anchor_lead_ms(stream) if warm else AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS
        anchor_ms = max(now_ms + floor_ms, first_chunk_unix_ms)
        if ready_at_unix_ms:
            anchor_ms = max(anchor_ms, ready_at_unix_ms + AIRPLAY_CLOCK_READY_LEAD_MS)
        if warm and stream.flushed_head_unix_ms > 0:
            # nor before the audio a splice-timeline receiver still queues behind its flushed head
            anchor_ms = max(
                anchor_ms,
                stream.flushed_head_unix_ms - adjust_ms + AIRPLAY_SPLICE_LEAD_MARGIN_MS,
            )
        commanded_ms = anchor_ms + adjust_ms

        # The writer stays gated until this anchor is settled, so the bridge has
        # written nothing for this stream and anything the binary reports pending
        # was left behind by an earlier one. The START would anchor that as its
        # first sample and leave every chunk after it late by the same amount,
        # which no later realignment can see: the cursor counts only what the
        # bridge queued itself. Reported rather than acted on, because the reading
        # is best effort -- it depends on the status line having been parsed by
        # now -- so falling back to a cold restart on it would trade a fault that
        # should no longer happen for one that would.
        if stream.audio_pending_ms:
            self.logger.warning(
                "%s still had %d ms of earlier audio pending when its anchor was "
                "commanded; its content will play that late",
                self.endpoint.display_name,
                stream.audio_pending_ms,
            )

        # Always a join: the Sendspin timeline is the group's, never the bridge's
        # to set, so the binary reports the instant it really scheduled - holding
        # its ack until the receiver clock verification resolves whenever that
        # verification is armed.
        acked_adjusted = await stream.start(commanded_ms, join=True)

        # The ack can be held for seconds, so re-check ownership before touching
        # any state a newer stream start may already own.
        if (
            asyncio.current_task() is not self._airplay_stream_start_task
            or self._airplay_stream is not stream
        ):
            return False
        # The command carries the device's sync offset; the group timeline does not.
        acked_timeline_ms = acked_adjusted - adjust_ms
        sendspin_now_us = self._bridge.sendspin_server.clock.now_us()
        unix_now = cli_clock_time(self.mass.timeline_clock)
        anchor_us = unix_ms_to_sendspin_audible_instant(
            acked_timeline_ms, sendspin_now_us, unix_now
        )
        skipped_us = anchor_us - self._drop_until_us
        self._start_unix_ms = acked_adjusted
        self._drop_until_us = anchor_us
        self._queued_frames = 0
        self._anchor_bytes_written = stream.audio_bytes_written
        # A START re-anchors the binary's playout from scratch and zeroes the
        # total it reports, so the bridge's baseline starts over with it.
        self._applied_shift_seconds = 0.0
        self._absorbing_shift = False
        self._anchor_settled = True
        self._started = True
        self.joining_late = False
        self._bridge._refresh_bridge_timing()
        # Replay what arrived while the anchor was being settled before yielding
        # to the loop, so the backlog stays ahead of whatever _on_audio_chunk
        # delivers next.
        held = list(self._held_chunks)
        self._held_chunks.clear()
        self._held_us = 0
        for chunk in held:
            if chunk.timestamp_us + chunk.duration_us <= self._drop_until_us:
                continue
            self._align_chunk(chunk)
        self._airplay_stream_ready.set()

        # The content shift is signed: a later anchor skips content, an earlier
        # one (the binary is free to ack either way) pads silence up to it.
        self.logger.info(
            "Bridge protocol %s for %s (start_unix_ms=%d, acked %+d ms off the commanded "
            "instant, content shifted %+.0f ms)",
            "resumed" if warm else "started",
            self.endpoint.display_name,
            acked_adjusted,
            acked_adjusted - commanded_ms,
            skipped_us / 1000,
        )
        if skipped_us > 500_000 and not self.silent:
            self.logger.warning(
                "AirPlay start for %s dropped %.0fms of audio: Sendspin scheduled the first "
                "chunk %.0fms ahead but the device could not be audible before %.0fms",
                self.endpoint.display_name,
                skipped_us / 1000,
                first_chunk_unix_ms - now_ms,
                acked_timeline_ms - now_ms,
            )
        return True

    async def _cleanup_old_stream(
        self,
        stream: AirPlayStream | None,
        writer_task: asyncio.Task[None] | None,
        stream_start_task: asyncio.Task[None] | None,
        prev_cleanup: asyncio.Task[None] | None = None,
    ) -> None:
        """
        Clean up captured resources from a previous stream.

        Leaves the player idle at position 0 unless a newer stream owns it.

        Unlike _stop_streaming(), this operates on explicitly captured references
        rather than instance variables. This prevents a race condition where the
        async cleanup runs after a new stream has already reused the instance
        variables, accidentally destroying the new stream's protocol/writer.

        :param stream: The old AirPlay stream to stop.
        :param writer_task: The old writer task to cancel.
        :param stream_start_task: The old stream start task to cancel.
        :param prev_cleanup: A prior cleanup task to await first (chaining).
        """
        # Wait for any chained prior cleanup to complete first
        if prev_cleanup and not prev_cleanup.done():
            with suppress(Exception):
                await prev_cleanup

        # Cancelled before the spawn lock is taken: a start task holding it only
        # lets go once it unwinds, so waiting for the lock first would leave
        # nobody to ask it to.
        if stream_start_task and not stream_start_task.done():
            stream_start_task.cancel()
        if writer_task and not writer_task.done():
            writer_task.cancel()
        # The player still points at this stream: that reference is what tells a
        # start there is a process to displace, so it is only dropped below,
        # together with the release itself. Held so no start can land between
        # the two and read the speaker as free.
        async with self.endpoint.stream_spawn_lock:
            if stream_start_task:
                with suppress(asyncio.CancelledError, Exception):
                    await stream_start_task
            if writer_task:
                with suppress(asyncio.CancelledError, Exception):
                    await writer_task
            if stream:
                # Only unpublish what this bridge put there: a deferred teardown
                # can fire after the native path already replaced the player's
                # stream, and dropping that reference would strand a session the
                # bridge never owned.
                # Cleared ahead of the release rather than after it so stop()
                # reports through the reset below instead of its own, which the
                # clear would drop anyway. Both sit under the lock, so no start
                # can read the speaker as free in between.
                if self.endpoint.stream is stream:
                    self.endpoint.stream = None
                with suppress(Exception):
                    await stream.stop(force=True)
                # Restore the IDLE reset that stop() dropped over the clear above
                if self.endpoint.stream is None:
                    self.endpoint.set_state_from_stream(state=PlaybackState.IDLE, elapsed_time=0)

    def _absorb_playout_shift(self) -> None:
        """
        Fold the binary's own mid-stream re-anchors into the bridge's timeline mapping.

        cliairplay re-anchors its playout later when it runs out of PCM on stdin,
        which makes every byte it was handed audible that much later than the
        anchor promised. Moving the anchor by the same amount keeps the content
        the bridge feeds on the group's timeline instead of leaving the device
        permanently behind the rest of it.
        """
        stream = self._airplay_stream
        if stream is None:
            return
        shift_seconds = stream.cumulative_shift_seconds
        delta_seconds = shift_seconds - self._applied_shift_seconds
        if delta_seconds < 0:
            # The binary zeroes its running total on every START, so a total that
            # went backwards means the stream re-anchored outside _anchor_stream:
            # take the new baseline rather than walking a mapping that START has
            # already replaced, and drop a correction that mapping no longer owes.
            self._applied_shift_seconds = shift_seconds
            self._absorbing_shift = False
            return
        if not delta_seconds:
            return
        self._applied_shift_seconds = shift_seconds
        self._drop_until_us += round(delta_seconds * 1_000_000)
        self._start_unix_ms += round(delta_seconds * 1000)
        self._absorbing_shift = True
        self.logger.warning(
            "%s re-anchored its playout %.0f ms later after running out of audio; "
            "re-aligning its content with the group (%.0f ms in total)",
            self.endpoint.display_name,
            delta_seconds * 1000,
            shift_seconds * 1000,
        )

    def _transport_lost(self) -> bool:
        """
        Return whether the anchored transport died while the bridge kept feeding it.

        The CLI drops writes without raising once its process is gone, so a dead
        transport is only visible on the stream itself. Only an anchored stream
        with no start in flight can be judged: while a cold start or a warm
        handover runs it owns the transport and reports its own failures. A
        stream the bridge no longer owns is not its to judge either -- the
        native path can stop or replace the player's stream without telling the
        bridge, and recovering from that would put a second cli process on the
        receiver and clobber the native session's stream back.
        """
        start_task = self._airplay_stream_start_task
        if start_task is None or not start_task.done():
            return False
        stream = self._airplay_stream
        if stream is None or not self._started or not self.owns_stream:
            return False
        # The binary also ends its stderr loop on a clean end of stream (an eof
        # or its idle cap), which stops the stream without the transport ever
        # having been lost; restarting one of those cold spawns a process for
        # audio that is already over.
        return not stream.running and not stream.ended_cleanly

    def _recover_transport(self) -> bool:
        """
        Re-anchor the transport after it lost its stream, unless the device keeps dropping.

        :return: True when a fresh stream is armed for the current chunk,
            False when the transport gave up.
        """
        if self.silent:
            # the bridge adds the device of a set once more itself, after a short wait
            self._bridge._on_transport_failed(self)
            return False
        now = time.monotonic()
        last_recovery = self._last_transport_recovery
        if (
            last_recovery is not None
            and now - last_recovery < BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS
        ):
            self.logger.error(
                "AirPlay transport for %s died again within %.0fs of the previous recovery, "
                "giving up and taking it out of the Sendspin session",
                self.endpoint.display_name,
                BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS,
            )
            self._bridge._on_transport_failed(self)
            return False
        self._last_transport_recovery = now
        self.logger.warning(
            "AirPlay transport for %s was lost mid-stream, re-joining the Sendspin timeline",
            self.endpoint.display_name,
        )
        self.restart_mid_stream()
        # the device of the set resets its session when a speaker of it sets up again (measured)
        self._bridge._renew_silent_retry()
        return True

    def _set_off_start(self, chunk: AudioChunk) -> None:
        """
        Set off the start of the stream, provisionally anchored on the chunk it starts on.

        :param chunk: The first chunk of the stream.
        """
        # Provisionally anchor byte 0 to the instant Sendspin scheduled for the
        # first chunk it actually delivered, which keeps the bridge on the group's
        # shared timeline. That instant is at least the bridge lead ahead of now,
        # because that is what _refresh_bridge_timing reports as
        # required_lead_time_ms:
        #   * fresh track  -> the first chunk IS file position 0, so an anchor on
        #     its own scheduled instant has no audio ahead of it to discard and
        #     the intro is kept;
        #   * late join     -> the first chunk is the catch-up target, i.e. the
        #     group's current playback position, so the joiner lands in sync;
        #   * restart mid-stream -> the first chunk the bridge still holds from the
        #     cold start lead on, where a late join starts.
        # _anchor_stream re-bases this onto the instant the binary acks.
        self._drop_until_us = chunk.timestamp_us
        if self.silent:
            # The device of a set is fed silence, so it starts where its speakers play
            # now: the chunks Sendspin delivers can run seconds ahead of that.
            self._drop_until_us = self._bridge.sendspin_server.clock.now_us()
        # Started on the next loop iteration so the handle below is published
        # first: the start path compares itself against that handle to tell
        # whether it still owns the transport, and an eager start would run its
        # first checks while the handle is still unset.
        self._airplay_stream_start_task = self.mass.create_task(
            self._start_protocol_from_chunk(), eager_start=False
        )

    def _hold_chunk(self, chunk: AudioChunk) -> None:
        """
        Keep a chunk until the start anchor settles, capping the backlog.

        The backlog is bounded by both its duration and its chunk count; the
        count is what bounds a run of zero-duration chunks.

        :param chunk: The chunk to replay once the anchor is known.
        """
        self._held_chunks.append(chunk)
        self._held_us += chunk.duration_us
        while len(self._held_chunks) > 1 and (
            self._held_us > MAX_HELD_AUDIO_US or len(self._held_chunks) > MAX_HELD_CHUNKS
        ):
            self._held_us -= self._held_chunks.popleft().duration_us

    def _align_chunk(self, chunk: AudioChunk) -> None:
        """
        Queue a chunk at the byte offset its timestamp claims on the CLI stream.

        The device plays the stream at a fixed rate from the anchor, so a chunk
        only stays on the group's clock when it is written at the offset matching
        its timestamp. A hole in the Sendspin timeline is filled with silence and
        an overlapping head is trimmed; without that, the device would run
        permanently ahead of (or behind) the rest of the group by the size of the
        discontinuity.

        :param chunk: The audio chunk to queue.
        """
        pcm_format = self._bridge.pcm_format
        bytes_per_frame = cli_frame_size(pcm_format)
        target_frames = round(
            (chunk.timestamp_us - self._drop_until_us) * pcm_format.sample_rate / 1_000_000
        )
        drift_frames = target_frames - self._queued_frames
        if drift_frames >= 0:
            # The cursor caught back up, so any shift folded into the anchor has
            # been worked off and a later realignment is timeline drift again.
            self._absorbing_shift = False
        drift_us = round(drift_frames * 1_000_000 / pcm_format.sample_rate)
        # The first placement after an anchor sits at the gap between the anchor
        # and the chunk by construction, which is not drift; only a cursor that
        # already advanced can have drifted away from the timeline. Trimming off a
        # folded playout shift is a correction the bridge asked for, so it stays
        # quiet as well until the cursor is back on the timeline.
        if self._queued_frames and abs(drift_us) > 1_000 and not self._absorbing_shift:
            self.logger.debug(
                "Realigned %d µs of Sendspin timeline drift for %s",
                drift_us,
                self.endpoint.display_name,
            )

        data = chunk.data
        if drift_frames < 0:
            trim_bytes = -drift_frames * bytes_per_frame
            if trim_bytes >= len(data):
                # Fully covered by what was already written.
                return
            data = data[trim_bytes:]
        elif drift_frames > 0:
            self._queue_silence(drift_frames * bytes_per_frame)
            self._queued_frames += drift_frames

        if self.silent:
            # the device of a set only shows what plays
            data = bytes(len(data))
        self._write_queue.put_nowait(data)
        self._queued_frames += len(data) // bytes_per_frame

    def _queue_silence(self, size: int) -> None:
        """
        Hand the CLI a run of silence to fill a hole in the Sendspin timeline.

        :param size: Bytes of silence to queue, whole frames.
        """
        whole_blocks, remainder = divmod(size, len(SILENCE_BLOCK))
        for _ in range(whole_blocks):
            self._write_queue.put_nowait(SILENCE_BLOCK)
        if remainder:
            self._write_queue.put_nowait(b"\x00" * remainder)

    async def _cli_writer(self) -> None:
        """
        Write queued audio data to the CLI's persistent stdin.

        Waits for any pending cleanup and then for the new stream to be ready
        before writing. Runs as a single task so writes are serialised and
        ordered. A None sentinel signals end-of-stream: write EOF to stdin and
        exit.

        Writes are paced against the audible anchor so the device is never
        buffered more than ``MAX_DEVICE_BUFFER_SECONDS`` ahead of real time.
        Without this, a late joiner's catch-up backlog (Sendspin can deliver
        its whole producer buffer at once) would be dumped into the CLI far
        ahead of the start anchor, desynchronising playback.
        """
        pcm_format = self._bridge.pcm_format
        bytes_per_second = pcm_format.sample_rate * cli_frame_size(pcm_format)
        try:
            # Wait for any pending cleanup from a previous stream to complete
            # so we don't write to a stale/dead protocol.
            cleanup_task = self._cleanup_task
            if cleanup_task and not cleanup_task.done():
                with suppress(Exception):
                    await cleanup_task
                if self._cleanup_task is cleanup_task:
                    self._cleanup_task = None
            try:
                await asyncio.wait_for(self._airplay_stream_ready.wait(), timeout=30.0)
            except TimeoutError:
                self.logger.warning(
                    "Timed out waiting for AirPlay protocol to become ready for %s",
                    self.endpoint.display_name,
                )
                if self._writer_task is asyncio.current_task():
                    # Only the writer that still feeds the bridge may give up on
                    # it; one left behind by a slow teardown speaks for a stream
                    # that is already gone.
                    self._bridge._on_transport_failed(self)
                return
            while True:
                # Keep the device buffered at most MAX_DEVICE_BUFFER_SECONDS ahead of
                # real time so a late joiner's catch-up backlog is fed gradually rather
                # than dumped into the CLI ahead of its start anchor (which desyncs it).
                # Waited out before the next audio is taken off the queue, where a clear
                # from a time on still reaches it.
                if self._start_unix_ms and self._airplay_stream:
                    ahead = device_buffer_ahead_seconds(
                        self._start_unix_ms,
                        self._written_bytes(),
                        bytes_per_second,
                        cli_clock_time(self.mass.timeline_clock),
                    )
                    if ahead > MAX_DEVICE_BUFFER_SECONDS:
                        await asyncio.sleep(ahead - MAX_DEVICE_BUFFER_SECONDS)
                data = await self._write_queue.get()
                if not self._airplay_stream:
                    if data is None:
                        return
                    continue
                if data is None:
                    with suppress(Exception):
                        await self._airplay_stream.write_audio_eof()
                    return
                with suppress(Exception):
                    await self._airplay_stream.write_audio(data)
        finally:
            # Only clear if this writer is still the active one.
            if self._writer_task is asyncio.current_task():
                self._writer_task = None

    def _written_bytes(self) -> int:
        """Return how many bytes of audio the CLI holds from the anchor of its stream on."""
        if (stream := self._airplay_stream) is None:
            return 0
        return stream.audio_bytes_written - self._anchor_bytes_written

    async def _take_back_written_audio(
        self,
        stream: AirPlayStream,
        start_task: asyncio.Task[None] | None,
        tail_bytes: int,
        take_back: Coroutine[Any, Any, int | None],
    ) -> None:
        """
        Have the CLI give back the audio it was written last, and start over when it does not.

        :param stream: The stream the audio was written to.
        :param start_task: The start that anchored the stream the audio was written for.
        :param tail_bytes: How much audio is taken back, counted back from its end.
        :param take_back: Has the stream take that audio back (see replace_written_audio).
        """
        late_bytes = await take_back
        if (
            self._airplay_stream is not stream
            or self._airplay_stream_start_task is not start_task
            or self._bridge._parked
        ):
            # a newer start anchors the stream on the audio as it is now, and the resume
            # flushes a parked stream before it plays again
            return
        pcm_format = self._bridge.pcm_format
        bytes_per_second = pcm_format.sample_rate * cli_frame_size(pcm_format)
        if late_bytes is None:
            if not stream.running:
                # a CLI that is gone is recovered from with the next chunk
                return
            # the audio written since plays late by what was not taken back
            self.logger.warning(
                "%s did not give back %.0f ms of audio that was replaced, "
                "re-joining the Sendspin timeline",
                self.endpoint.display_name,
                tail_bytes * 1000 / bytes_per_second,
            )
            self.restart_mid_stream()
            return
        self.logger.debug(
            "%s gave back %.0f ms of audio that was replaced",
            self.endpoint.display_name,
            (tail_bytes - late_bytes) * 1000 / bytes_per_second,
        )
        if late_bytes:
            self.logger.warning(
                "%s had sent %.0f ms of the audio that was replaced already, "
                "and plays that as it was",
                self.endpoint.display_name,
                late_bytes * 1000 / bytes_per_second,
            )

    def _detach_stream_state(
        self,
    ) -> tuple[AirPlayStream | None, asyncio.Task[None] | None, asyncio.Task[None] | None]:
        """
        Take the live transport off the bridge and reset the stream state around it.

        Runs to completion without awaiting, so what it hands back is no longer
        reachable through the bridge: a teardown spanning several awaits cannot
        reach into a stream that started meanwhile, and a task awaiting that
        teardown is no longer among the handles it cancels.

        :return: The detached stream, writer task and stream start task.
        """
        stream = self._airplay_stream
        writer_task = self._writer_task
        start_task = self._airplay_stream_start_task
        if stream is not None:
            stream.superseded = True
        self._airplay_stream = None
        self._writer_task = None
        self._airplay_stream_start_task = None
        # The player's reference stays until the teardown has the process off the
        # receiver (see _cleanup_old_stream): it is what a start reads to decide
        # there is something to displace, and clearing it here would tell one
        # that the speaker is free while the old process still holds it.
        self._use_shared_ptp = None
        self._queued_frames = 0
        self._applied_shift_seconds = 0.0
        self._absorbing_shift = False
        self._airplay_stream_ready.clear()
        self._started = False
        self._anchor_settled = False
        self._held_chunks.clear()
        self._held_us = 0
        while not self._write_queue.empty():
            self._write_queue.get_nowait()
        self._bridge._refresh_bridge_timing()
        return stream, writer_task, start_task

    def _warm_anchor_lead_ms(self, stream: AirPlayStream | None) -> int:
        """
        Return how far ahead of now (ms) a restart on the kept CLI can anchor.

        :param stream: The kept stream, None when there is none.
        """
        # A kept CLI re-anchors on a locked clock, like a warm native group start.
        lead_ms = AIRPLAY_GROUP_START_LEAD_MS
        if stream is not None and stream.warm_lead_ms > 0:
            # A splice-timeline receiver honours the commanded instant only when
            # it lands beyond the audio still queued behind the flushed head.
            lead_ms = max(lead_ms, stream.warm_lead_ms + AIRPLAY_SPLICE_LEAD_MARGIN_MS)
        # A NEGATIVE sync offset moves the commanded instant earlier, eating
        # into the lead, so it has to be added back to the requirement.
        return lead_ms - min(0, self.endpoint.sync_offset_ms)
