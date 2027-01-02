"""
AirPlay audio streaming using the cliairplay binary.

Handles both RAOP (AirPlay 1) and AirPlay 2 protocols through a single
unified binary. Audio is fed via stdin, commands via a named pipe,
status is reported on stderr in normalized [STATUS] format.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import uuid4

from music_assistant_models.enums import ContentType, MediaType, PlaybackState, RepeatMode
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.constants import APPLICATION_NAME, VERBOSE_LOG_LEVEL
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.images import _extract_imageproxy_id, get_image_thumb_path
from music_assistant.helpers.named_pipe import AsyncNamedPipeWriter
from music_assistant.helpers.process import AsyncProcess
from music_assistant.helpers.util import strip_control_characters
from music_assistant.providers.airplay.constants import (
    AIRPLAY_AAC_FORMAT,
    AIRPLAY_ARTWORK_RENDER_TIMEOUT,
    AIRPLAY_ARTWORK_SIZE,
    AIRPLAY_BUFFERED_PACING_MARGIN_MS,
    AIRPLAY_CONTENT_CUT_TOLERANCE_MS,
    AIRPLAY_DEFAULT_PORT,
    AIRPLAY_JOIN_START_ACK_TIMEOUT_MS,
    AIRPLAY_PCM_FORMAT,
    AIRPLAY_QUEUED_VOLUME_COMMAND_S,
    AIRPLAY_RAOP_SEND_AHEAD_MS,
    AIRPLAY_REPLACE_ANSWER_TIMEOUT,
    AIRPLAY_STANDARD_BUFFER_MS,
    AIRPLAY_START_ACK_TIMEOUT_MS,
    AIRPLAY_STOP_ACK_TIMEOUT,
    CLI_PROBLEM_MARKERS,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_ENCRYPTION,
    CONF_RAOP_CREDENTIALS,
    IOS_APP_BUNDLE_ID,
    RAOP_DEFAULT_PORT,
    STREAMING_MODE_AP2_COMPAT,
    STREAMING_MODE_AP2_NTP,
    STREAMING_MODE_AP2_PTP,
    AirPlayRemoteCommand,
    ClockReadiness,
    StreamingProtocol,
)
from music_assistant.providers.airplay.helpers import (
    cli_clock_args,
    cli_clock_time,
    generate_active_remote_id,
    get_cli_binary,
    serialize_txt_records,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine, Mapping

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.player import PlayerMedia

    from music_assistant.models.player import Player
    from music_assistant.providers.airplay.player import AirPlayPlayer
    from music_assistant.providers.airplay.provider import AirPlayProvider
    from music_assistant.providers.airplay.stream_session import AirPlayStreamSession

# Slugs of the machine-readable failure line the binary emits:
#   [STATUS] error code=<slug> http=<int> detail="<short text>"
# The auth/connect slugs are terminal - the binary gives up and exits. The
# command slugs are not: the connection survives a rejected transport command
# and only the pending ack is answered with a failure.
CLI_ERROR_AUTH_REQUIRED: Final[str] = "auth_required"
CLI_ERROR_AUTH_FAILED: Final[str] = "auth_failed"
# The receiver turned the pairing attempt away for now (backoff, busy) without
# judging a secret.
CLI_ERROR_PAIRING_REFUSED: Final[str] = "pairing_refused"
# A receiver that wants a password challenges with 401. A 403 is a flat refusal
# of the pairing handshake itself, which no password can satisfy, so it must not
# be read as a verdict on one.
CLI_STATUS_REFUSED: Final[int] = 403
CLI_ERROR_CONNECT_FAILED: Final[str] = "connect_failed"
CLI_ERROR_START_FAILED: Final[str] = "start_failed"
CLI_ERROR_FLUSH_FAILED: Final[str] = "flush_failed"
CLI_ERROR_ANNOUNCE_FAILED: Final[str] = "announce_failed"
CLI_ERROR_REPLACE_FAILED: Final[str] = "replace_failed"
CLI_NATIVE_CONTROL_FAILURE: Final[str] = "[ERROR] AirPlay 2 control channel failed"

# The binary reports the same connect_failed for a receiver that resets the connection as
# for one that is off; only its log line with the socket error tells them apart.
_CLI_CONNECTION_RESET_MARKERS: Final[tuple[str, ...]] = (
    "Connection reset by peer",
    "Connection refused",
    "Broken pipe",
)

_CLI_ERROR_CODE_RE = re.compile(r"\bcode=(\S+)")
_CLI_ERROR_HTTP_RE = re.compile(r"\bhttp=(\d+)")
_CLI_ERROR_DETAIL_RE = re.compile(r'\bdetail="([^"]*)"')

# Seconds to wait for the binary's command pipe reader. It attaches right after
# the connection is reported, so this only bridges the reader thread starting up.
_COMMAND_PIPE_READER_TIMEOUT: Final[float] = 2.0

# Seconds to wait for our own queued stdin audio to reach the binary before a
# flush. At most the write buffer's high-water mark is left to move (64 KiB, a
# third of a second of PCM) and the binary reads continuously, so reaching this
# means its reader has stalled -- for which the cold restart it falls back to is
# the right answer anyway.
_STDIN_DRAIN_TIMEOUT: Final[float] = 2.0


@dataclass
class CliError:
    """Structured failure as reported by the cliairplay binary."""

    code: str
    http_status: int = 0
    detail: str = ""


class AirPlayStream:
    """AirPlay audio streamer using the unified cliairplay binary."""

    _cli_proc: AsyncProcess | None
    session: AirPlayStreamSession | None = None
    # Audio (ms) the binary last reported pending on its stdin for the current
    # start cycle, 0 until it reports any. A caller that has written nothing since
    # the last flush can read this as audio left over from the previous stream,
    # which a START would anchor as if it were the new first sample.
    audio_pending_ms: int = 0

    def __init__(  # noqa: PLR0915
        self, player: AirPlayPlayer, pcm_format: AudioFormat | None = None
    ) -> None:
        """
        Initialize AirPlay stream.

        :param player: The player to stream to.
        :param pcm_format: The PCM format fed to the binary's stdin
            (defaults to 44.1kHz/16-bit).
        """
        self.prov = player.provider
        self.mass = player.provider.mass
        self.player = player
        self.pcm_format = pcm_format or AIRPLAY_PCM_FORMAT
        # Codec the binary is asked for, and the one it sends: a receiver that can not be
        # sent AAC gets ALAC instead, which the binary reports once connected.
        self.requested_codec: ContentType = player.stream_codec
        self.output_codec: ContentType = self.requested_codec
        mac_address = self.player.device_info.mac_address or self.player.protocol_id
        self.active_remote_id: str = generate_active_remote_id(mac_address)
        self._stream_id = uuid4().hex
        self.prevent_playback: bool = False
        self._cli_proc: AsyncProcess | None = None
        self.commands_pipe = AsyncNamedPipeWriter(
            f"{self.mass.runtime_path}/{self.player.protocol.value}-{self.player.protocol_id}-"
            f"{self.active_remote_id}-{self._stream_id}-cmd",
        )
        self._stopped = False
        self._stopping = False
        self._cleanup_complete = False
        self._stop_lock = asyncio.Lock()
        # Both wake a track-change metadata push waiting out its artwork render
        # budget inside the metadata lock: the first is set permanently the
        # moment stop() begins, the second while start() is waiting on the lock
        # (a pending START is time-critical — the anchor lead is a few hundred
        # ms). Either makes the bounded wait yield so the teardown or START
        # proceeds and the artwork follows asynchronously.
        self._teardown_started, self._start_waiting = asyncio.Event(), asyncio.Event()
        self._connected = asyncio.Event()
        # Set when the stderr reader ends, i.e. the binary is gone. A connect
        # wait watches it so a process that died (for example on a rejected
        # password) fails right away instead of running out its timeout.
        self._process_ended = asyncio.Event()
        # Whether the binary reported the end of the stream itself ([STATUS] eof
        # or its idle timeout) instead of dying. Both leave `running` reading
        # False, so this is what tells the two apart.
        self.ended_cleanly: bool = False
        # Whether that end was [STATUS] eof: unlike its idle timeout, the binary
        # stays alive after it, holding the receiver session until it is stopped.
        self._input_ended: bool = False
        # Set when the binary confirms a STOP ([STATUS] stopped), which it does
        # once it has released the receiver.
        self._stop_acked = asyncio.Event()
        # Whether the receiver ended the session itself ([STATUS]
        # receiver_closed), for example because another sender took it over.
        self._receiver_closed: bool = False
        # Whether the stream runs on the AirPlay 2 compatibility flow ([STATUS] route).
        self._compat_route: bool = False
        # Structured fatal failure the binary reported before exiting; stays
        # None when it exited without reporting one.
        self._connect_error: CliError | None = None
        # Whether the binary logged a reset or refused connection while connecting.
        self._connection_reset_logged: bool = False
        # Set when the binary answers an in-place FLUSH, either acknowledging it
        # ([STATUS] flushed) or reporting that it rejected the command, which
        # fills _flush_error. Each answer clears the other.
        self._flushed = asyncio.Event()
        self._flush_error: CliError | None = None
        # Set when the binary acks a START ([STATUS] started); carries the
        # (requested, actual) unix-ms pair. The binary corrects an infeasible
        # instant FORWARD and always reports the truth, so a mismatch here is
        # the self-verification signal for the start contract. A reported start
        # failure also sets it, filling _start_error instead of the ack; each
        # answer clears the other.
        self._started = asyncio.Event()
        self._start_ack: tuple[int, int] | None = None
        # Moves on with every stop, FLUSH and START: what was timed on the anchor before
        # one, or counted of the audio written for it, no longer holds after it.
        self._anchor_generation = 0
        self._start_error: CliError | None = None
        # The binary's answers to an ANNOUNCE arm: announce_started carries the
        # actual audible instant plus clip duration, a reported announce failure
        # fills the error slot instead (each answer clears the other), and
        # announce_done is set once the clip is fully mixed - with the cancelled
        # flag when it was cut short (or never played at all).
        self._announce_started = asyncio.Event()
        self._announce_done = asyncio.Event()
        self._announce_ack: tuple[int, int] | None = None
        self._announce_error: CliError | None = None
        self._announce_done_cancelled = False
        # The binary's answer to a REPLACE: how much of the tail it had sent already,
        # or the failure it reported instead (each answer clears the other). The
        # answer names no command, so the lock keeps one command waiting for it.
        self._replaced = asyncio.Event()
        self._replace_late_bytes: int = 0
        self._replace_error: CliError | None = None
        self._replace_lock = asyncio.Lock()
        # Whether the last commanded START was a late-join start: routes the
        # post-commit correction log level (a corrected join is the routine
        # landing path, a corrected origin start is a loud signal).
        self._start_was_join = False
        # Whether the stream awaits its first state report since connecting or the last
        # START. A receiver can echo a play command for that start before it arrives.
        self.start_pending: bool = False
        # The native level the session starts at as an AirPlay volume (dB), read when
        # connecting (None when the device keeps its own level, see
        # AirPlayPlayer.native_start_volume).
        self._native_start_volume: float | None = None
        # When that level was read (time.monotonic()), taken before its protocol read the
        # device afresh: a volume command given since then, or shortly before and still
        # queued (AIRPLAY_QUEUED_VOLUME_COMMAND_S), wins over it.
        self._native_start_volume_read_at: float = 0.0
        # Receiver storm guard state: last-honored monotonic time per remote
        # command, with its arguments (the position of a seek, the state a
        # shuffle or repeat asks for), plus a counter of suppressed repeats.
        self._remote_command_last: dict[str, tuple[float, str]] = {}
        self._remote_commands_suppressed: int = 0
        # What the binary was last told of the controls to offer and the state
        # of shuffle and repeat, by command key (CONTROLS, SHUFFLE, REPEAT).
        self._remote_controls: dict[str, str] = {}
        # Set when the binary reports the first audio bytes of the current
        # start cycle arriving on its stdin ([STATUS] audio). Together with
        # `connected` this makes readiness fully event-driven, so START can
        # use a short re-anchor lead instead of a guessed setup time.
        self._audio_present = asyncio.Event()
        # Set once the binary settled the receiver's clock readiness ([STATUS]
        # clock_ready): either it projected when the clock becomes usable, or it
        # reported that there is nothing to wait for. The projected instant
        # (unix ms) stays 0 in the latter case, and the readiness below says
        # which of the reasons it was. Never re-armed: the binary restarts this
        # reporting on every FLUSH and START, but the re-armed report waits on
        # its audio loop, which the flush ack ordinarily beats, so a warm
        # re-anchor plans against what the previous cycle latched here - which
        # still holds, a flush leaving the receiver's own clock undisturbed.
        # Clearing it per cycle would cost a silent receiver its stall verdict:
        # the binary restarts a five-second stall window at each re-arm, so the
        # wait below could only ever time out to UNREPORTED.
        self._clock_ready = asyncio.Event()
        self._clock_ready_at_unix_ms: int = 0
        self._clock_readiness: ClockReadiness = ClockReadiness.UNREPORTED
        self._metadata_text_checksum = ""
        # Artwork identity (the source image url) whose rendered bytes were
        # last delivered to the binary. Settles on the first successful
        # delivery, independent of the metadata generation: media updates
        # around a track transition keep bumping the generation, and a settle
        # tied to it would re-render and re-send the same art on every update
        # until the churn stops.
        self._metadata_artwork_checksum = ""
        # The binary's now-playing item for the last delivered metadata.
        self._metadata_item_identity = ""
        self._pending_metadata_checksum = ""
        self._metadata_generation = 0
        self._metadata_lock = asyncio.Lock()
        self._artwork_render_generations: set[int] = set()
        self._last_progress_sent: int | None = None
        # Media position (seconds) mapped to the first sample of the current
        # START anchor. The binary reports "playing elapsed_ms" relative to that
        # anchor (resetting to ~0 at each START), so elapsed is this base plus
        # the reported delta.
        self._start_position: float = 0.0
        # Content cut (ms) a post-commit anchor correction asked for and that is
        # already folded into the base above, until the binary reports what it
        # actually managed to take. 0 when no cut is outstanding.
        self._pending_content_cut_ms: int = 0
        self._stdout_reader_task: asyncio.Task[None] | None = None
        # Device latency info reported by the binary after connect (0 = unreported)
        self.latency_lead_ms: int = 0
        self.device_min_frames: int = 0
        self.device_max_frames: int = 0
        # The receiver queue depth (ms) the binary was started with, 0 when it was left
        # to the binary's own default.
        self._queue_depth_ms: int = 0
        # Minimum lead (ms) a warm commanded START needs for exact placement.
        # Nonzero on the splice timeline, the default for every native AirPlay 2
        # session, where the receiver's queued audio plays out before the new
        # content can begin; a warm group anchor must sit beyond the largest
        # member value. 0 = no constraint.
        self.warm_lead_ms: int = 0
        # Audible instant (unix ms) of the delivery head frozen by the latest
        # warm flush, from the flushed ack (0 = none/no constraint). The warm
        # START anchor must land beyond it for the splice skip to engage.
        self.flushed_head_unix_ms: int = 0
        # Route the binary resolved for this stream (empty until reported),
        # e.g. "AirPlay 2 (native, PTP)", "AirPlay 2 (buffered, PTP, AAC)" or "RAOP"
        self.active_route: str = ""
        # Cumulative playout shift (seconds) this process reported after PCM
        # starvation re-anchors (AP2 only). The stream session adds the
        # reference member's shift so a late joiner anchors to the group's real
        # timeline. Reset per process (and on every re-anchoring START/resume);
        # a new cliairplay re-anchors from scratch.
        self.cumulative_shift_seconds: float = 0.0
        # True on the buffered (type 103) route: requested on the [STATUS] route
        # line or taken by AAC, cleared when the session falls back to NTP timing.
        self.buffered_route: bool = False
        # Set once a stalled receiver clock has been reported, so the warning
        # stays a single support signal instead of repeating with every
        # clock_ready update of this stream session.
        self._clock_stall_warned: bool = False
        self._native_control_failure_warned: bool = False
        # Set when the Sendspin bridge hands this stream to a teardown, which
        # leaves it published until that teardown has the process off the
        # receiver. Native teardowns need no flag: they stop the stream first,
        # and stop() marks it before it touches the receiver.
        self.superseded: bool = False

    @property
    def running(self) -> bool:
        """Return boolean if this stream is running."""
        return (
            not self._stopped
            and not self._stopping
            and self._cli_proc is not None
            and not self._cli_proc.closed
        )

    @property
    def accepts_audio(self) -> bool:
        """
        Return boolean if this stream can still be fed audio.

        The binary treats a closed stdin as the end of the stream and there is no
        reopening it, so a stream that has been sent its audio EOF stays running
        (playing out what it holds) while no longer taking anything new.
        """
        return self.running and self._cli_proc is not None and not self._cli_proc.stdin_closed

    @property
    def plays_chosen_codec(self) -> bool:
        """Return whether the binary was started for the codec the player is set to now."""
        return self.requested_codec == self.player.stream_codec

    @property
    def connected(self) -> bool:
        """Return boolean if the device connection has been established."""
        return self._connected.is_set()

    @property
    def started(self) -> bool:
        """Return whether the last start of playback on this stream was answered."""
        return self._started.is_set()

    @property
    def receiver_closed(self) -> bool:
        """Whether the receiver ended the session itself, e.g. when another sender took over."""
        return self._receiver_closed

    @property
    def connection_reset(self) -> bool:
        """
        Whether the connection failed because the receiver reset or refused it.

        False for a receiver that did not answer, and for one that answered with a refusal
        (a password, a pairing).
        """
        error = self._connect_error
        return (
            self._connection_reset_logged
            and error is not None
            and error.code == CLI_ERROR_CONNECT_FAILED
            and error.http_status == 0
        )

    @property
    def audio_bytes_written(self) -> int:
        """Return how many bytes of audio were written to the binary since it started."""
        return self._cli_proc.stdin_bytes_written if self._cli_proc else 0

    @property
    def queue_depth_ms(self) -> int:
        """Return the receiver queue depth this stream was started with, 0 for the default (ms)."""
        return self._queue_depth_ms

    @property
    def delivery_lead_ms(self) -> int:
        """
        Return how far ahead of the audible position audio is sent to the receiver (ms).

        Audio closer to the audible position than this left the binary already and
        can no longer be changed: an announcement is mixed into, and written audio
        is replaced in, what lies beyond it.
        """
        if self.buffered_route:
            # a buffered stream reports no warm lead, so this follows how the binary paces it
            sample_rate = self.pcm_format.sample_rate
            margin_frames = AIRPLAY_BUFFERED_PACING_MARGIN_MS * sample_rate // 1000
            if self.device_max_frames > margin_frames:
                # the buffer the receiver reported also bounds a deeper queue that was asked for
                return (self.device_max_frames - margin_frames) * 1000 // sample_rate
            return max(
                self._queue_depth_ms,
                AIRPLAY_STANDARD_BUFFER_MS - AIRPLAY_BUFFERED_PACING_MARGIN_MS,
            )
        if self.warm_lead_ms > 0:
            return self.warm_lead_ms
        return (self.latency_lead_ms or AIRPLAY_STANDARD_BUFFER_MS) + AIRPLAY_RAOP_SEND_AHEAD_MS

    async def connect(
        self,
        use_shared_ptp: bool | None = None,
    ) -> None:
        """
        Spawn cliairplay and connect to the receiver.

        Establishes the process, command pipe and device connection that persist
        for the whole stream lifetime. Playback itself is anchored separately with
        :meth:`start` once audio is being fed on the persistent stdin.

        :param use_shared_ptp: Session-wide decision on whether native AirPlay 2
            members attach to the shared PTP clock daemon. The stream session
            passes the same value to every member so a group never mixes PTP and
            NTP timing. None lets the stream decide from the daemon's readiness.
        """
        self._check_password_preflight()
        # A fresh cliairplay process re-anchors from scratch, so drop any shift
        # carried on this stream object.
        self.reset_reanchor_shift()
        # Covers the echo a receiver sends before START, e.g. while the group awaits
        # its members' clock readiness.
        self.start_pending = True
        # Read before the receiver is reached: a device that sets a level of its own when
        # a session starts may have reported it by the time the session is connected. A
        # protocol that only polls the device reads its level afresh first.
        self._native_start_volume_read_at = time.monotonic()
        await self.player.refresh_native_start_volume()
        self._native_start_volume = self.player.native_start_volume
        args = await self._build_cli_args(use_shared_ptp)
        self.player.logger.debug("Starting cliairplay for player %s", self.player.protocol_id)
        # Without a write buffer of ours a write returns once its audio is in the pipe.
        # A parked binary reads no stdin, so a standby or flush first sees all written
        # audio through, and a stopped feed then holds that up by one write at most.
        self._cli_proc = AsyncProcess(
            args, stdin=True, stdout=True, stderr=True, name="cliairplay", buffer_stdin=False
        )
        try:
            await self.commands_pipe.create()
            await self._cli_proc.start()
            # a task keeps the context it is created in: what the binary reports is handled
            # as the server, not as the user whose command started the stream
            with system_auth_context():
                self._cli_proc.attach_stderr_reader(self.mass.create_task(self._stderr_reader()))
                self._stdout_reader_task = self.mass.create_task(self._stdout_reader())
        except BaseException:
            try:
                await self._cleanup_failed_start()
            except Exception as err:  # noqa: BLE001 - cleanup must not hide the start error
                self.player.logger.warning("Failed to clean up cliairplay startup: %s", err)
            raise

    async def wait_for_connection(self) -> None:
        """
        Wait for device connection to be established.

        Also waits for the binary's command pipe to open, so the first commands
        are not dropped.

        :raises PlayerCommandFailed: If the binary reported that the device needs
            a password, rejected the configured one, turned the pairing attempt
            away for now, or never opened the command pipe that carries playback
            commands.
        :raises TimeoutError: If the connection was not established for any other
            reason (including an unreported one).
        """
        if not self._cli_proc:
            raise RuntimeError("cliairplay process is not running")
        await self._await_connected()
        # The binary attaches to its command pipe only once it is connected, so
        # the first command waits for that reader instead of being dropped. A
        # pipe that never opens leaves the stream unable to be anchored at all,
        # so it fails the connection rather than letting the caller command a
        # START nothing can receive. A stream torn down while connecting takes
        # its pipe along, which is not a fault worth reporting.
        if not await self.commands_pipe.wait_for_reader(_COMMAND_PIPE_READER_TIMEOUT):
            if self.running:
                raise PlayerCommandFailed(
                    f"cliairplay did not open its command pipe for "
                    f"{self.player.display_name}; playback commands cannot be delivered"
                )
        # Nothing has reached this binary yet, so clear the delivery state to
        # make sure the pushes below are really sent.
        async with self._metadata_lock:
            self._metadata_text_checksum = ""
            self._metadata_artwork_checksum = ""
            self._metadata_item_identity = ""
            self._pending_metadata_checksum = ""
            self._metadata_generation += 1
            self._remote_controls.clear()
        # ahead of the metadata, so the receiver offers the right commands from the start
        await self.send_remote_controls()
        # Push track metadata before START. Some receivers (notably Sonos) hold
        # back audio rendering until they receive track metadata; deferring it
        # can keep them silent past the commanded start. Artwork rides the
        # budgeted bundle so the device rewrites its now-playing once, instead
        # of a bare replace followed by an artwork replace moments later —
        # that back-to-back pair intermittently wedges the Apple TV screen. A
        # render that misses the budget must not hold up the START behind this
        # connect, so its delivery continues on a background task.
        await self._send_current_metadata(defer_artwork_followup=True)
        # An AirPlay volume command writes the receiver's own volume and persists there
        # after the session ends, so the level of this output is only sent when nothing
        # else owns its volume: otherwise the device keeps playing at the level its own app
        # or remote is set to. A latched mute would start the stream silent, so it does
        # travel along. A device whose audio is not heard (the Apple TV of a set) gets
        # neither.
        if self.player.renders_audio and (self.player.owns_volume or self.player.volume_muted):
            # Repeat after 2 seconds because some players ignore the first volume command
            # (https://github.com/music-assistant/support/issues/3330). The repeat reads
            # the level when it fires, so it never replays a value that changed since.
            await self._send_current_volume()
            self.mass.call_later(2, self._send_current_volume)
        elif (
            self.player.renders_audio
            and (volume := self._native_start_volume) is not None
            # still applies: a mute given through the native control meanwhile holds it back,
            # as the native control holds back a level set while muted
            and self.player.native_start_volume is not None
        ):
            # A device that sets a level of its own when a session starts without one is
            # handed the native level it had before connecting, or the level of a volume
            # command given through Music Assistant since that was read. The repeat also
            # corrects a level the device only sets after this first command, but never
            # undoes a volume command given after the level it repeats.
            level_at = self._native_start_volume_read_at
            if commanded := self.player.commanded_start_volume(
                level_at - AIRPLAY_QUEUED_VOLUME_COMMAND_S
            ):
                volume, level_at = commanded
            await self.send_cli_command(f"VOLUME_DB={volume:.6f}")
            self.mass.call_later(2, self._resend_native_start_volume, volume, level_at)
        # settle the position and any artwork that missed the bundle budget
        # on top of the identity push above
        self.player.on_player_media_updated()

    async def stop(self, force: bool = False) -> None:
        """
        Stop playback and cleanup.

        :param force: If True, kill the process once it confirmed the STOP (bounded)
            instead of waiting for it to exit.
        """
        self._anchor_generation += 1
        async with self._stop_lock:
            if self._cleanup_complete:
                return
            self._stopping = True
            self._teardown_started.set()
            async with self._metadata_lock:
                self._metadata_generation += 1
                try:
                    if await self._write_cli_command("ACTION=STOP") and force:
                        await self._await_stop_ack()
                finally:
                    self._stopped = True
                    try:
                        await self.commands_pipe.remove()
                    finally:
                        # stop the stdout reader first so process close can drain the pipe
                        stdout_reader_task = self._stdout_reader_task
                        if stdout_reader_task and not stdout_reader_task.done():
                            stdout_reader_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await stdout_reader_task
                        try:
                            if force:
                                if self._cli_proc and not self._cli_proc.closed:
                                    await self._cli_proc.kill()
                            else:
                                if self._cli_proc:
                                    await self._cli_proc.write_eof()
                                if self._cli_proc and not self._cli_proc.closed:
                                    await self._cli_proc.close()
                        finally:
                            self.player.set_state_from_stream(
                                state=PlaybackState.IDLE,
                                elapsed_time=0,
                                stream=self,
                            )
                            self._cleanup_complete = True

    async def write_audio(self, data: bytes) -> None:
        """
        Write raw audio data to the CLI process stdin.

        :param data: Raw audio bytes to send to the streaming process.
        """
        if self._stopped or self._stopping or not self._cli_proc or self._cli_proc.closed:
            return
        await self._cli_proc.write(data)

    async def write_audio_eof(self) -> None:
        """Signal end-of-stream to the CLI process stdin."""
        if self._stopped or self._stopping or not self._cli_proc or self._cli_proc.closed:
            return
        await self._cli_proc.write_eof()

    async def send_cli_command(self, command: str) -> bool:
        """
        Send an interactive command to the running CLI binary.

        :param command: Command to send.
        :return: True when the complete command is delivered, False when the
            command is ignored, the CLI is unavailable, or the write is dropped.
        """
        if self._stopped or self._stopping:
            return False
        return await self._write_cli_command(command)

    async def flush(self, timeout: float = 2.0) -> bool:
        """
        Flush the live stream in place and wait for the binary's acknowledgement.

        Sends ``ACTION=FLUSH`` — the binary stops sending content, discards its
        input ring and drains stdin, then reports ``[STATUS] flushed`` while
        keeping the connection and stdin reader alive. The receiver is not asked
        to discard on the splice timeline: its queued audio plays out and the
        next START splices onto the same line, so a warm anchor has to clear
        :attr:`warm_lead_ms` and :attr:`flushed_head_unix_ms`.
        The caller must have stopped feeding old audio before calling this; what
        it already wrote is seen through to the binary here, and stdin is held
        quiet until the flush is acknowledged, so the drain removes exactly the
        pre-flush bytes and nothing lands behind it.

        :param timeout: Seconds to wait for the flushed acknowledgement.
        :return: True once the flush is acknowledged; False when audio we already
            wrote cannot be cleared, on a delivery failure, on a flush the binary
            reports it rejected, or on a timeout, so the caller can fall back to a
            cold restart.
        """
        if not self.running or not self.connected:
            return False
        if (cli_proc := self._cli_proc) is None:
            return False
        self._anchor_generation += 1
        # The FLUSH travels on the command pipe while audio travels on stdin, so
        # the binary can run its drain while bytes we already handed to stdin are
        # still in flight, and can read a write issued after it. Either would land
        # behind the drain and become the first pending sample the next START
        # anchors, putting the new content late by its duration for the rest of the
        # stream. Emptying our buffer and then holding stdin shut for the whole
        # exchange is what makes the drain remove every pre-flush byte and keeps
        # the binary's idea of "pending" empty until it answers.
        async with cli_proc.stdin_quiesced(_STDIN_DRAIN_TIMEOUT) as quiesced:
            if not quiesced:
                self.player.logger.warning(
                    "Queued audio for %s did not clear within %.1fs, so a flush could not "
                    "remove all of it; falling back to a cold restart",
                    self.player.display_name,
                    _STDIN_DRAIN_TIMEOUT,
                )
                return False
            self._arm_flush_answer()
            # The flush drain re-arms the binary's one-shot audio signal; the next
            # [STATUS] audio belongs to the new track.
            self._audio_present.clear()
            self.audio_pending_ms = 0
            if not await self._write_cli_command("ACTION=FLUSH"):
                return False
            try:
                await asyncio.wait_for(self._flushed.wait(), timeout)
            except TimeoutError:
                return False
        if (error := self._flush_error) is not None:
            self.player.logger.warning(
                "cliairplay rejected the flush for %s (%s); falling back to a cold restart",
                self.player.display_name,
                error.detail or error.code,
            )
            return False
        return True

    async def standby(self, timeout_ms: int) -> bool:
        """
        Park the stream: its content stops, its connection stays for a resume.

        A :meth:`flush` and a :meth:`start` resume it. The caller must have stopped
        feeding audio; what it already wrote is seen through to the binary first: a
        parked binary reads no stdin, and the flush of the resume can only clear what
        reached it.

        :param timeout_ms: How long the binary keeps the parked connection before it
            ends the session by itself.
        :return: True once the standby is delivered; False when audio we already wrote
            cannot be seen through or the command is not delivered, so the caller can
            stop the stream instead.
        """
        if (cli_proc := self._cli_proc) is None:
            return False
        async with cli_proc.stdin_quiesced(_STDIN_DRAIN_TIMEOUT) as quiesced:
            if not quiesced:
                self.player.logger.warning(
                    "Queued audio for %s did not clear within %.1fs, so it cannot be parked",
                    self.player.display_name,
                    _STDIN_DRAIN_TIMEOUT,
                )
                return False
            return await self.send_cli_command(f"STANDBY_TIMEOUT_MS={timeout_ms}\nACTION=STANDBY")

    async def announce(self, file_path: str, at_unix_ms: int, duck_db: float) -> bool:
        """
        Arm the binary's native announcement mixer with a clip file.

        The clip is mixed over the outgoing music with the music ducked
        underneath - no flush, no re-anchor, the group timeline is untouched.
        The binary requires an anchored, playing stream to accept the arm.

        :param file_path: Raw headerless PCM clip in exactly this stream's
            stdin format.
        :param at_unix_ms: Unix epoch ms at which the clip must be audible
            (0 = earliest feasible).
        :param duck_db: Music gain in dB while the clip plays (<= -60 mutes).
        :return: True when the command was delivered; the binary then answers
            with announce_started/announce_done (or a reported announce
            failure), awaited via :meth:`wait_announce_started` and
            :meth:`wait_announce_done`.
        """
        if not self.running or not self.connected:
            return False
        self._arm_announce_answer()
        return await self._write_cli_command(
            f"ANNOUNCE_FILE={file_path}\n"
            f"ANNOUNCE_AT_UNIX_MS={at_unix_ms}\n"
            f"ANNOUNCE_DUCK_DB={duck_db}\n"
            "ACTION=ANNOUNCE"
        )

    async def wait_announce_started(self, timeout: float) -> tuple[int, int] | None:
        """
        Wait for the binary to commit the armed clip's first sample.

        :param timeout: Seconds to wait for the report.
        :return: The ACTUAL audible instant (unix ms, possibly corrected later
            than requested) and the clip duration (ms), either 0 when
            unreported. None when the arm failed, the clip was cancelled before
            it played, or nothing arrived in time (an outdated binary ignores
            the command entirely).
        """
        # announce_done can be the only answer (cancelled before the clip ever
        # played), so the wait watches both events instead of running out its
        # timeout on a clip that is already settled.
        waiters = [
            asyncio.ensure_future(self._announce_started.wait()),
            asyncio.ensure_future(self._announce_done.wait()),
        ]
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        if self._announce_error is not None or not self._announce_started.is_set():
            return None
        return self._announce_ack or (0, 0)

    async def wait_announce_done(self, timeout: float) -> bool:
        """
        Wait for the armed clip (and its tail ramp) to be fully mixed.

        :param timeout: Seconds to wait for the report.
        :return: True for a completed clip; False when it was cancelled, the arm
            failed, or nothing arrived in time (e.g. the status stream ended on
            the eof of a queue that ran out mid-clip).
        """
        try:
            await asyncio.wait_for(self._announce_done.wait(), timeout)
        except TimeoutError:
            return False
        return self._announce_error is None and not self._announce_done_cancelled

    def replace_written_audio(
        self, tail_bytes: int, timeout: float = AIRPLAY_REPLACE_ANSWER_TIMEOUT
    ) -> Coroutine[Any, Any, int | None]:
        """
        Take back the audio written last, so that the audio written next plays in its place.

        The tail is the audio written last as of this call, so the audio that replaces
        it can be written right away: the coroutine this returns has the binary take
        the tail back. Only audio the binary has not sent to the receiver yet is taken
        back (see :attr:`delivery_lead_ms`). What it sent of the tail plays as it was
        written, and the binary drops as much from the start of the audio written next,
        which keeps that audio at its place on the timeline.

        :param tail_bytes: How much audio to take back, counted back from the end of
            what was written. A whole number of frames.
        :param timeout: Seconds to wait for the answer of the binary.
        :return: A coroutine that returns how many bytes of the tail had been sent
            already, also 0 when a flush or a new start dropped the tail before the
            command went out. None when the binary refused the command or did not
            answer it (one that does not know the command ignores it).
        """
        return self._replace_written_audio(
            tail_bytes, self.audio_bytes_written, self._anchor_generation, timeout
        )

    async def wait_audio_present(self, timeout: float = 5.0) -> bool:
        """
        Wait until the binary reports the current start cycle's audio arriving.

        The binary emits a one-shot ``[STATUS] audio`` when the first bytes of
        a start cycle land on its stdin (re-armed by each flush). Waiting for
        it before commanding START removes source/transcoder spin-up from the
        start lead.

        :param timeout: Seconds to wait for the signal.
        :return: True once audio is flowing; False on timeout.
        """
        try:
            await asyncio.wait_for(self._audio_present.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def wait_clock_ready(self, timeout: float = 2.5) -> tuple[ClockReadiness, int]:
        """
        Wait for the binary to project when the receiver's clock becomes usable.

        A receiver starts probing its clock as soon as it is connected, so the
        projection is available well before any anchor is announced and resolves
        from the receiver's first probe rather than from its full servo lock.

        :param timeout: Seconds to wait for the projection.
        :return: How the readiness resolved, and the projected instant (unix ms)
            at which the receiver's clock is usable — possibly already in the
            past when it is locked. Only :attr:`ClockReadiness.PROJECTED` carries
            an instant; every other outcome pairs with 0 and leaves the caller
            anchoring on its lead alone, but for reasons that differ enough to
            act on: a stalled receiver will render silence, NTP timing has no
            clock to wait for, and an unreported one is worth retrying.
        """
        try:
            await asyncio.wait_for(self._clock_ready.wait(), timeout)
        except TimeoutError:
            return (ClockReadiness.UNREPORTED, 0)
        return (self._clock_readiness, self._clock_ready_at_unix_ms)

    async def start(
        self, start_unix_ms: int = 0, position_ms: int = 0, *, join: bool = False
    ) -> int:
        """
        Anchor playback so the first pending stdin sample is audible at an instant.

        The first call begins playback (connection already established); a call
        after :meth:`flush` re-bases the frozen anchor and resumes from the ring.

        :param start_unix_ms: Unix-epoch milliseconds at which the first pending
            stdin sample must be audible. 0 means as soon as possible (the binary
            clamps to its minimum lead).
        :param position_ms: Media position mapped to that first sample, used as
            the base for elapsed reporting.
        :param join: This start must land on an already-live group timeline (a
            late joiner): the binary holds its ack until its receiver clock
            verification resolves whenever it arms, so the returned instant is
            the one the caller must map the joiner's content onto. Group/solo
            origin starts leave it False.
        :return: The true scheduled audible instant (unix ms) from the binary's
            started ack — the commanded instant when it was feasible, the
            corrected-forward one otherwise.
        :raises PlayerCommandFailed: If the START command cannot be delivered,
            the binary reports that it scheduled no instant, or it never
            acknowledged the start.
        """
        if not self.running or not self.connected:
            raise RuntimeError("Cannot start playback without a connected cliairplay process")
        self._anchor_generation += 1
        progress_generation = self._anchor_generation
        # A START re-anchors playout from scratch — the binary zeroes its own
        # re-anchor total on start/resume — so drop any shift accumulated against
        # the previous anchor (this also covers the warm-seek FLUSH->refill->START
        # path) to keep the server and binary baselines aligned.
        self.reset_reanchor_shift()
        self.start_pending = True
        # Whatever was pending belongs to the anchor being replaced here; a later
        # report describes what this start cycle was handed.
        self.audio_pending_ms = 0
        self._start_position = position_ms / 1000
        # This base is absolute, so a cut still outstanding against the previous
        # anchor is no longer part of it and must not be reconciled into it.
        self._pending_content_cut_ms = 0
        # Stamp the player's elapsed onto the new anchor's base right away: until
        # the binary's first status arrives, interpolation would otherwise keep
        # extending the previous anchor's clock, briefly mapping a bogus position.
        self.player.set_state_from_stream(elapsed_time=self._start_position, stream=self)
        self._arm_start_answer()
        self._start_was_join = join
        start_cmd = f"START_UNIX_MS={start_unix_ms}\nACTION=START"
        if join:
            start_cmd = f"START_UNIX_MS={start_unix_ms}\nSTART_JOIN=1\nACTION=START"
        self._start_waiting.set()
        try:
            await self._metadata_lock.acquire()
        finally:
            self._start_waiting.clear()
        try:
            if not await self._write_cli_command(start_cmd):
                # Surfacing the dropped delivery lets the session fall back to a
                # cold restart instead of waiting on an anchor that never happens.
                raise PlayerCommandFailed(
                    f"Could not deliver START to AirPlay player {self.player.protocol_id}"
                )
            # Supersede an in-flight pre-transition artwork render; the task
            # below then sends only what actually changed (a track change's
            # text/artwork). Unchanged title/artwork stay deduped — re-pushing
            # identical metadata around every anchor makes an Apple TV
            # re-render its Now Playing popup on each seek, and a re-anchor
            # cannot lose artwork anyway now that the binary carries the
            # artwork bytes in every now-playing push. The progress correction
            # is deliberately NOT sent here: every now-playing push visibly
            # refreshes the Apple TV screen, so the single settled correction
            # from the post-anchor media-updated nudge (+1s) does the job with
            # one refresh instead of two.
            self._metadata_generation += 1
        finally:
            self._metadata_lock.release()
        self.mass.create_task(
            self._send_current_metadata_without_progress(),
            task_id=f"airplay_metadata_after_start_{self._stream_id}",
            abort_existing=True,
        )
        # The binary always acks with the TRUE scheduled instant (correcting an
        # infeasible one forward), so the caller can verify the contract and
        # re-align a group. Both windows cover the buffered anchor retries; a
        # join may additionally hold its ack while receiver-clock verification
        # is armed. A reported failure answers either wait immediately.
        ack_timeout = (
            AIRPLAY_JOIN_START_ACK_TIMEOUT_MS if join else AIRPLAY_START_ACK_TIMEOUT_MS
        ) / 1000
        try:
            await asyncio.wait_for(self._started.wait(), ack_timeout)
        except TimeoutError as err:
            # Nothing confirmed the instant, so nothing may be mapped onto it:
            # an anchor the caller records but the receiver never played is a
            # timeline every later joiner then aligns itself against.
            raise PlayerCommandFailed(
                f"AirPlay player {self.player.display_name} did not acknowledge its "
                f"start within {ack_timeout:.1f}s (commanded instant {start_unix_ms})"
            ) from err
        if (error := self._start_error) is not None:
            # Nothing was anchored, so there is no instant to map content onto.
            # Failing here costs the caller the round-trip instead of the whole
            # ack timeout, and tells it apart from an unacknowledged start.
            raise PlayerCommandFailed(
                f"cliairplay could not start playback on {self.player.display_name}"
                + (f": {error.detail}" if error.detail else "")
            )
        # A malformed ack still answered the START, so the commanded instant is
        # what the binary applied (see the parse fallback in _handle_status_line).
        audible_unix_ms = self._start_ack[1] if self._start_ack else start_unix_ms
        if self.active_route == "RAOP":
            self.mass.create_task(
                self._send_start_progress_anchor(audible_unix_ms, progress_generation),
                task_id=f"airplay_progress_after_start_{self._stream_id}",
                abort_existing=True,
            )
        return audible_unix_ms

    def announce_position_at(self, audible_unix_ms: int) -> None:
        """
        Send the receiver its position once a start instant becomes audible.

        :param audible_unix_ms: The acknowledged audible start instant, in unix milliseconds.
        """
        self.mass.create_task(
            self._send_start_progress_anchor(audible_unix_ms, self._anchor_generation),
            task_id=f"airplay_progress_after_start_{self._stream_id}",
            abort_existing=True,
        )

    def rebase_position(self, position_ms: int) -> None:
        """
        Re-map reported progress onto a start instant that moved after the command.

        A join's START is acked with the instant the receiver can actually seat,
        which may be later than the commanded one. The caller maps its content
        onto that instant and reports the position that lands there.

        :param position_ms: Media position of the first sample the binary
            renders at the acked instant.
        """
        self._start_position = position_ms / 1000
        self._pending_content_cut_ms = 0
        self.player.set_state_from_stream(elapsed_time=self._start_position, stream=self)

    def move_position(self, seconds: float) -> None:
        """
        Move the reported position, for a source that jumped to another position.

        :param seconds: How much further in the source the audio is than was reported.
        """
        # what the binary reports counts from the start of this stream, so the base moves
        self._start_position += seconds
        elapsed_time = (self.player.corrected_elapsed_time or 0) + seconds
        self.player.set_state_from_stream(elapsed_time=elapsed_time, stream=self)
        if self._start_ack:
            self.announce_position_at(self._start_ack[1])

    def reset_reanchor_shift(self) -> None:
        """Clear the accumulated re-anchor shift."""
        self.cumulative_shift_seconds = 0.0

    async def send_metadata(  # noqa: PLR0915
        self,
        progress: int | None,
        metadata: PlayerMedia | None,
        send_artwork: bool = True,
        defer_artwork_followup: bool = False,
    ) -> None:
        """
        Send metadata to player.

        :param progress: Current playback position in seconds.
        :param metadata: Media metadata to send.
        :param send_artwork: Whether artwork should be rendered and sent.
        :param defer_artwork_followup: Deliver artwork that missed the bundle
            budget from a background task instead of awaiting it here.
        """
        metadata_checksum: str | None = None
        text_checksum: str | None = None
        artwork_checksum = ""
        duration = 0
        title = ""
        artist = ""
        album = ""
        item_id = ""
        item_identity = ""
        if metadata:
            duration = self._full_media_duration(metadata)
            # each field is a single line of the newline-delimited command
            title = strip_control_characters(metadata.title or "")
            artist = strip_control_characters(metadata.artist or "")
            album = strip_control_characters(metadata.album or "")
            item_id = metadata.queue_item_id or ""
            # The identity deliberately excludes duration and image url: a
            # value that shifts per seek or per media-update would re-send the
            # full metadata each time — which makes an Apple TV re-render its
            # Now Playing popup.
            text_checksum = f"{item_id}|{title}|{artist}|{album}"
            # how the binary tells now-playing items apart: the queue item
            # id, or the text for media without one (an audio source)
            item_identity = item_id or f"{title}|{artist}|{album}"
            # the artwork identity must survive URL-form changes: the session
            # media and the player state carry the same image behind different
            # base URLs, and re-sending on such a flip would re-render and
            # re-push identical artwork on every seek and media update
            artwork_checksum = _artwork_identity(metadata.image_url) if metadata.image_url else ""
            metadata_checksum = f"{text_checksum}|{artwork_checksum}"

        artwork_url: str | None = None
        artwork_render: asyncio.Task[str | None] | None = None
        metadata_generation = 0
        async with self._metadata_lock:
            if self._stopped or self._stopping:
                return
            if metadata_checksum is not None:
                if metadata_checksum != self._pending_metadata_checksum:
                    self._pending_metadata_checksum = metadata_checksum
                    self._metadata_generation += 1
                metadata_generation = self._metadata_generation
            if metadata and item_identity != self._metadata_item_identity:
                # the binary drops the artwork when the now-playing item
                # changes, so a new item needs it again, also when the image
                # is the same (the next track of an album)
                self._metadata_artwork_checksum = ""
            needs_artwork = artwork_checksum != self._metadata_artwork_checksum
            if (
                metadata
                and metadata_checksum is not None
                and text_checksum is not None
                and (needs_artwork or text_checksum != self._metadata_text_checksum)
            ):
                if text_checksum != self._metadata_text_checksum:
                    artwork_file: str | None = None
                    if (
                        send_artwork
                        and metadata.image_url
                        and needs_artwork
                        and metadata_generation not in self._artwork_render_generations
                    ):
                        # Budgeted pre-render so metadata and artwork ride ONE
                        # SENDMETA push: back-to-back now-playing rewrites (a
                        # bare replace followed by the artwork) intermittently
                        # wedge the Apple TV now-playing screen. A render that
                        # misses the budget keeps running and delivers through
                        # the ARTWORK command instead.
                        self._artwork_render_generations.add(metadata_generation)
                        artwork_url = metadata.image_url
                        artwork_file, artwork_render = await self._render_artwork_bounded(
                            artwork_url, metadata_generation
                        )
                    # The controls to offer and their state ride along when
                    # they changed: the receiver takes them with the now-playing
                    # item, and an Apple TV keeps those of the first one for the
                    # session, whichever push gets to the binary first.
                    controls = self._take_remote_controls()
                    cmd = "".join(f"{key}={value}\n" for key, value in controls.items())
                    # ITEMID gives the binary a stable per-track identity, so
                    # a later tag refinement for the same queue item (library
                    # enrichment can settle after playback starts) updates the
                    # receiver's now-playing item in place instead of
                    # presenting as a new track.
                    cmd += f"TITLE={title}\nARTIST={artist}\nALBUM={album}\n"
                    cmd += f"DURATION={duration}\nITEMID={item_id}\n"
                    if artwork_file:
                        cmd += f"ARTWORKFILE={artwork_file}\n"
                    cmd += "ACTION=SENDMETA\n"
                    if not await self.send_cli_command(cmd):
                        self._forget_remote_controls(controls)
                        if artwork_render is not None:
                            # the identity push never went out, so drop the
                            # render and let the next update retry from scratch
                            artwork_render.cancel()
                            self._artwork_render_generations.discard(metadata_generation)
                        return
                    self._metadata_text_checksum = text_checksum
                    self._metadata_item_identity = item_identity
                    # every identity push is followed by one explicit progress
                    # anchor, even at position zero: some receivers (WiiM Amp)
                    # mute a flushed-and-restarted session mid-track when no
                    # PROGRESS ever follows the SENDMETA, and un-mute on the
                    # first one that arrives
                    self._last_progress_sent = None
                    if artwork_file:
                        # the bundle delivered the artwork: settle it and stand
                        # down the ARTWORK follow-up
                        self._metadata_artwork_checksum = artwork_checksum
                        self._artwork_render_generations.discard(metadata_generation)
                        needs_artwork = False
                        artwork_url = None
                        artwork_render = None
                if metadata_generation != self._metadata_generation:
                    return
                if (
                    send_artwork
                    and metadata.image_url
                    and needs_artwork
                    and metadata_generation not in self._artwork_render_generations
                ):
                    self._artwork_render_generations.add(metadata_generation)
                    artwork_url = metadata.image_url
                elif not metadata.image_url or not needs_artwork:
                    self._metadata_artwork_checksum = artwork_checksum
            if progress is not None and (
                self._last_progress_sent is None or abs(progress - self._last_progress_sent) >= 2
            ):
                # duration rides along so the seek-rebased remaining time
                # reaches the device without re-sending the metadata identity
                duration_cmd = f"DURATION={duration}\n" if metadata else ""
                if await self.send_cli_command(f"{duration_cmd}PROGRESS={progress}"):
                    self._last_progress_sent = progress

        if artwork_url is not None:
            if defer_artwork_followup:
                # The caller sits on the time-critical connect path: the START
                # must not wait out a render that missed the bundle budget, so
                # the ARTWORK delivery continues on its own task (superseding
                # and teardown are handled by the generation and send gates).
                self.mass.create_task(
                    self._render_and_send_artwork(artwork_url, metadata_generation, artwork_render)
                )
            else:
                await self._render_and_send_artwork(
                    artwork_url, metadata_generation, artwork_render
                )

    async def send_remote_controls(self) -> None:
        """Tell the receiver which controls to offer for what plays, and their state, on a change."""
        if not (controls := self._take_remote_controls()):
            return
        if not await self.send_cli_command(
            "\n".join(f"{key}={value}" for key, value in controls.items())
        ):
            self._forget_remote_controls(controls)

    def handle_stream_loss(self, *, rejoin: bool = True, group_id: str | None = None) -> bool:
        """
        Take the player of a stream that was lost out of its group, and line up its return.

        A speaker of a set takes its set along. A set that plays on its own stops: it plays on
        all of its speakers or not at all.

        :param rejoin: Whether to line up its return, which a failed attempt to return does not get.
        :param group_id: Id of the group player it was joining, as it does not show up in it yet.
        :return: Whether the player led its group, whose state the player controller settles.
        """
        player = self.player
        # a speaker of a set leaves and re-joins a group with its set
        owner = player.owner or player
        # Candidates for the automatic re-join: the leader this member
        # was synced to (plus its other members, in case leadership
        # transfers while the backoff runs), or - when this was the
        # leader itself - the members that survive it. Captured before
        # the ungroup below mutates the group state (create_task
        # starts eagerly).
        was_leader = bool(owner.group_members)
        if group_id is None and owner.player:
            group_id = owner.player.active_group
        if owner.synced_to:
            rejoin_candidates = [owner.synced_to]
            if leader := owner.provider.get_protocol(owner.synced_to):
                rejoin_candidates += [
                    member_id
                    for member_id in leader.group_members
                    if member_id not in (owner.protocol_id, owner.synced_to)
                ]
        else:
            rejoin_candidates = [m for m in owner.group_members if m != owner.protocol_id]
        # Hand off to the player controller so it drops just this member, or
        # transfers leadership to a healthy member, instead of dissolving the
        # whole group over a single dead transport. A sync leader is left in
        # its current state here on purpose: the controller only transfers
        # leadership while the queue still looks active, and transfer_queue or
        # dissolve sets the final state.
        # The player leaves the group of its AirPlay sync leader only:
        # cmd_ungroup acts on the player at the visible/group level, which can
        # remove the member from its (sync)group - or, for a static member,
        # release the whole group (HA unjoin semantics) - over one dead
        # transport. The device fell out; its membership is intent that must
        # survive, so only the leader's live session loses it.
        if owner.synced_to:
            sync_leader = owner.provider.get_protocol(owner.synced_to)
            leader_player = sync_leader.player if sync_leader else None
        else:
            leader_player = owner.player if was_leader else None
        leaving: asyncio.Task[None] | None = None
        if leader_player is not None and owner.player is not None:
            leaving = self.mass.create_task(
                self._leave_group(leader_player, owner.player.player_id)
            )
        if rejoin and rejoin_candidates and not self._receiver_closed:
            # the group (or its successor) may still be playing:
            # schedule attempts to re-join it
            if was_leader:
                # it leads the group until it has left it, which waits for other commands
                owner.schedule_group_rejoin(rejoin_candidates, group_id, after=leaving)
            else:
                owner.schedule_group_rejoin(rejoin_candidates, group_id)
        if (
            (owner is not player or player.speakers)
            and (session := self.session)
            and session.feeds_only(owner)
        ):
            # a set plays on all of its speakers or not at all
            self.mass.create_task(session.stop())
        return was_leader

    def _full_media_duration(self, metadata: PlayerMedia) -> int:
        """
        Return the media's full track duration in whole seconds.

        The queue rewrites ``PlayerMedia.duration`` to the REMAINING time on a
        seek (the stream-restart convention for players whose position resets
        to zero). The spliced AirPlay timeline reports absolute positions, so
        the device needs the real total — and a total that changes on every
        seek also makes an Apple TV re-lay-out its Now Playing screen each
        time, which shows as a brief artwork/screen flash.

        :param metadata: Media whose duration is resolved.
        """
        if metadata.source_id and metadata.queue_item_id:
            queue_item = self.mass.player_queues.get_item(
                metadata.source_id, metadata.queue_item_id
            )
            if queue_item:
                streamdetails = queue_item.streamdetails
                full_duration = (
                    streamdetails.duration if streamdetails else None
                ) or queue_item.duration
                if full_duration:
                    return min(int(full_duration), 3600)
        return min(int(metadata.duration or 0), 3600)

    async def _render_artwork_bounded(
        self, artwork_url: str, metadata_generation: int
    ) -> tuple[str | None, asyncio.Task[str | None]]:
        """
        Start the artwork render and wait for it within the bundling budget.

        Called with the metadata lock held. A render that misses the budget is
        never cancelled: the returned task keeps running so the caller can hand
        it to :meth:`_render_and_send_artwork` for the ARTWORK delivery. The
        wait also yields early to a teardown or a pending START.

        :param artwork_url: The cover-art URL to render.
        :param metadata_generation: Generation the render belongs to.
        :return: The rendered artwork path (None when the budget was missed or
            the render failed) and the render task itself.
        """
        artwork_render = asyncio.create_task(
            self._prepare_artwork(artwork_url, metadata_generation)
        )
        # Neither a teardown nor a time-critical START must sit out the render
        # budget behind the metadata lock, so both release this wait early: a
        # teardown's doomed bundle write is then dropped by send_cli_command,
        # and a START's bundle goes out without artwork (the render delivers
        # through the ARTWORK command once it completes).
        teardown = asyncio.ensure_future(self._teardown_started.wait())
        start_waiting = asyncio.ensure_future(self._start_waiting.wait())
        waiters: set[asyncio.Future[Any]] = {artwork_render, teardown, start_waiting}
        try:
            await asyncio.wait(
                waiters,
                timeout=AIRPLAY_ARTWORK_RENDER_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            artwork_render.cancel()
            self._artwork_render_generations.discard(metadata_generation)
            raise
        finally:
            teardown.cancel()
            start_waiting.cancel()
        artwork_file = artwork_render.result() if artwork_render.done() else None
        return artwork_file, artwork_render

    async def _render_and_send_artwork(
        self,
        artwork_url: str,
        metadata_generation: int,
        render: asyncio.Task[str | None] | None = None,
    ) -> None:
        """
        Render and apply artwork for the current metadata generation.

        :param artwork_url: Source URL for the artwork; settles as the
            delivered artwork identity once the binary accepts the command.
        :param metadata_generation: Generation that must still be current before apply.
        :param render: Render already under way for this generation to deliver,
            instead of starting a new one.
        """
        try:
            if render is not None:
                artwork = await render
            else:
                artwork = await self._prepare_artwork(artwork_url, metadata_generation)
        except asyncio.CancelledError:
            if render is not None:
                render.cancel()
            async with self._metadata_lock:
                self._artwork_render_generations.discard(metadata_generation)
            raise
        async with self._metadata_lock:
            self._artwork_render_generations.discard(metadata_generation)
            if (
                artwork
                and not self._stopped
                and not self._stopping
                and metadata_generation == self._metadata_generation
                and await self.send_cli_command(f"ARTWORK={artwork}")
            ):
                self._metadata_artwork_checksum = _artwork_identity(artwork_url)

    async def _build_cli_args(  # noqa: C901, PLR0912, PLR0915
        self,
        use_shared_ptp: bool | None = None,
    ) -> list[str]:
        """
        Assemble the cliairplay argument list for this stream.

        :param use_shared_ptp: Whether a native AirPlay 2 stream attaches to the
            shared PTP clock daemon. The stream session passes an explicit
            group-wide decision so members never mix PTP and NTP timing; None
            reads the daemon's current readiness and decides from that.
        """
        cli_binary = await get_cli_binary()
        prov = cast("AirPlayProvider", self.prov)
        airplay_info = self.player.airplay_discovery_info
        raop_info = self.player.raop_discovery_info
        target_protocol = self.player.protocol_override or self.player.protocol
        streaming_mode = self.player.streaming_mode
        timing_arg: str | None = None
        if self.player.protocol_override == StreamingProtocol.RAOP:
            protocol_arg = "raop"
        elif streaming_mode == STREAMING_MODE_AP2_COMPAT:
            protocol_arg = "airplay2-compat"
        elif streaming_mode in (STREAMING_MODE_AP2_PTP, STREAMING_MODE_AP2_NTP):
            protocol_arg = "airplay2"
            timing_arg = "ptp" if streaming_mode == STREAMING_MODE_AP2_PTP else "ntp"
        elif target_protocol == StreamingProtocol.AIRPLAY2 and not raop_info:
            # With no RAOP fallback, force AirPlay 2 because featureless AP2-only
            # receivers cannot be identified by the binary's TXT-bit test.
            protocol_arg = "airplay2"
        else:
            protocol_arg = "auto"

        args: list[str] = [
            cli_binary,
            "--protocol",
            protocol_arg,
            "--dacp",
            prov.dacp_id,
            "--activeremote",
            self.active_remote_id,
            "--client-name",
            APPLICATION_NAME,
            "--client-app-id",
            IOS_APP_BUNDLE_ID,
            "--cmdpipe",
            self.commands_pipe.path,
            "--samplerate",
            str(self.pcm_format.sample_rate),
            "--bitdepth",
            str(self.pcm_format.bit_depth),
        ]
        if timing_arg:
            args += ["--timing", timing_arg]
        if self.requested_codec == ContentType.AAC:
            args += ["--codec", "aac"]

        # The binary owns the playback lead (2000 ms default, clamped to the
        # device-reported window) and there is no user override for it; the
        # receiver queue depth is the one tunable, passed as --latency below.

        # The endpoint must follow the same capability decision as the binary:
        # legacy RAOP uses _raop, while native and RAOP-compatible AP2 use _airplay.
        # An unresolved SRV leaves the port None or 0, which the binary's atoi() dials as 0.
        if target_protocol == StreamingProtocol.AIRPLAY2 and airplay_info:
            args += ["--port", str(airplay_info.port or AIRPLAY_DEFAULT_PORT)]
            args += ["--name", self.player.display_name]
            args += ["--hostname", str(airplay_info.server)]
        elif raop_info:
            args += ["--port", str(raop_info.port or RAOP_DEFAULT_PORT)]

        # mDNS properties from the RAOP service (needed by the RAOP-based flows)
        if raop_info:
            args += ["--udn", raop_info.name]
            for prop in ("et", "am", "pk", "pw", "cn"):
                if prop_value := raop_info.decoded_properties.get(prop):
                    args += [f"--{prop}", prop_value]
            # A legacy RAOP receiver without an md TXT key accepts no metadata at all
            # (some answer a metadata push with a 500 and drop the connection), but the
            # binary assumes full metadata support when --md is omitted. AirPlay 2 flows
            # keep that default: some receivers need metadata before they render audio.
            metadata_caps = raop_info.decoded_properties.get("md")
            if metadata_caps or target_protocol == StreamingProtocol.RAOP:
                args += ["--md", metadata_caps or ""]
        if target_protocol == StreamingProtocol.RAOP and self.player.settings.get_value(
            CONF_ENCRYPTION, True
        ):
            args += ["--encrypt"]

        # Full _airplay._tcp TXT for the binary's automatic route selection.
        # Some receivers advertise their AP2 feature bits only on _raop.ft.
        txt_records = serialize_txt_records(airplay_info) if airplay_info else ""
        if (
            airplay_info
            and not (
                airplay_info.decoded_properties.get("features")
                or airplay_info.decoded_properties.get("ft")
            )
            and raop_info
            and (raop_features := raop_info.decoded_properties.get("ft"))
        ):
            txt_records = f"{txt_records} ft={raop_features}".strip()
        if txt_records:
            args += ["--txt", txt_records]

        # HAP credentials (triggers native AP2 flow when present)
        if creds := self.player.get_setup_value(CONF_AIRPLAY_CREDENTIALS):
            creds_str = str(creds)
            if len(creds_str) == 192:
                args += ["--auth", creds_str]
            else:
                self.player.logger.warning(
                    "Invalid credentials length: %d (expected 192)", len(creds_str)
                )

        # Legacy Apple TV RAOP pairing secret
        if raop_creds := self.player.get_setup_value(CONF_RAOP_CREDENTIALS):
            # Credentials format is "client_id:auth_secret", the binary expects the secret
            creds_str = str(raop_creds)
            auth_secret = creds_str.split(":", 1)[1] if ":" in creds_str else creds_str
            args += ["--secret", auth_secret]

        # Device password
        if password := self.player.device_password:
            args += ["--password", password]

        # Shared PTP daemon clock (multi-room sync for native AP2 streams). The
        # decision is made once per session and passed in, so every native AP2
        # member of a sync group uses the same timing source and cannot drift.
        # Without a caller-supplied decision (use_shared_ptp is None) the stream
        # gates on the daemon serving rather than merely running: between spawn and
        # the daemon publishing its clock there is nothing to attach to, and a
        # stream that asks anyway silently takes its own timing instead.
        if target_protocol == StreamingProtocol.AIRPLAY2:
            # Deeper receiver queue for devices whose pipeline starves at the stock depth.
            depth_ms = self._queue_depth_ms = self.player.buffer_depth_ms
            if depth_ms:
                args += ["--latency", str(depth_ms)]
            shared_ptp = prov.ptp_daemon_ready if use_shared_ptp is None else use_shared_ptp
            if shared_ptp:
                args += ["--ptp-shared"]

        # Local interface binding
        target_ip = str(self.player.device_info.ip_address)
        if_arg = await self.mass.streams.get_source_ip(target_ip)
        if if_arg:
            args += ["--if", if_arg]

        # Address advertised inside the protocol (timing peers) for hosts where the
        # reachable address differs from the bind address (e.g. containers). The binary
        # treats this as authoritative for the receiver's clock-source filter and it
        # outranks its own connection-derived fallback, so only pass an address the user
        # actually configured: an auto-detected one would silence a receiver whenever it
        # names an interface the timing packets do not leave from.
        publish_arg = self.mass.streams.get_publish_ip(target_ip)
        if publish_arg and publish_arg != if_arg:
            args += ["--publish-ip", publish_arg]

        # The addressing the stream ends up with is the first thing needed when triaging
        # a connection or timing issue from a user's log, and it is invisible otherwise:
        # both flags are dropped silently when no value applies here.
        self.player.logger.debug(
            "cliairplay network binding for player %s: if=%s publish_ip=%s",
            self.player.protocol_id,
            if_arg or "<all interfaces>",
            publish_arg or "<not configured>",
        )

        # Debug level
        if self.prov.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            args += ["--debug", "10"]
        elif self.prov.logger.isEnabledFor(logging.DEBUG):
            args += ["--debug", "5"]

        # Read after the last await: the process exists before anything else can run,
        # and from then on it pins the rate of the timeline it was given.
        args += cli_clock_args(self.mass.timeline_clock)

        # Audio is fed continuously on the process stdin; the binary reads it into
        # a single ring buffer for the whole session lifetime (flushed and
        # refilled in place on a seek, never reconnected).
        args.append(self.player.address)
        return args

    async def _stdout_reader(self) -> None:
        """
        Monitor stdout for the running cliairplay process.

        The binary reports its resolved route at startup, the effective lead
        plus receiver-reported buffering window after connect, the audio formats
        the receiver advertises, and the result of MediaRemote now-playing
        pushes (Apple devices):
          [STATUS] route protocol=<raop|airplay2> flow=<...> timing=<ntp|ptp> buffered=<0|1>
          [STATUS] latency lead_ms=<int> device_min_frames=<int> device_max_frames=<int>
          [STATUS] capabilities requested=<hex> realtime_formats=<hex> realtime_known=<0|1>
            buffered_formats=<hex> buffered_known=<0|1> aac_formats=<hex>
          [STATUS] mrp path=<command> status=<http status>
          [EVENT] remote command=<play|pause|play_pause|stop|next|previous>
          [EVENT] remote command=seek position_ms=<int>
          [EVENT] remote command=skip interval_ms=<signed int>
          [EVENT] remote command=shuffle enabled=<0|1>
          [EVENT] remote command=repeat mode=<off|one|all>
        """
        if not self._cli_proc:
            return
        buffer = b""
        while chunk := await self._cli_proc.read(1024):
            buffer += chunk
            while b"\n" in buffer:
                raw_line, buffer = buffer.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                if "[STATUS] route" in line:
                    self._parse_route_status(line)
                elif "[STATUS] mrp" in line:
                    self._parse_mrp_status(line)
                elif "[STATUS] latency" in line:
                    self._parse_latency_status(line)
                elif "[STATUS] capabilities" in line:
                    self._parse_capabilities_status(line)
                elif line.startswith("[EVENT] remote command="):
                    self._parse_remote_event(line)
                self.player.logger.log(
                    VERBOSE_LOG_LEVEL, "cliairplay for %s: %s", self.player.display_name, line
                )

    def _parse_remote_event(self, line: str) -> None:
        """Dispatch a normalized remote command reported by cliairplay."""
        event = line.removeprefix("[EVENT] remote command=").strip()
        command_value, _, arguments = event.partition(" ")
        if command_value == AirPlayRemoteCommand.SKIP:
            self._parse_remote_skip(arguments.split())
            return
        try:
            command = AirPlayRemoteCommand(command_value)
        except ValueError:
            self.player.logger.warning(
                "Ignoring unknown cliairplay remote command: %s", command_value
            )
            return
        fields = dict(argument.partition("=")[::2] for argument in arguments.split())
        position_ms: int | None = None
        if command == AirPlayRemoteCommand.SEEK:
            try:
                position_ms = int(fields.get("position_ms", ""))
            except ValueError:
                self.player.logger.warning("Ignoring a remote seek without a position")
                return
        elif command == AirPlayRemoteCommand.SHUFFLE and fields.get("enabled") not in ("0", "1"):
            self.player.logger.warning("Ignoring a remote shuffle without a state")
            return
        elif command == AirPlayRemoteCommand.REPEAT and fields.get("mode") not in (
            RepeatMode.OFF,
            RepeatMode.ONE,
            RepeatMode.ALL,
        ):
            self.player.logger.warning("Ignoring a remote repeat without a mode")
            return
        # Receiver storm guard: MediaRemote re-sends an unfulfilled transport
        # command at ~10 Hz (measured on tvOS: a next-track storm at end of
        # item drowned the whole server in seeks until playback collapsed).
        # No human intends repeats that fast, so only one command per window
        # is honored; the suppressed repeats are counted and reported loudly
        # as the support signal. A seek to another position, or a shuffle or
        # repeat asking another state, is not a repeat. Next/previous and stop
        # take a while to take effect, and a receiver repeats a stop (about
        # every 200 ms) for as long as playback goes on. An Apple TV sends one
        # press of repeat as four of the same command, about 105 ms apart.
        slow_commands = (
            AirPlayRemoteCommand.NEXT,
            AirPlayRemoteCommand.PREVIOUS,
            AirPlayRemoteCommand.STOP,
        )
        window = 2.0 if command in slow_commands else 0.5
        now = time.monotonic()
        last, last_arguments = self._remote_command_last.get(command_value, (0.0, ""))
        if now - last < window and arguments == last_arguments:
            self._remote_commands_suppressed += 1
            suppressed = self._remote_commands_suppressed
            # routine repeats are no storm yet: a stop until playback has ended, the burst
            # of one repeat press, a second tap before the state of the first came back
            expected_repeats = (
                AirPlayRemoteCommand.STOP,
                AirPlayRemoteCommand.SHUFFLE,
                AirPlayRemoteCommand.REPEAT,
            )
            first_reported = 10 if command in expected_repeats else 1
            if suppressed in (first_reported, 10) or suppressed % 100 == 0:
                self.player.logger.warning(
                    "Storm guard: suppressed %d repeated remote '%s' "
                    "command(s) from %s within %.1fs",
                    suppressed,
                    command_value,
                    self.player.display_name,
                    window,
                )
            return
        self._remote_command_last[command_value] = (now, arguments)
        self._remote_commands_suppressed = 0
        prov = cast("AirPlayProvider", self.prov)
        if command == AirPlayRemoteCommand.SEEK:
            prov.handle_remote_command(self.player, command, position_ms=position_ms)
        elif command == AirPlayRemoteCommand.SHUFFLE:
            prov.handle_remote_command(
                self.player, command, shuffle_enabled=fields["enabled"] == "1"
            )
        elif command == AirPlayRemoteCommand.REPEAT:
            prov.handle_remote_command(self.player, command, repeat_mode=RepeatMode(fields["mode"]))
        else:
            prov.handle_remote_command(self.player, command)

    def _parse_remote_skip(self, arguments: list[str]) -> None:
        """Dispatch a skip forward or back asked of the receiver."""
        fields = dict(argument.partition("=")[::2] for argument in arguments)
        try:
            interval_ms = int(fields.get("interval_ms", ""))
        except ValueError:
            interval_ms = 0
        if not interval_ms:
            self.player.logger.warning("Ignoring a remote skip without an interval")
            return
        # not held against the last one: two skips of the same length are two commands
        prov = cast("AirPlayProvider", self.prov)
        prov.handle_remote_command(self.player, AirPlayRemoteCommand.SKIP, interval_ms=interval_ms)

    def _parse_mrp_status(self, line: str) -> None:
        """
        Parse a [STATUS] mrp line and report how the now-playing push landed.

        A push the device accepted is routine bookkeeping and stays at debug.
        A rejection is not: it is why a now-playing screen stays blank or keeps
        the previous track's art, with nothing else about the session looking
        wrong, so it is reported.

        :param line: The status line, in one of the shapes
            ``[STATUS] mrp path=<command|channel> status=<int>`` or
            ``[STATUS] mrp artwork=<posted|rejected> ...``.
        """
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        display_name = self.player.display_name
        if artwork := fields.get("artwork"):
            # The artwork variants carry no path=, and a rejection reports its
            # reason plus a clear_status rather than a status of its own.
            if artwork == "rejected":
                self.player.logger.warning(
                    "%s rejected the now-playing artwork (%s, %s bytes); its screen keeps "
                    "whatever art it had",
                    display_name,
                    fields.get("reason", "no reason given"),
                    fields.get("bytes", "?"),
                )
            else:
                self.player.logger.debug(
                    "MRP now-playing artwork accepted by %s (%s bytes, HTTP %s)",
                    display_name,
                    fields.get("bytes", "?"),
                    fields.get("status", "?"),
                )
            return
        if fields.get("path") == "channel":
            # Not an HTTP status: 0 = the opt-in data channel was attempted and
            # did not come up, 1 = established.
            self.player.logger.debug(
                "MRP data channel for %s: %s",
                display_name,
                "established" if fields.get("status") == "1" else "not established",
            )
            return
        # Only a 2xx means the device took the push. Nothing else on this
        # control channel does - a redirect is as much "not accepted" as a 4xx.
        # A status of 0 is the "unreported" reading (the field is missing or
        # unusable), which says nothing about how the push landed, so only a
        # reported status is judged - warning about a field the binary never
        # sent would report a rejection that nothing observed.
        status = _status_int(fields, "status")
        rejected = bool(status) and not (HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES)
        self.player.logger.log(
            logging.WARNING if rejected else logging.DEBUG,
            "MRP now-playing push (%s path) for %s: HTTP %s",
            fields.get("path", "?"),
            display_name,
            fields.get("status", "?"),
        )

    def _parse_capabilities_status(self, line: str) -> None:
        """Parse the [STATUS] capabilities line: the player's audio formats and the codec sent."""
        # The binary reports the format tables it read from the receiver's /info,
        # which corrects a device that was unreachable when it was discovered.
        # Only the native AirPlay 2 flow reads them; the other routes report
        # zeroes with the known flags unset. A change applies to the next stream.
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        formats = 0
        for mask_field, known_field in (
            ("realtime_formats", "realtime_known"),
            ("buffered_formats", "buffered_known"),
        ):
            if fields.get(known_field) == "1":
                formats |= _status_int(fields, mask_field, base=16)
        if formats and formats != self.player.advertised_audio_formats:
            self.player.logger.debug(
                "Audio formats advertised by %s changed to 0x%x",
                self.player.display_name,
                formats,
            )
            self.player.advertised_audio_formats = formats
        # the binary sends no AAC on NTP timing, which tells nothing about the receiver
        # when the user forced that timing
        if formats and self.player.streaming_mode != STREAMING_MODE_AP2_NTP:
            aac_formats = _status_int(fields, "aac_formats", base=16)
            self.player.aac_supported = bool(aac_formats & AIRPLAY_AAC_FORMAT)
        if self.output_codec == ContentType.AAC:
            requested = _status_int(fields, "requested", base=16)
            self._settle_aac(sent=bool(requested & AIRPLAY_AAC_FORMAT))

    def _settle_aac(self, sent: bool) -> None:
        """
        Take over what the binary made of the AAC it was asked for, and log the route.

        :param sent: Whether it sends AAC; the receiver gets ALAC otherwise.
        """
        if sent:
            # AAC always goes over the buffered stream, also when the route line said otherwise
            self.buffered_route = True
            self.active_route = "AirPlay 2 (buffered, PTP, AAC)"
        else:
            self.output_codec = ContentType.ALAC
            if (session := self.session) is not None:
                session.publish_output_plan(self.player, self, session.media)
        self._log_route()

    def _parse_route_status(self, line: str) -> None:
        """Parse the [STATUS] route line: which route this stream takes."""
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        protocol = fields.get("protocol", "")
        self.buffered_route = protocol == "airplay2" and fields.get("buffered") == "1"
        self._compat_route = protocol == "airplay2" and fields.get("flow") == "raop-compat"
        if protocol == "airplay2":
            flow = fields.get("flow", "")
            timing = fields.get("timing", "")
            details = "buffered" if fields.get("buffered") == "1" else flow
            self.active_route = f"AirPlay 2 ({details}, {timing.upper()})"
        else:
            self.active_route = "RAOP"
        # the capabilities line tells whether AAC is sent, which changes the route
        if self.output_codec != ContentType.AAC:
            self._log_route()

    def _log_route(self) -> None:
        """Log which route this stream took."""
        self.player.logger.info(
            "Streaming to %s via %s", self.player.display_name, self.active_route
        )

    def _parse_latency_status(self, line: str) -> None:
        """Parse and store the [STATUS] latency line reported by the binary."""
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        # Read field by field: one unusable value used to abandon the rest of
        # the line, leaving whatever came after it stale from the previous
        # report while the values before it had already moved. Every field here
        # means "unreported" at 0, so a missing or malformed one lands there.
        self.latency_lead_ms = _status_int(fields, "lead_ms")
        self.device_min_frames = _status_int(fields, "device_min_frames")
        self.device_max_frames = _status_int(fields, "device_max_frames")
        self.warm_lead_ms = _status_int(fields, "warm_lead_ms")
        self.player.logger.debug(
            "Device latency for %s: lead=%dms, warm lead=%dms, "
            "buffer window=%d-%d frames (0=unreported)",
            self.player.display_name,
            self.latency_lead_ms,
            self.warm_lead_ms,
            self.device_min_frames,
            self.device_max_frames,
        )

    async def _stderr_reader(self) -> None:
        """
        Monitor stderr for the running cliairplay process.

        The binary emits normalized [STATUS] messages:
          [STATUS] connected
          [STATUS] playing elapsed_ms=<ms>
          [STATUS] paused
          [STATUS] eof
          [STATUS] stopped (STOP done, the receiver is released)
          [STATUS] receiver_closed (the receiver ended the session itself)
          [STATUS] announce_started at_unix_ms=<ms> duration_ms=<ms>
          [STATUS] announce_done [cancelled=1]
          [STATUS] replaced requested_bytes=<n> late_bytes=<n> [head_unix_ms=<ms>]
          [STATUS] error code=<slug> http=<int> detail="<short text>"
            (auth_required/auth_failed/pairing_refused/connect_failed are terminal; the
             start_failed/flush_failed/announce_failed/replace_failed command slugs
             answer a pending ack)
          [ERROR] <message>
        """
        player = self.player
        logger = player.logger
        if not self._cli_proc:
            return
        async for line in self._cli_proc.iter_stderr():
            if self._stopped:
                break
            if self._handle_status_line(line):
                self.ended_cleanly = True
                break
            if not self.connected and any(
                marker in line for marker in _CLI_CONNECTION_RESET_MARKERS
            ):
                self._connection_reset_logged = True
            # Routine binary output is verbose-only so it never floods a user's log, but
            # its own diagnostics (a failed socket bind, a missing receiver clock) are the
            # first thing needed when triaging silent playback, so those stay visible.
            # Every line names its speaker: the provider logger is shared, so the output
            # of several concurrent streams is otherwise impossible to tell apart.
            level = (
                logging.WARNING
                if any(marker in line.lower() for marker in CLI_PROBLEM_MARKERS)
                else VERBOSE_LOG_LEVEL
            )
            logger.log(level, "cliairplay for %s: %s", player.display_name, line)
            await asyncio.sleep(0)

        logger.debug("cliairplay stderr reader ended for %s", player.display_name)
        self._process_ended.set()
        if not self._stopped and not self._stopping:
            self._stopped = True
            try:
                if not self.ended_cleanly:
                    if self.superseded or player.stream is not self:
                        # This stream is on its way out, or a newer session
                        # (native or Sendspin bridge) owns the player, so this
                        # process's death says nothing about the device:
                        # ungrouping or scheduling a re-join over it would tear
                        # down the session that replaced it. The teardown flags
                        # are not consulted here: this branch runs from the
                        # reader that sets them.
                        logger.debug(
                            "superseded cliairplay process stopped for %s", player.display_name
                        )
                        return
                    if self._receiver_closed:
                        # Another sender took the receiver over: it leaves the group
                        # session like a failed member, but is not re-joined, which
                        # would take the receiver back.
                        logger.info(
                            "%s ended the AirPlay session (another sender took over)",
                            player.display_name,
                        )
                    else:
                        logger.warning(
                            "cliairplay process stopped unexpectedly for %s", player.display_name
                        )
                    if not player.renders_audio:
                        # the device of a set only shows what its speakers play: they play on
                        if (session := self.session) is not None:
                            self.mass.create_task(
                                session.end_silent_member(player, taken_over=self._receiver_closed)
                            )
                        return
                    # a stream that never connected is a join that failed, which lines up no
                    # return of its own
                    if self.handle_stream_loss(rejoin=self.connected):
                        return
                player.set_state_from_stream(state=PlaybackState.IDLE, elapsed_time=0, stream=self)
                if not self.ended_cleanly:
                    self._restart_lost_queue()
            finally:
                if self._input_ended:
                    # the binary reports eof only once its drain is done, yet keeps the
                    # receiver session open awaiting a new START: stop it (which also
                    # removes the command pipe) in a task, as stop() waits for this reader
                    self.mass.create_task(self.stop())
                else:
                    await self.commands_pipe.remove()

    def _restart_lost_queue(self) -> None:
        """Ask the queue of a solo player that lost its stream to restart where it plays now."""
        player = self.player
        media = self.session.media if self.session else None
        if self._receiver_closed or self.prevent_playback:
            reason = "another sender or source took the device over"
        elif (
            media is None
            or not media.queue_session_id
            or player.player is None
            or media.source_id != self.mass.player_queues.queue_id_for(player.player.player_id)
        ):
            # the stream of a group plays the queue of the group or its leader, which the
            # group re-join covers; a Sendspin bridge stream has no session
            reason = "it did not play the queue of this player"
        elif self.mass.player_queues.restart_lost_flow_stream(
            media.source_id, media.queue_session_id
        ):
            player.logger.debug(
                "Requested a restart of the queue of %s after its stream was lost",
                player.display_name,
            )
            return
        else:
            reason = "the queue was halted, moved on, played out or restarted too often"
        player.logger.debug(
            "Not restarting the queue of %s after its stream was lost: %s",
            player.display_name,
            reason,
        )

    def _handle_status_line(self, line: str) -> bool:  # noqa: C901, PLR0912, PLR0915
        """Dispatch one cliairplay status line; True ends the stderr loop."""
        player = self.player
        if "[STATUS] connected" in line:
            self._connected.set()
            # whatever the device accepted just now is a working password
            player.set_password_invalid(False)
        elif "[STATUS] playing elapsed_ms=" in line:
            try:
                millis = int(line.split("elapsed_ms=")[1])
            except ValueError, IndexError:
                pass
            else:
                self._update_elapsed(millis / 1000)
        elif "[STATUS] paused" in line:
            self.start_pending = False
            player.set_state_from_stream(state=PlaybackState.PAUSED, stream=self)
        elif "[STATUS] started " in line:
            try:
                fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
                requested = int(fields.get("requested_unix_ms", 0))
                actual = int(fields.get("at_unix_ms", 0))
            except ValueError, IndexError:
                # Malformed ack: leave _start_ack unset so the caller falls
                # back to trusting the commanded instant, without waiting out
                # the ack timeout.
                pass
            else:
                # A line missing at_unix_ms parses as 0, which is never a real
                # instant: treat it like the malformed ack above rather than
                # handing the caller 0 as the scheduled instant.
                if actual:
                    self._start_ack = (requested, actual)
                if requested and actual and abs(actual - requested) > 2:
                    # A correction on its own is self-healed: a join lands on it
                    # by design, and a solo start simply adopts it as the anchor.
                    # Only the session knows when one costs something - a group
                    # that has to be re-anchored to converge - and it raises that
                    # to a warning itself.
                    player.logger.info(
                        "AirPlay start corrected by %+d ms on %s (requested %d, scheduled %d)",
                        actual - requested,
                        player.display_name,
                        requested,
                        actual,
                    )
            # An ack and a failure are the two mutually exclusive answers to one
            # START, so each clears the other: the caller then reads whichever
            # answer released its wait, with nothing left from the previous one.
            self._start_error = None
            self._started.set()
        elif "[STATUS] anchor_corrected " in line:
            self._parse_anchor_corrected(line)
        elif "[STATUS] content_cut " in line:
            self._parse_content_cut(line)
        elif "[STATUS] clock_ready " in line:
            self._parse_clock_ready(line)
        elif "[STATUS] clock_verified" in line:
            self._parse_clock_verified(line)
        elif "[STATUS] flushed" in line:
            # A splice-timeline member reports the audible instant of its
            # frozen delivery head; the warm START must anchor beyond it (a
            # commanded instant at or behind the head splices at the head,
            # silently breaking the shared instant).
            if "head_unix_ms=" in line:
                try:
                    self.flushed_head_unix_ms = int(
                        line.split("head_unix_ms=")[1].split(maxsplit=1)[0]
                    )
                except ValueError, IndexError:
                    self.flushed_head_unix_ms = 0
            else:
                self.flushed_head_unix_ms = 0
            self._flush_error = None
            self._flushed.set()
        elif "[STATUS] announce_started" in line:
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            self._announce_ack = (
                _status_int(fields, "at_unix_ms"),
                _status_int(fields, "duration_ms"),
            )
            # The started report and a reported announce failure are the two
            # mutually exclusive answers to one arm, so each clears the other.
            self._announce_error = None
            self._announce_started.set()
        elif "[STATUS] announce_done" in line:
            self._announce_done_cancelled = "cancelled=1" in line
            self._announce_done.set()
        elif "[STATUS] replaced " in line:
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            self._replace_late_bytes = _status_int(fields, "late_bytes")
            self._replace_error = None
            self._replaced.set()
        elif "[STATUS] audio " in line:
            if "buffered_ms=" in line:
                try:
                    self.audio_pending_ms = int(line.split("buffered_ms=")[1].split(maxsplit=1)[0])
                except ValueError, IndexError:
                    self.audio_pending_ms = 0
            else:
                self.audio_pending_ms = 0
            self._audio_present.set()
        elif "[STATUS] mrp" in line:
            # The artwork reports arrive on stderr; the now-playing push
            # status arrives on stdout. One parser serves both shapes, so
            # each reader dispatches the mrp lines its own pipe carries.
            self._parse_mrp_status(line)
        elif "[STATUS] idle_timeout" in line:
            # a parked (paused) session outlived the binary's idle cap;
            # treat it as a normal end of stream
            player.logger.debug("cliairplay idle timeout reached")
            return True
        elif "[STATUS] eof" in line:
            player.logger.debug("End of stream reached")
            self._input_ended = True
            return True
        elif "[STATUS] stopped" in line:
            self._stop_acked.set()
        elif "[STATUS] receiver_closed" in line:
            self._receiver_closed = True
        elif "[STATUS] REANCHOR" in line:
            self._parse_reanchor_status(line)
        elif "[STATUS] error " in line:
            self._parse_error_status(line)
        elif CLI_NATIVE_CONTROL_FAILURE in line:
            self._handle_native_control_failure()
            player.logger.error("cliairplay: %s", line.strip())
        elif "[ERROR]" in line:
            player.logger.error("cliairplay: %s", line.strip())
        return False

    def _update_elapsed(self, elapsed_time: float) -> None:
        """Update elapsed time against the current start anchor's media position."""
        # the binary's elapsed restarts at each START; report against its base
        elapsed_time += self._start_position
        # The binary only emits this status while actually playing, so it is
        # also the signal that drives the player into the PLAYING state.
        self.start_pending = False
        self.player.set_state_from_stream(
            state=PlaybackState.PLAYING, elapsed_time=elapsed_time, stream=self
        )

    def _parse_reanchor_status(self, line: str) -> None:
        """
        Parse the machine-readable [STATUS] REANCHOR line.

        The binary reports the shift cumulative since the last start/resume
        directly, so this SETS the tracked shift, using the sample rate carried
        on the line when present, and reports it to the stream session.

        :param line: The status line, e.g. ``[STATUS] REANCHOR shifted_frames=67870
            total_shifted_frames=135740 sample_rate=44100``.
        """
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        try:
            total_frames = int(fields["total_shifted_frames"])
        except KeyError, ValueError:
            return
        self.cumulative_shift_seconds = total_frames / self._reanchor_sample_rate(
            fields.get("sample_rate")
        )
        self.player.logger.debug(
            "cliairplay re-anchored %s after PCM starvation: cumulative shift %.3fs",
            self.player.display_name,
            self.cumulative_shift_seconds,
        )
        if self.session is not None:
            self.session.on_member_reanchored()

    def _reanchor_sample_rate(self, reported: str | None) -> int:
        """Return the frame->seconds rate, preferring a valid rate reported on the line."""
        if reported is not None:
            try:
                rate = int(reported)
            except ValueError:
                rate = 0
            if rate > 0:
                return rate
        return self.pcm_format.sample_rate or 44100

    async def _prepare_artwork(self, image_url: str, _generation: int) -> str | None:
        """
        Return a cached JPEG path for the binary to embed.

        The binary consumes artwork as a local file only; it does not fetch
        URLs. The image is flattened to JPEG and stored in the shared thumbnail
        cache.

        :param image_url: The (imageproxy or remote) cover-art URL.
        :param _generation: Metadata generation associated with the render request.
        """
        try:
            return await get_image_thumb_path(
                self.mass,
                image_url,
                AIRPLAY_ARTWORK_SIZE,
                "",
                image_format="JPEG",
                flatten_transparency=True,
            )
        except Exception as err:  # noqa: BLE001 - artwork is optional, playback goes on without it
            self.player.logger.debug("Could not prepare artwork: %s", err)
            return None

    def _current_metadata(self) -> PlayerMedia | None:
        """Return the media the active stream should push to the device."""
        owner = self.player.owner
        state_media = owner.player.current_media if owner and owner.player else None
        if self.session is None:
            # a Sendspin bridge stream: it plays what its player plays, which is
            # also what the media-updated pushes send
            return state_media
        metadata = self.session.media
        # Prefer the state-composed media when it describes the same queue
        # item: core composes the canonical display text there (title with
        # version, album fallbacks, live radio tags), while the session media
        # carries the plain queue-item text. The media-updated pushes send the
        # state composition, so pushing anything else here flips the metadata
        # identity checksum back and forth — and every flip is a full
        # now-playing replace that makes an Apple TV degrade its Now Playing
        # screen on the next track change.
        if (
            metadata is not None
            and state_media is not None
            and state_media.queue_item_id
            and state_media.queue_item_id == metadata.queue_item_id
        ):
            return state_media
        # A live source only names itself on the session media ("Spotify Connect
        # (Kitchen)"); the state media carries the track it plays right now.
        if (
            metadata is not None
            and metadata.media_type == MediaType.AUDIO_SOURCE
            and state_media is not None
            and not state_media.queue_item_id
            and state_media.title
        ):
            return state_media
        return metadata

    def _take_remote_controls(self) -> dict[str, str]:
        """
        Return what the binary was not told yet of the controls to offer, by command key.

        They count as told from here on, so a push that starts meanwhile leaves them out.
        """
        controls = cast("AirPlayProvider", self.prov).get_remote_controls(self.player)
        # the state goes ahead of the list, so a button that is newly offered shows it at once
        current: dict[str, str] = {}
        if AirPlayRemoteCommand.SHUFFLE in controls.commands:
            current["SHUFFLE"] = "1" if controls.shuffle_enabled else "0"
        if AirPlayRemoteCommand.REPEAT in controls.commands:
            current["REPEAT"] = controls.repeat_mode
        current["CONTROLS"] = ",".join(controls.commands)
        changed = {
            key: value for key, value in current.items() if self._remote_controls.get(key) != value
        }
        self._remote_controls.update(changed)
        return changed

    def _forget_remote_controls(self, controls: dict[str, str]) -> None:
        """
        Have the next push tell the binary these controls again.

        :param controls: What did not arrive, by command key.
        """
        for key, value in controls.items():
            # a value taken meanwhile replaced this one
            if self._remote_controls.get(key) == value:
                del self._remote_controls[key]

    async def _send_start_progress_anchor(self, audible_unix_ms: int, generation: int) -> None:
        """
        Send a RAOP progress anchor once an acknowledged start becomes audible.

        :param audible_unix_ms: Acknowledged audible start instant on the cliairplay
            timeline, in unix milliseconds.
        :param generation: Start generation that owns this progress update.
        """
        # Live inputs do not necessarily have media metadata, so the normal
        # media-updated push can omit PROGRESS. Some RAOP receivers then remain
        # silent after a restart despite accepting audio. The binary drops a
        # PROGRESS that arrives before the session streams, so wait until the
        # audible instant, and discard updates belonging to a stopped/flushed/old
        # start. An ASAP start without a usable ack reports 0: treat it as now.
        clock = self.mass.timeline_clock
        audible = audible_unix_ms / 1000 if audible_unix_ms > 0 else cli_clock_time(clock)
        await asyncio.sleep(max(0, audible - cli_clock_time(clock)) + 0.1)
        async with self._metadata_lock:
            if generation != self._anchor_generation or not self.running or not self.connected:
                return
            position = self._start_position + max(0, cli_clock_time(clock) - audible)
            # it is below zero while a source that jumped back to its start is not heard yet
            progress = max(0, int(position))
            if await self.send_cli_command(f"PROGRESS={progress}"):
                self._last_progress_sent = progress

    async def _send_current_metadata(
        self, send_artwork: bool = True, defer_artwork_followup: bool = False
    ) -> None:
        """
        Send metadata for the media owned by the active stream.

        :param send_artwork: Whether artwork should be rendered and sent.
        :param defer_artwork_followup: Deliver artwork that missed the bundle
            budget from a background task instead of awaiting it here.
        """
        metadata = self._current_metadata()
        if not metadata:
            return
        progress = int(metadata.corrected_elapsed_time or 0)
        await self.send_metadata(
            progress,
            metadata,
            send_artwork=send_artwork,
            defer_artwork_followup=defer_artwork_followup,
        )

    async def _send_current_metadata_without_progress(self) -> None:
        """
        Send only the identity metadata for the active stream's media.

        Used right after a commanded START: the anchor may still be settling,
        so the position correction is left to the post-anchor media-updated
        nudge — one settled now-playing refresh on the device instead of two.
        """
        metadata = self._current_metadata()
        if not metadata:
            return
        await self.send_metadata(None, metadata)

    async def _send_current_volume(self) -> None:
        """Send the player's current volume level to the device, muted as zero."""
        volume = 0 if self.player.volume_muted else self.player.volume_level
        await self.send_cli_command(self.player.volume_command(volume or 0))

    async def _resend_native_start_volume(self, volume: float, level_at: float) -> None:
        """
        Send the native start volume again, unless it no longer applies or was overruled.

        It is overruled by a volume command given through Music Assistant after the level
        it repeats was read or commanded.

        :param volume: The AirPlay volume (dB) the session started at.
        :param level_at: When that level was read or commanded, as a time.monotonic()
            timestamp.
        """
        if self.player.native_start_volume is None or self.player.volume_commanded_since(level_at):
            return
        await self.send_cli_command(f"VOLUME_DB={volume:.6f}")

    async def _cleanup_failed_start(self) -> None:
        """Release all resources owned by a cliairplay process that failed to start."""
        self._stopping = True
        self._stopped = True
        stdout_reader_task = self._stdout_reader_task
        if stdout_reader_task and not stdout_reader_task.done():
            stdout_reader_task.cancel()
            try:
                await stdout_reader_task
            except asyncio.CancelledError:
                pass
            except Exception as err:  # noqa: BLE001 - cleanup must not abort, the kill below still runs
                self.player.logger.debug("cliairplay stdout reader cleanup failed: %s", err)
        try:
            if self._cli_proc and not self._cli_proc.closed:
                await self._cli_proc.kill()
        finally:
            await self.commands_pipe.remove()
            self._cleanup_complete = True
            self._cli_proc = None

    def _arm_start_answer(self) -> None:
        """Clear the slots the binary answers a START in, so only this one's answer is read."""
        # The ack and the failure are filled by the stderr reader while start()
        # waits, so both slots have to be emptied at the command itself: a
        # rejection left over from the previous START would otherwise be read
        # as this one's answer the moment an ack releases the wait.
        self._started.clear()
        self._start_ack = None
        self._start_error = None

    def _arm_flush_answer(self) -> None:
        """Clear the slots the binary answers a FLUSH in, so only this one's answer is read."""
        self._flushed.clear()
        self._flush_error = None

    def _arm_announce_answer(self) -> None:
        """Clear the slots the binary answers an ANNOUNCE in, so only this one's answer is read."""
        self._announce_started.clear()
        self._announce_done.clear()
        self._announce_ack = None
        self._announce_error = None
        self._announce_done_cancelled = False

    async def _replace_written_audio(
        self, tail_bytes: int, written_bytes: int, anchor_generation: int, timeout: float
    ) -> int | None:
        """
        Have the binary take back a tail of the audio it was written.

        :param tail_bytes: How much audio to take back, counted back from its end.
        :param written_bytes: What the binary had been written when the tail ended.
        :param anchor_generation: The anchor generation the two counts were taken in.
        :param timeout: Seconds to wait for the answer of the binary.
        :return: See :meth:`replace_written_audio`.
        """
        if not self.running or not self.connected:
            return None
        async with self._replace_lock:
            if anchor_generation != self._anchor_generation:
                # A FLUSH emptied the audio the counts are of, and a START anchors what
                # was written since: the binary would take the tail for audio it sent
                # already, and drop as much of the audio written for the new anchor.
                # Checked right before the command is handed to the pipe, which a FLUSH
                # that comes after this then follows.
                return 0
            self._arm_replace_answer()
            if not await self._write_cli_command(
                f"REPLACE_TAIL_BYTES={tail_bytes}\n"
                f"REPLACE_WRITTEN_BYTES={written_bytes}\n"
                "ACTION=REPLACE"
            ):
                return None
            try:
                await asyncio.wait_for(self._replaced.wait(), timeout)
            except TimeoutError:
                return None
            return None if self._replace_error is not None else self._replace_late_bytes

    def _arm_replace_answer(self) -> None:
        """Clear the slots the binary answers a REPLACE in, so only this one's answer is read."""
        self._replaced.clear()
        self._replace_late_bytes = 0
        self._replace_error = None

    async def _write_cli_command(self, command: str) -> bool:
        """Write an interactive command regardless of stream teardown state."""
        if not self._cli_proc or self._cli_proc.closed:
            return False
        if not command.endswith("\n"):
            command += "\n"
        command_delivered = await self.commands_pipe.write(command.encode("utf-8"))
        if command_delivered:
            self.player.last_command_sent = time.time()
            if command.startswith(("VOLUME=", "VOLUME_DB=")):
                # the receiver echoes every level it is handed back over DACP
                self.player.suppress_volume_reports()
        return command_delivered

    def _check_password_preflight(self) -> None:
        """
        Refuse a native AirPlay 2 connect that has nothing to authenticate with.

        A password-protected receiver answers the RTSP setup with a 401 unless the
        binary can present the device password or stored pairing credentials, so
        without either there is no point in spawning the process at all. A player
        in this state is already blocked from playback by ``needs_setup``, leaving
        this as the backstop for a device that only announced its password
        protection after the player was resolved as a playback target.

        :raises PlayerCommandFailed: If the device password is missing.
        """
        target_protocol = self.player.protocol_override or self.player.protocol
        if target_protocol != StreamingProtocol.AIRPLAY2 or not self.player.password_required:
            return
        if self.player.device_password:
            return
        # stored credentials keep the binary's pair-verify leg viable, and its own
        # failure report guides the user when that leg is rejected after all
        if self.player.get_setup_value(CONF_AIRPLAY_CREDENTIALS) or self.player.get_setup_value(
            CONF_RAOP_CREDENTIALS
        ):
            return
        raise self._password_required_error()

    async def _await_stop_ack(self) -> None:
        """Wait until the binary confirmed a STOP or exited, bounded by the stop ack timeout."""
        waiters = [
            asyncio.ensure_future(self._stop_acked.wait()),
            asyncio.ensure_future(self._process_ended.wait()),
        ]
        try:
            await asyncio.wait(
                waiters, timeout=AIRPLAY_STOP_ACK_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def _await_connected(self, timeout: float = 10) -> None:
        """
        Wait for the binary to confirm the device connection.

        :param timeout: Seconds to wait for the confirmation.
        """
        waiters = [
            asyncio.ensure_future(self._connected.wait()),
            asyncio.ensure_future(self._process_ended.wait()),
        ]
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        if self._connected.is_set():
            return
        raise self._connect_failed_error()

    def _connect_failed_error(self) -> Exception:
        """
        Return the error for a connection that was never established.

        A binary that reported why it gave up produces a specific, actionable
        error. Everything else - including an unreported reason - keeps the plain
        timeout the callers already handle.
        """
        error = self._connect_error
        if error and error.http_status == CLI_STATUS_REFUSED:
            return self._connection_refused_error()
        if error and error.code == CLI_ERROR_PAIRING_REFUSED:
            return PlayerCommandFailed(
                f"{self.player.display_name} refused the connection attempt for now. "
                "Try again in a moment.",
                translation_key="pairing_refused",
                translation_owner=self.player.translation_owner,
            )
        if error and error.code == CLI_ERROR_AUTH_REQUIRED:
            return self._password_required_error()
        if error and error.code == CLI_ERROR_AUTH_FAILED:
            return PlayerCommandFailed(
                f"{self.player.display_name} rejected the saved password. "
                "Run the setup for this player to enter it again.",
                translation_key="authentication_failed",
                translation_owner=self.player.translation_owner,
            )
        reason = f": {error.detail}" if error and error.detail else ""
        return TimeoutError(f"cliairplay did not connect to {self.player.display_name}{reason}")

    def _password_required_error(self) -> PlayerCommandFailed:
        """Return the error that points the user at the player's setup flow."""
        return PlayerCommandFailed(
            f"{self.player.display_name} requires a password. "
            "Run the setup for this player to enter it.",
            translation_key="password_required",
        )

    def _connection_refused_error(self) -> PlayerCommandFailed:
        """Return the error for a device that refused the connection or its pairing."""
        return PlayerCommandFailed(
            f"{self.player.display_name} refused the connection. "
            "In the Apple Home app, allow speaker access for anyone on the same network, "
            "or run the setup for this player to pair it again.",
            translation_key="connection_refused",
            translation_owner=self.player.translation_owner,
        )

    def _parse_error_status(self, line: str) -> None:
        """Parse the structured failure the binary reports and route it to its waiter."""
        payload = line.split("[STATUS] error ", 1)[-1]
        code_match = _CLI_ERROR_CODE_RE.search(payload)
        http_match = _CLI_ERROR_HTTP_RE.search(payload)
        detail_match = _CLI_ERROR_DETAIL_RE.search(payload)
        error = CliError(
            code=code_match.group(1) if code_match else "",
            http_status=int(http_match.group(1)) if http_match else 0,
            detail=detail_match.group(1) if detail_match else "",
        )
        self.player.logger.debug(
            "cliairplay reported an error for %s: code=%s http=%s detail=%s",
            self.player.display_name,
            error.code,
            error.http_status,
            error.detail,
        )
        # A rejected transport command leaves the connection alive, so it
        # answers only the ack it failed - never the connect error, which
        # decides how a NEW connection is reported to the user.
        if error.code == CLI_ERROR_START_FAILED:
            self._start_error = error
            self._started.set()
            return
        if error.code == CLI_ERROR_FLUSH_FAILED:
            self._flush_error = error
            self._flushed.set()
            return
        if error.code == CLI_ERROR_ANNOUNCE_FAILED:
            # A rejected arm plays nothing, so both announce waits are answered
            # at once - nothing else will ever answer them.
            self._announce_error = error
            self._announce_started.set()
            self._announce_done.set()
            return
        if error.code == CLI_ERROR_REPLACE_FAILED:
            self._replace_error = error
            self._replaced.set()
            return
        self._connect_error = error
        if (
            error.code in (CLI_ERROR_AUTH_FAILED, CLI_ERROR_AUTH_REQUIRED)
            and error.http_status != CLI_STATUS_REFUSED
        ):
            # The stored password is wrong, or the device demanded one we could
            # not supply (devices can enforce a password without announcing it -
            # e.g. an Apple TV with stale TXT records after the password was
            # enabled). Persist that so the player keeps offering its setup
            # action (across restarts) until a working password is entered,
            # instead of only failing at the next play attempt.
            # A refusal is excluded: the binary reports one as an auth failure
            # because it happens on the pairing leg, but the device turned the
            # handshake away rather than judging a secret, and a player with no
            # password would otherwise be left demanding one forever.
            self.player.set_password_invalid(True)

    def _describes_the_device(self) -> bool:
        """
        Return whether what this stream reports is evidence about the receiver.

        False while the stream is coming up, on its way out, or already replaced
        on the player: a control channel that drops because the session is going
        away says nothing about the device, so reporting it would tell the user
        to go and fix a speaker that is fine.
        """
        return (
            not self.superseded
            and not self._stopping
            and not self._stopped
            and self.player.stream is self
        )

    def _handle_native_control_failure(self) -> None:
        """Warn once that the receiver dropped the native AirPlay 2 control channel."""
        # the compatibility flow reports its lost connection with the same line
        if self._native_control_failure_warned or self._compat_route:
            return
        if not self._describes_the_device():
            # The binary keeps reporting while the failure lasts, so leaving the
            # once-only latch unset here keeps a genuine failure reportable once
            # the stream does own the player.
            return
        self._native_control_failure_warned = True
        # Deliberately no automatic streaming-mode change here: the usual cause
        # is the device dropping off the network, and a persisted mode switch
        # would outlive that dropout and pin the player to a lane it may not
        # even accept. The streaming mode stays whatever the user configured.
        self.player.logger.warning(
            "%s stopped answering native AirPlay 2 control keepalives; the stream has "
            "ended. If this happens repeatedly, check the network connection to the "
            "device, or pin one of the offered streaming modes in the player's "
            "advanced settings.",
            self.player.display_name,
        )

    def _parse_anchor_corrected(self, line: str) -> None:
        """
        Parse a post-commit [STATUS] anchor_corrected line and re-base the position.

        The binary emits this at most once per START, when a receiver clock
        exchange that only resumed after the START ack finds the committed
        instant infeasible: it moves the anchor forward and advances the queued
        content by the same amount (``content_cut_ms``), so the member still
        lands on the group timeline — only the reported media position shifts.
        That amount is what the correction ASKED for; :meth:`_parse_content_cut`
        reconciles it with what the cut managed to take.

        :param line: The status line, e.g. ``[STATUS] anchor_corrected
            requested_unix_ms=1750000000000 from_unix_ms=1750000000400
            at_unix_ms=1750000000900 content_cut_ms=500``.
        """
        try:
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            requested_unix_ms = int(fields.get("requested_unix_ms", 0))
            from_unix_ms = int(fields.get("from_unix_ms", 0))
            at_unix_ms = int(fields.get("at_unix_ms", 0))
            content_cut_ms = int(fields.get("content_cut_ms", 0))
        except ValueError, IndexError:
            # Malformed line: drop it rather than react to bogus numbers.
            return
        # The binary's elapsed counts only the retained content, so the
        # position base moves by the cut to keep reported progress exact.
        self._start_position += content_cut_ms / 1000
        # Track the cut owed the same way the base above tracks it: both
        # accumulate over an anchor and both are zeroed at every anchor
        # boundary. Overwriting here would settle only the newest correction
        # against a base that carries all of them.
        self._pending_content_cut_ms += content_cut_ms
        # Routine for a join start: the low join headroom defers to this
        # correction, which lands the anchor at exact receiver readiness. A
        # post-commit correction on any other START stays loud.
        self.player.logger.log(
            logging.INFO if self._start_was_join else logging.WARNING,
            "AirPlay anchor for %s corrected %+d ms after commit "
            "(requested %d, at %d, content advanced %d ms to stay in sync)",
            self.player.display_name,
            at_unix_ms - from_unix_ms,
            requested_unix_ms,
            at_unix_ms,
            content_cut_ms,
        )

    def _parse_content_cut(self, line: str) -> None:
        """
        Settle a corrected anchor's content cut against the cut it asked for.

        ``anchor_corrected`` reports the cut arithmetic on two instants demands,
        which :meth:`_parse_anchor_corrected` folds into the position base right
        away. This line reports what the cut actually took once the last byte is
        discarded, and the two disagree when the cut ended short — the input ran
        out inside it, or a teardown settled it. Every ms it fell short is a ms
        the reported position stays over-advanced by for the rest of the anchor,
        so the base is corrected back and the shortfall reported.

        :param line: The status line, e.g. ``[STATUS] content_cut
            requested_ms=500 cut_ms=180 cut_bytes=31752 drain_ms=210``.
        """
        try:
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            cut_ms = int(fields["cut_ms"])
            requested_ms = int(fields.get("requested_ms", 0))
            cut_bytes = int(fields.get("cut_bytes", 0))
            drain_ms = int(fields.get("drain_ms", 0))
        except KeyError, ValueError, IndexError:
            # Malformed line: drop it rather than react to bogus numbers.
            return
        applied_ms = self._pending_content_cut_ms
        self._pending_content_cut_ms = 0
        if not applied_ms:
            # The cut settled against an anchor whose base this stream no longer
            # reports on (a START or a join re-base landed in between), so there
            # is nothing of it left to correct.
            self.player.logger.debug(
                "AirPlay content cut on %s settled after the anchor it belonged to "
                "(requested %d ms, cut %d ms)",
                self.player.display_name,
                requested_ms,
                cut_ms,
            )
            return
        # A cut can miss the amount it was asked for in either direction, and
        # both leave the base wrong by the difference, so the magnitude decides
        # whether it settled cleanly. Re-basing by the signed difference then
        # corrects either one; only the report differs.
        shortfall_ms = applied_ms - cut_ms
        if abs(shortfall_ms) < AIRPLAY_CONTENT_CUT_TOLERANCE_MS:
            self.player.logger.debug(
                "AirPlay content cut on %s took the full %d ms (%d bytes in %d ms)",
                self.player.display_name,
                cut_ms,
                cut_bytes,
                drain_ms,
            )
            return
        self._start_position -= shortfall_ms / 1000
        if shortfall_ms > 0:
            self.player.logger.warning(
                "AirPlay content cut on %s fell %d ms short: the corrected anchor asked "
                "for %d ms and the cut took %d ms (%d bytes in %d ms). Reported position "
                "re-based by -%d ms; playback is that much ahead of the group timeline.",
                self.player.display_name,
                shortfall_ms,
                applied_ms,
                cut_ms,
                cut_bytes,
                drain_ms,
                shortfall_ms,
            )
            return
        overcut_ms = -shortfall_ms
        self.player.logger.warning(
            "AirPlay content cut on %s overran by %d ms: the corrected anchor asked "
            "for %d ms and the cut took %d ms (%d bytes in %d ms). Reported position "
            "was under-advanced by that much and is re-based by +%d ms.",
            self.player.display_name,
            overcut_ms,
            applied_ms,
            cut_ms,
            cut_bytes,
            drain_ms,
            overcut_ms,
        )

    def _parse_clock_ready(self, line: str) -> None:
        """
        Parse a [STATUS] clock_ready line into the receiver's readiness projection.

        A ``stalled`` state means the receiver never answered our clock and will
        render silence, which is warned about once per stream session. On a late
        join it also takes the joiner out of its session.

        :param line: The status line, e.g. ``[STATUS] clock_ready mode=ptp
            state=probing streak_ms=0 exchanges=1 ready_in_ms=2300
            ready_at_unix_ms=1750000002300``.
        """
        try:
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            mode = fields.get("mode", "")
            state = fields.get("state", "")
            ready_at_unix_ms = int(fields.get("ready_at_unix_ms", 0))
        except ValueError, IndexError:
            # Malformed line: drop it rather than react to bogus numbers.
            return
        if state == "cold" and mode != "ntp":
            # No probe seen yet, so the line carries no projection; the binary
            # keeps reporting until one exists.
            return
        stalled = state == "stalled" and mode != "ntp"
        # A superseded stream is judging a receiver a newer session has already
        # taken over: neither its verdict nor its advice describes what the user
        # is hearing. The clock-ready wait below is still resolved, so its own
        # start path is not left hanging on evidence that will not arrive.
        if stalled and not self._clock_stall_warned and self._describes_the_device():
            # The receiver is not slaving to our clock at all, so it renders
            # silence while everything else about the session looks healthy.
            # Deliberately no automatic streaming-mode change: the streaming
            # mode setting stays under the user's control.
            self._clock_stall_warned = True
            self.player.ptp_clock_stalled_mode = self.player.streaming_mode
            self.player.logger.warning(
                "%s has not answered the server's PTP clock (%s clock exchange(s), "
                "probe streak %s ms), so it will not play any audio. Check that UDP "
                "319/320 traffic can flow between the speaker and the server, or "
                "pin one of the offered streaming modes in the player's advanced "
                "settings.",
                self.player.display_name,
                fields.get("exchanges", "?"),
                fields.get("streak_ms", "?"),
            )
        if stalled and self._start_was_join and self.session and self._describes_the_device():
            # The binary reaches its stall verdict seconds after the join is in
            # place, so the session is told here rather than at the join.
            self.mass.create_task(self.session.remove_stalled_joiner(self.player))
        # NTP timing has no receiver clock to wait for, and a state without a
        # projection resolves the wait with nothing so a caller falls back
        # instead of blocking on evidence that will not arrive. A stalled clock
        # is one of those states however the line is numbered — but the caller
        # has to be able to tell the three apart, so each carries its own
        # readiness rather than a bare missing instant.
        if mode == "ntp":
            self._clock_readiness = ClockReadiness.NOT_APPLICABLE
            # Buffered needs PTP timing, so the binary streams realtime instead.
            self.buffered_route = False
        elif stalled:
            self._clock_readiness = ClockReadiness.STALLED
        else:
            self._clock_readiness = ClockReadiness.PROJECTED
            if self._describes_the_device():
                self.player.ptp_clock_stalled_mode = None
        self._clock_ready_at_unix_ms = (
            ready_at_unix_ms if self._clock_readiness is ClockReadiness.PROJECTED else 0
        )
        self._clock_ready.set()
        self.player.logger.debug(
            "cliairplay reports the clock for %s as %s (mode=%s, readiness=%s, usable at %d)",
            self.player.display_name,
            state,
            mode,
            self._clock_readiness,
            self._clock_ready_at_unix_ms,
        )

    def _parse_clock_verified(self, line: str) -> None:
        """Debug-log a [STATUS] clock_verified line; no correction means no server action."""
        try:
            margin_ms = int(line.split("margin_ms=")[1])
        except ValueError, IndexError:
            return
        self.player.logger.debug(
            "cliairplay clock verified for %s (margin %d ms)",
            self.player.display_name,
            margin_ms,
        )

    async def _leave_group(self, leader: Player, player_id: str) -> None:
        """
        Take a player out of the group it plays in, on the server's own behalf.

        :param leader: The player that leads the group.
        :param player_id: Id of the player that leaves, which can be the leader itself.
        """
        players = self.mass.players
        player = players.get_player(player_id)
        if self._receiver_closed and player and player.active_group:
            # the other sender takes it out of its group player, as a user does
            async with players.get_group_and_player_lock(player_id):
                # unless a command that came first restarted the stream
                if self.player.stream is self:
                    await players.cmd_ungroup(player_id)
            return
        if leader.player_id != player_id:
            async with players.get_player_lock(leader.player_id, PlayerLockPurpose.PLAYBACK):
                await players._handle_set_members(leader, player_ids_to_remove=[player_id])
            return
        async with players.get_group_and_player_lock(player_id):
            owner = self.player.owner or self.player
            if self.player.stream is not self or not owner.group_members:
                # a command that came first restarted the stream or took the leadership away
                return
            if self._receiver_closed:
                # another sender took the receiver: it leaves its group instead of staying a member
                await players._handle_set_members(leader, player_ids_to_remove=[player_id])
            else:
                await players.handle_session_leader_loss(leader, owner)


def _artwork_identity(image_url: str) -> str:
    """
    Return a URL-form independent identity for a cover-art URL.

    :param image_url: The cover-art URL as carried on the player media.
    """
    # An imageproxy URL embeds a server base URL (webserver or stream server,
    # depending on who built the PlayerMedia) plus size/format parameters, but
    # the opaque image id in its path alone identifies the underlying image.
    # Any other URL is its own identity.
    return _extract_imageproxy_id(image_url) or image_url


def _status_int(fields: Mapping[str, str], key: str, base: int = 10) -> int:
    """
    Return one integer field of a [STATUS] line, or 0 when it is unusable.

    Status lines are read field by field so a value the binary could not format
    - or one an older build does not emit at all - does not take the rest of the
    line down with it. Every field read this way means "unreported" at 0.

    :param fields: The parsed key=value pairs of the status line.
    :param key: The field to read.
    :param base: The number base the field is written in.
    """
    try:
        return int(fields[key], base)
    except KeyError, ValueError:
        return 0
