"""
Spotify Soloist playback backend for the Spotify music provider.

Plays every queue item as its own run of ``soloist``, Spotify's official
headless client, in its single-track mode. A run renders into a private
PulseAudio capture sink whose FIFO is read back slightly above realtime pace
and handed to Music Assistant as the item's stream; the run ends with its item.

SECURITY NOTE: the daemon takes the user's personal API key on its command
line; nothing in this module may ever log the process argv.

Shared infrastructure (binary manager, WebSocket client, audio prefs, pulse
capture) is owned by the Spotify Connect provider / core helpers and reused here.
"""

from __future__ import annotations

import array
import asyncio
import fcntl
import os
import shutil
import termios
from collections import deque
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, NoReturn

from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import AudioError, LoginFailed, MusicAssistantError
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION,
)
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.process import AsyncProcess
from music_assistant.helpers.pulse_capture import (
    CAPTURE_CHANNELS,
    CAPTURE_SAMPLE_RATE,
    PipeSink,
    get_pulse_capture_server,
)
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from music_assistant.providers.spotify.constants import (
    CONF_AUDIO_QUALITY,
    CONF_SOLOIST_API_KEY,
    CONF_SOLOIST_CONSENT,
    CONF_SOLOIST_SESSION_DIR,
    SOLOIST_DATA_DIR_NAME,
    SOLOIST_DEVICE_NAME,
)
from music_assistant.providers.spotify.helpers import (
    forget_soloist_session,
    soloist_session_present,
)
from music_assistant.providers.spotify_connect.base import (
    AUDIO_QUALITY_LOSSLESS,
    spotify_source_audio_format,
)
from music_assistant.providers.spotify_connect.soloist import (
    SoloistBinaryManager,
    SoloistClient,
    SoloistError,
    write_audio_prefs,
)
from music_assistant.providers.spotify_connect.soloist.runtime import (
    DATA_DIR_BUSY_MARKER,
    EXIT_CODE_BUILD_EXPIRED,
    INTEGRATOR_ARGS,
    KNOWN_ENGINE_MESSAGES,
    LOGIN_FAILED_MARKER,
    NO_STORED_LOGIN_MARKER,
    UNPAIRED_MARKER,
    WS_ADDR_FILE,
    WS_PORT_FILE,
    SoloistAuthState,
    SoloistDeviceChanged,
    SoloistPlaybackState,
    SoloistPositionSync,
    SoloistTrackChanged,
    SoloistVolumeChanged,
)

from .base import SpotifyPlaybackBackend, StreamSupersededError

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator

    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.helpers.json import SerializableType
    from music_assistant.helpers.pulse_capture import PulseCaptureServer
    from music_assistant.providers.spotify.provider import SpotifyProvider
    from music_assistant.providers.spotify_connect.soloist.runtime import (
        SoloistEntity,
        SoloistEvent,
    )

# The capture sink delivers fixed s32le/44.1kHz/2ch PCM. Soloist decodes
# internally and never exposes the source codec or bit depth (lossless up to
# 24-bit fits the 32-bit container losslessly), so this is what is handed over
# whatever the tier; what the user is shown comes from source_audio_format.
_FRAME_BYTES: Final[int] = 4 * CAPTURE_CHANNELS
_BYTES_PER_SECOND: Final[int] = CAPTURE_SAMPLE_RATE * _FRAME_BYTES
_SILENT_FRAME: Final[bytes] = bytes(_FRAME_BYTES)

# Bounded soloist playback cache (docs: 0 = unlimited, otherwise at least 100 MB).
_CACHE_SIZE_MB: Final[int] = 512

# The reader clocks the pipe sink, and thus how fast Spotify must deliver.
# Both values are the result of live listening tests against the measured
# delivery envelope (1.1x sustained is clean even on a cold cache, 1.2x+
# starves mid-track):
# - the sustained 1.1x banks a downstream cushion (~6s per minute) that
#   absorbs the source-less gap at the next track boundary; at exactly 1.0x
#   every boundary gap reaches the player, where timeline-synced outputs
#   drop the late audio instead of delaying it.
# - the burst must stay SMALL: during the burst window the read is unpaced,
#   and demanding audio faster than the warming fetch pipeline can deliver
#   destabilizes it — large bursts audibly worsened track starts.
_PACE_RATE: Final[float] = 1.1
_PACE_BURST_S: Final[float] = 1.0

_READ_CHUNK_SIZE: Final[int] = 32768
# one wait slice on the FIFO read; state (process exit, errors) is checked between slices
_READ_SLICE_S: Final[float] = 1.0
# soloist delivers nothing while it rebuffers; give recovery some room
_STALL_TIMEOUT_S: Final[float] = 30.0
# waiting for the daemon's WS endpoint, events and the requested item to appear
_STARTUP_TIMEOUT_S: Final[float] = 30.0
# how often to check whether the events task has the WebSocket up yet
_CONNECT_POLL_S: Final[float] = 0.05
# how often to look for the endpoint the daemon publishes right after its spawn
_ENDPOINT_POLL_S: Final[float] = 0.02
_SEEK_CONFIRM_TIMEOUT_S: Final[float] = 15.0
# a seek is re-sent at this interval until a position anchor confirms it
_SEEK_RETRY_INTERVAL_S: Final[float] = 0.5
# how close to its target a position report has to come to confirm a seek
_SEEK_CONFIRM_GRACE_MS: Final[int] = 3000
# an engine playing no further than this into its item started at its beginning
_ITEM_START_GRACE_MS: Final[int] = 1000
# How long an engine on its item is given to report where it plays. The audio meanwhile
# has to fit the cushion (_RUN_CUSHION_S).
_START_POSITION_TIMEOUT_S: Final[float] = 5.0
# how long the capture is given to run empty before a seek
_DRAIN_TIMEOUT_S: Final[float] = 5.0
# a capture FIFO this long without new audio has drained
_DRAIN_QUIET_S: Final[float] = 0.05
# Infrastructure silence precedes the item's first decoded sample; trim at
# most this much, once per stream. Kept small on purpose: the trim cannot tell
# capture pre-roll from a genuinely digitally-silent intro, so the budget bounds
# what an intro can lose while still covering the measured pre-roll (~140 ms).
_MAX_LEAD_TRIM_S: Final[float] = 0.5
# below this much audio an item rendered nothing: the engine either refused it
# (clean exit) or never got going, and anything above it played and was cut short
_REFUSED_DELIVERY_MS: Final[int] = 1000
# The elastic cushion between the paced FIFO reader and the consumer. A full
# cushion suspends the capture sink, which pauses the engine: the FIFO itself
# holds well under a second, so the reader must keep draining it whenever the
# consumer (the item's buffer, at its memory-tiered capacity) stops taking audio.
_RUN_CUSHION_S: Final[float] = 10.0
# A pause from the Spotify app or Web API stops the queue once it has lasted this
# long: the app may take it straight back.
_EXTERNAL_PAUSE_GRACE_S: Final[float] = 2.0
# How long a run whose stream ended mid-item keeps the engine for a seek or
# restart of that item, which then needs no new run (and no new sign-in).
_SEEK_GRACE_S: Final[float] = 2.0
# An engine that owed its item audio for this long when the item's stream let go of it
# is not kept for a seek: it may never send any again.
_STUCK_ENGINE_S: Final[float] = 5.0
# The engine reports that it is loading in its item's last seconds too (measured
# about 2 s before the end), while the rest of the item still renders. This close
# to its end the capture is the item's own audio, silence included.
_TAIL_ZONE_S: Final[float] = 5.0
# The engine exits before the capture has read the last of a silent ending: at
# most this much silence is added to bring such an item to its exact length.
_MAX_END_PAD_S: Final[float] = 1.0
# the engine gives an item's length in whole milliseconds
_BYTES_PER_MS: Final[float] = _BYTES_PER_SECOND / 1000
# Between two items of a queue no run is up for about a second. For this long
# after a run that played, the account still counts as Music Assistant's.
_ACCOUNT_HELD_GRACE_S: Final[float] = 10.0
# However a single-track run ends, the Spotify apps list every device as unavailable after
# it. An ordinary engine run that takes the account over and lets it go clears that. It
# starts this long after the last run, so it stays out of the way between two items.
_ACCOUNT_RELEASE_DELAY_S: Final[float] = 5.0
# how long Spotify is given to take in each step of that release
_ACCOUNT_RELEASE_STEP_S: Final[float] = 1.0
# how long the log reader is given to catch up on a daemon's parting words
_LOG_DRAIN_TIMEOUT_S: Final[float] = 2.0
# A run that ends without audio this long after its spawn was not just stopped early:
# the engine normally sounds within a second, and the queue waits at least 15 s for it.
_SLOW_START_S: Final[float] = 10.0
# how many finished runs the diagnostics describe
_DIAGNOSTICS_RUNS: Final[int] = 5


class SoloistSessionBusyError(ProviderStreamLimitError):
    """
    Raised when the one Soloist run is delivering a different item.

    A ProviderStreamLimitError so a speculative prepare gives up softly and the
    item is not marked unplayable, but with a message of its own: "already
    playing something else" says more than the slot-budget phrasing.
    """

    def __init__(self, provider: MusicProvider) -> None:
        """
        Initialize the error.

        :param provider: The provider whose session is busy.
        """
        # deliberately skips ProviderStreamLimitError.__init__, whose whole job is
        # to phrase the message in terms of that source-stream budget
        MusicAssistantError.__init__(
            self,
            f"{provider.name} is already playing something else",
            translation_key="soloist_session_busy",
            translation_owner="provider.spotify",
            translation_args=[provider.name],
        )
        self.provider_instance = provider.instance_id
        self.limit = 1


class SoloistBackend(SpotifyPlaybackBackend):
    """
    Fetches Spotify audio with one ``soloist --single-track`` engine run per item.

    Requires a stored paired session in the per-instance data directory
    (provisioned by the setup flow via ``soloist --pair``).
    """

    _server: PulseCaptureServer | None = None
    _binary: Path | None = None
    _run: _SingleTrackRun | None = None
    # until when the account counts as Music Assistant's after its last run
    _account_held_until: float = 0.0
    # a run played on the account, which was not released to the Spotify apps since
    _account_unreleased: bool = False
    _account_release: asyncio.Task[None] | None = None

    def __init__(self, provider: SpotifyProvider) -> None:
        """
        Initialize the backend.

        :param provider: The owning Spotify provider instance.
        """
        super().__init__(provider)
        # Guards every write of _run AND every run teardown.
        # The engine allows one daemon per data directory, so a replacement can
        # only be spawned once the previous one is gone — holding this across
        # the teardown is what sequences that.
        self._run_lock = asyncio.Lock()
        # how the last runs went, oldest first
        self._finished_runs: deque[dict[str, SerializableType]] = deque(maxlen=_DIAGNOSTICS_RUNS)

    def source_audio_format(self, media_type: MediaType) -> AudioFormat:
        """
        Return the format Spotify is asked to stream for this item.

        The engine decodes internally and never reports what it fetched, so this
        is the configured ceiling rather than a measurement — the same thing the
        Spotify apps show. Only music is served losslessly; spoken content is
        Ogg Vorbis whatever the setting says.

        :param media_type: What is being streamed.
        """
        quality = self._audio_quality
        return spotify_source_audio_format(
            quality,
            lossless=media_type == MediaType.TRACK and quality == AUDIO_QUALITY_LOSSLESS,
        )

    @property
    def handoff_audio_format(self) -> AudioFormat:
        """Return the PCM the capture sink actually delivers."""
        return AudioFormat(
            content_type=ContentType.PCM_S32LE,
            codec_type=ContentType.PCM_S32LE,
            sample_rate=CAPTURE_SAMPLE_RATE,
            bit_depth=32,
            channels=CAPTURE_CHANNELS,
        )

    @property
    def is_realtime(self) -> bool:
        """Soloist delivers at playback pace (~1.1x ceiling): no read-ahead."""
        return True

    @property
    def holds_account(self) -> bool:
        """Return whether Music Assistant is the device this account plays on, or was a moment ago."""
        run = self._run
        if run is not None and not run.stopped:
            return True
        return asyncio.get_running_loop().time() < self._account_held_until

    def session_normalizes(self, streamdetails: StreamDetails) -> bool | None:
        """
        Return whether the run serving this item is normalizing.

        None when no run serves the item, or the one serving it gives the item
        up to a fresh run, in which case the configuration is the only thing to
        go on.

        :param streamdetails: Stream details of the item being asked about.
        """
        run = self._run_for(streamdetails)
        return run.engine_normalizes if run is not None else None

    async def setup(self) -> None:
        """
        Validate the binary and paired session, and start the capture server.

        :raises LoginFailed: When the API key or paired session is missing, which
            requires the user to re-run the setup flow.
        """
        if not self._api_key:
            raise LoginFailed(
                "Spotify Soloist API key missing",
                translation_key="soloist_pairing_required",
                translation_owner="provider.spotify",
            )
        # setup errors (unsupported platform, missing consent, download failure,
        # expired build) propagate so the provider load fails with a clear error
        manager = SoloistBinaryManager(self.mass)
        self._binary = await manager.ensure_fresh(self._consent)
        await self._adopt_paired_session()
        if not await asyncio.to_thread(self._has_stored_session):
            raise LoginFailed(
                "Spotify Soloist is not paired with a Spotify account",
                translation_key="soloist_pairing_required",
                translation_owner="provider.spotify",
            )
        await asyncio.to_thread(self._cache_dir.mkdir, parents=True, exist_ok=True)
        self._server = await get_pulse_capture_server(self.mass).acquire()

    async def unload(self) -> None:
        """Stop the run and release the capture server."""
        async with self._run_lock:
            await self._stop_account_release()
            if (run := self._run) is not None:
                # dropped only once the teardown finished, so a cancellation
                # part-way leaves a later stop() something to clean up
                await run.stop()
                self._run = None
        if (server := self._server) is not None:
            self._server = None
            await server.release()

    async def stream_spotify_uri(
        self,
        spotify_uri: str,
        seek_position: int = 0,
        *,
        streamdetails: StreamDetails | None = None,
        continuation: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Yield the PCM audio for one Spotify URI from its own single-track run.

        :param spotify_uri: Canonical Spotify URI (``spotify:track:<id>`` or
            ``spotify:episode:<id>``).
        :param seek_position: Position in seconds to start from.
        :param streamdetails: The StreamDetails this audio is requested for.
        :param continuation: Whether this URI continues an item stream already
            under way (a later chapter of an audiobook).
        """
        if self._server is None or self._binary is None:
            raise AudioError("Spotify Soloist backend is not started")
        run = await self._acquire_run(
            spotify_uri, seek_position, streamdetails, continuation=continuation
        )
        try:
            async for chunk in run.stream():
                yield chunk
        finally:
            # Awaited, so the run is gone before the next item asks for one. Shielded,
            # so the release survives a second cancel of the consumer (two aborts of
            # one item land close together), which would otherwise leave the run held
            # and every other item refused as busy.
            await asyncio.shield(self.mass.create_task(self.release_run(run)))

    async def release_run(self, run: _SingleTrackRun) -> None:
        """
        End a stream's hold on its run, which stops unless it stays for a seek of its item.

        :param run: The run whose stream ended.
        """
        async with self._run_lock:
            if not run.release():
                await self._end_run(run)

    async def discard_run(self, run: _SingleTrackRun, *, unless_taken: bool = False) -> None:
        """
        Stop a run for good, dropping it if it is still the current one.

        The teardown happens under the run lock, not after it: the engine
        refuses to start while another daemon still holds its data directory, so
        a replacement must not be spawned until this one is gone.

        :param run: The run to tear down.
        :param unless_taken: Keep the run when a stream took it up in the meantime.
        """
        async with self._run_lock:
            if unless_taken and not run.held:
                return
            await self._end_run(run)

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostic details about the backend (never any secret)."""
        run = self._run
        return {
            "soloist": SoloistBinaryManager(self.mass).diagnostics(),
            "paired": await asyncio.to_thread(self._has_stored_session),
            "session_active": run is not None,
            **({"current_item": run.spotify_uri} if run is not None else {}),
            "recent_runs": list(self._finished_runs),
        }

    async def _acquire_run(
        self,
        spotify_uri: str,
        seek_position: int,
        streamdetails: StreamDetails | None,
        *,
        continuation: bool,
    ) -> _SingleTrackRun:
        """Get this item served: by the run kept for a seek of it, or by a fresh one."""
        # The engine allows one daemon per data directory (and Spotify one stream per
        # account), so a run still serving another stream is reported as capacity: a
        # speculative prepare gives up softly and the real request, made once that stream
        # has been released, gets the slot. A continuation that finds a run for its item
        # already started by the stream that replaced it raises StreamSupersededError.
        media_key = streamdetails.uri if streamdetails is not None else None
        seek_ms = seek_position * 1000
        waited = False
        while True:
            async with self._run_lock:
                if (run := self._run) is not None and (
                    # a run whose teardown was cut short serves nobody anymore
                    run.stopped
                    # a run kept for a seek of its item makes way for any other request
                    or (run.held and not run.can_seek_for(spotify_uri, streamdetails))
                ):
                    await self._end_run(run)
                    run = None
                if run is None:
                    return await self._start_run(spotify_uri, seek_ms, streamdetails)
                if run.held:
                    assert streamdetails is not None
                    try:
                        await run.seek_to(seek_ms, streamdetails)
                    except AudioError as err:
                        # the engine would not go there: a fresh run serves the item
                        self.logger.debug("Spotify Soloist session could not seek: %s", err)
                        await self._end_run(run)
                        continue
                    except asyncio.CancelledError:
                        # cut short half-way: no stream takes the run anymore
                        self.mass.create_task(self.discard_run(run))
                        raise
                    return run
                if run.media_key != media_key or media_key is None:
                    raise SoloistSessionBusyError(self.provider)
                if continuation and run.spotify_uri != spotify_uri:
                    # this stream was replaced (a seek of the same item started a
                    # fresh run) before it could continue into its next chapter -
                    # a run it must not take back
                    raise StreamSupersededError(f"The stream of {spotify_uri} was replaced")
            if waited:
                raise SoloistSessionBusyError(self.provider)
            # Same item, run still held by a stream. A seek or restart races the
            # release of the stream it replaces, so give that release a moment -
            # but never steal a run: a second queue occurrence of the same track
            # asks with these same details, and taking over its playing twin
            # would cut it mid-track.
            waited = True
            await self._wait_run_released(run)

    async def _start_run(
        self, spotify_uri: str, seek_ms: int, streamdetails: StreamDetails | None
    ) -> _SingleTrackRun:
        """Spawn a fresh engine run for the given item (called with the run lock held)."""
        # cheap thanks to the shared verify cache; swaps in a fresh build
        # when the installed one is nearing its 90-day expiry
        try:
            self._binary = await SoloistBinaryManager(self.mass).ensure_fresh(self._consent)
        except SoloistError as err:
            raise AudioError(f"Spotify Soloist binary unavailable: {err}") from err
        # its engine holds the data directory too
        await self._stop_account_release()
        fresh = _SingleTrackRun(self, spotify_uri, seek_ms, streamdetails)
        try:
            await fresh.start()
        except BaseException as err:
            await fresh.stop(start_error=err)
            self._plan_account_release(fresh)
            raise
        self._run = fresh
        return fresh

    async def _end_run(self, run: _SingleTrackRun) -> None:
        """Tear a run down and drop it if it is still the current one (run lock held)."""
        await run.stop()
        if self._run is run:
            self._run = None
            # not for a run that ended before: its successor may be playing
            self._plan_account_release(run)
        if run.played and not run.lost_account:
            self._account_held_until = asyncio.get_running_loop().time() + _ACCOUNT_HELD_GRACE_S

    def _plan_account_release(self, ended_run: _SingleTrackRun) -> None:
        """Have the account released to the Spotify apps unless a new run starts soon."""
        if ended_run.lost_account:
            # playing on another device clears what the run left behind as well
            self._account_unreleased = False
        elif ended_run.played:
            self._account_unreleased = True
        if self._account_unreleased:
            self._account_release = self.mass.create_task(self._release_account())

    async def _stop_account_release(self) -> None:
        """Call off a planned release, or end the one under way."""
        if (release := self._account_release) is None:
            return
        release.cancel()
        # waited for rather than awaited, so a cancel of the caller is not mistaken for its end
        await asyncio.wait([release])
        self._account_release = None

    async def _release_account(self) -> None:
        """Make the account's devices available in the Spotify apps again."""
        await asyncio.sleep(_ACCOUNT_RELEASE_DELAY_S)
        try:
            async with asyncio.timeout(_STARTUP_TIMEOUT_S):
                await self._run_account_release()
        except Exception as err:  # noqa: BLE001 - see the comment below
            # nothing that plays depends on it, and the next run that ends plans a new one
            self.logger.debug("Could not release the Spotify account: %r", err)
        self._account_unreleased = False

    async def _run_account_release(self) -> None:
        """Have an ordinary engine run take the account over and let it go, playing nothing."""
        server = self._server
        assert server is not None
        await asyncio.to_thread(partial(self._prepare_data_dir, normalize=False))
        # a sink of its own keeps the engine off the one another provider captures
        sink = await PipeSink.create(server, self._sink_prefix)
        try:
            async with AsyncProcess(
                self._session_args(),
                # the engine's output may echo its argv, which carries the API key
                stdout=asyncio.subprocess.DEVNULL,
                name=f"soloist[{self.provider.name}]",
                env=server.child_env(sink.sink_name),
            ):
                await self._take_over_and_let_go()
        finally:
            await sink.unload()

    async def _take_over_and_let_go(self) -> None:
        """Make the running engine the account's device for a moment, if no other device is."""
        client = SoloistClient(self.mass, self._data_dir, self.logger)
        signed_in = asyncio.Event()
        active = asyncio.Event()

        async def _handle_event(event: SoloistEvent) -> None:
            if isinstance(event.data, SoloistAuthState):
                if event.data.logged_in:
                    signed_in.set()
                if event.data.is_active:
                    active.set()

        async def _listen() -> None:
            # fails until the engine has published its endpoint and accepts connections
            while True:
                with suppress(Exception):
                    await client.listen_events(_handle_event)
                await asyncio.sleep(_CONNECT_POLL_S)

        listener = asyncio.create_task(_listen())
        try:
            await signed_in.wait()
            if not await self.provider.account_is_idle():
                self.logger.debug("The Spotify account may be in use, so it is left alone")
                return
            await client.activate(await_result=True)
            # the engine does not announce that it took over, so it is asked
            while not active.is_set():
                await client.get_auth_state()
                await asyncio.sleep(_ACCOUNT_RELEASE_STEP_S)
            await client.pause(await_result=True)
            await asyncio.sleep(_ACCOUNT_RELEASE_STEP_S)
            await client.deactivate(await_result=True)
            await asyncio.sleep(_ACCOUNT_RELEASE_STEP_S)
            self.logger.debug("Released the Spotify account to the Spotify apps")
        finally:
            await _cancel_and_join([listener])

    async def _wait_run_released(self, run: _SingleTrackRun, timeout: float = 2.0) -> None:
        """Wait briefly for the stream holding the given run to release it."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._run is run and not run.held and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)

    @property
    def _api_key(self) -> str:
        """Return the stored Soloist API key."""
        return str(self.provider.get_setup_value(CONF_SOLOIST_API_KEY) or "")

    @property
    def _audio_quality(self) -> str:
        """
        Return the configured streaming quality ceiling.

        Stated rather than left to the engine's own default, which would
        otherwise decide it silently. Spotify serves the best the account is
        entitled to below the ceiling.
        """
        return str(self.provider.config.get_value(CONF_AUDIO_QUALITY) or AUDIO_QUALITY_LOSSLESS)

    @property
    def _consent(self) -> bool:
        """Return whether the user consented to downloading the binary."""
        return bool(self.provider.get_setup_value(CONF_SOLOIST_CONSENT))

    @property
    def _data_dir(self) -> Path:
        """Return the per-instance soloist data directory (paired session)."""
        return (
            Path(self.mass.storage_path)
            / "spotify"
            / self.provider.instance_id
            / SOLOIST_DATA_DIR_NAME
        )

    @property
    def _cache_dir(self) -> Path:
        """Return the per-instance soloist playback cache directory."""
        return Path(self.mass.cache_path) / self.provider.instance_id / "soloist-cache"

    @property
    def _sink_prefix(self) -> str:
        """Return the capture sink name prefix (PA-safe form of the instance id)."""
        return "".join(
            ch if ch.isalnum() or ch in "_.-" else "_" for ch in self.provider.instance_id
        )

    def _run_for(self, streamdetails: StreamDetails) -> _SingleTrackRun | None:
        """
        Return the run serving this very item, unless it gives the item up to a fresh run.

        :param streamdetails: Stream details of the item being asked about.
        """
        run = self._run
        if (
            run is None
            or run.media_key != streamdetails.uri
            # a seek or restart of the item moves on to a fresh run then
            or not run.suits_queue(streamdetails.queue_id)
        ):
            return None
        return run

    async def _adopt_paired_session(self) -> None:
        """Adopt a session paired by the setup flow into the per-instance data dir."""
        pending = str(self.provider.get_setup_value(CONF_SOLOIST_SESSION_DIR) or "")
        if not pending:
            return
        await asyncio.to_thread(self._copy_paired_session, pending)
        # config writes schedule tasks and must therefore run on the event loop
        self.provider._update_setup_data(CONF_SOLOIST_SESSION_DIR, None)

    def _copy_paired_session(self, pending: str) -> None:
        """
        Copy the paired session files into the canonical data dir (blocking).

        A copy (not a move) so the flow-private source survives a failed
        provider load: the setup flow can then retry its finish step and adopt
        the same pairing again. The source is removed when the flow ends.
        """
        source = Path(self.mass.storage_path) / pending
        canonical = self._data_dir
        if source.is_dir() and source != canonical:
            # stage first: a failed copy must never leave the canonical dir
            # half-written or destroy the currently working session
            staging = canonical.with_name(canonical.name + ".new")
            shutil.rmtree(staging, ignore_errors=True)
            canonical.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, staging)
            staging.chmod(0o700)
            if canonical.exists():
                shutil.rmtree(canonical)
            staging.replace(canonical)

    def _has_stored_session(self) -> bool:
        """Return whether the data dir holds a stored (paired) session (blocking)."""
        return soloist_session_present(self._data_dir)

    def _prepare_data_dir(self, *, normalize: bool) -> None:
        """
        Prepare the data dir for a fresh session spawn (blocking).

        :param normalize: Whether the engine should normalize loudness itself.
        """
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir.chmod(0o700)
        # endpoint files from a previous run would point the client at a dead port
        for endpoint_file in (WS_ADDR_FILE, WS_PORT_FILE):
            (self._data_dir / endpoint_file).unlink(missing_ok=True)
        # The engine reads its prefs at startup only, so they are refreshed on
        # every spawn. Whoever normalizes, only one of us may: with the engine
        # doing it the provider declares the audio pre-normalized, which takes
        # MA's own normalization out of the path (see
        # SpotifyProvider.delivers_normalized_audio).
        # crossfade 0: Music Assistant mixes the queue's crossfade itself, so the
        # engine plays every track clean from its first sample and an item's
        # delivered audio lines up with its analysis (waveform, beat grid, light sync)
        if not write_audio_prefs(
            self._data_dir,
            self.logger,
            crossfade_ms=0,
            loudness_normalization=normalize,
            audio_quality=self._audio_quality,
        ):
            # the provider has told the rest of the server who normalizes this
            # audio; running the engine on settings that may say otherwise would
            # mean normalizing twice, or not at all
            raise AudioError("Spotify Soloist audio settings could not be applied")

    def _session_args(self, spotify_uri: str | None = None) -> list[str]:
        """Build the argv for an engine run of one item, or for an ordinary one without an item."""
        # SECURITY: the argv carries the user's API key; it must never be logged or end up
        # in any error message.
        assert self._binary is not None
        return [
            str(self._binary),
            # play exactly this item, with shuffle and repeat off, and exit when it ends
            *(("--single-track", spotify_uri) if spotify_uri is not None else ()),
            "--device-name",
            SOLOIST_DEVICE_NAME,
            "--api-key",
            self._api_key,
            "--data-dir",
            str(self._data_dir),
            "--cache-dir",
            str(self._cache_dir),
            # bounded playback cache (0 would be unlimited)
            "--cache-size",
            str(_CACHE_SIZE_MB),
            # unity volume so unaltered PCM reaches the capture sink
            "--initial-volume",
            "100",
            # local WebSocket API on a free loopback port; the daemon publishes
            # the actual endpoint in its data dir where SoloistClient finds it
            "--ws",
            "127.0.0.1:0",
            *INTEGRATOR_ARGS,
        ]


class _Delivery:
    """
    The audio one stream takes from a run, from one start position.

    A seek on a live run starts a new one.
    """

    def __init__(self, seek_target_ms: int) -> None:
        """
        Initialize the state of one delivery.

        :param seek_target_ms: Position the audio starts from, in milliseconds.
        """
        self.seek_target_ms = seek_target_ms
        # the elastic cushion between the paced reader and the consumer; a full
        # cushion suspends the sink, which pauses the engine
        cushion_chunks = max(2, int(_RUN_CUSHION_S * _BYTES_PER_SECOND / _READ_CHUNK_SIZE))
        self.chunks: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=cushion_chunks)
        self.shaper = _CaptureShaper()
        # audio handed to the cushion, and what the consumer took of it
        self.read_bytes = 0
        self.taken_bytes = 0
        # the audio handed over last ended in digital silence
        self.ends_silent = False
        self.done = False
        # its stream let go of it
        self.released = False


class _SingleTrackRun:
    """
    One engine run playing exactly one Spotify URI, streamed as it renders.

    Single-track mode plays the one URI with shuffle and repeat off, and exits
    when the item ends. The capture FIFO is reader-clocked: it is read at
    ``_PACE_RATE`` into a small bounded cushion whose backpressure suspends the
    capture sink, which is what pauses the engine when the consumer stops
    taking audio. The sink runs from the spawn on: the engine only starts
    playing once its audio is taken.
    """

    # the account went to another device while this run played
    lost_account: bool = False
    # stops the run when no seek came for the item its stream let go of
    _hold_watch: asyncio.Task[None] | None = None
    _pause_watch: asyncio.Task[None] | None = None
    _stalled_for: float = 0.0
    _pace_reset: bool = False
    _last_read_at: float = 0.0
    _read_waiting: bool = False
    # every capture byte read; a delivery starts on its frame grid
    _raw_total: int = 0
    _aligned: bool = False
    _startup_logged: bool = False
    # timings, for the one debug line at each end of a run
    _spawned_at: float = 0.0
    _endpoint_at: float | None = None
    _login_at: float | None = None
    _started_at: float | None = None
    _first_audio_at: float | None = None
    _last_audio_at: float | None = None
    # the status the engine reported last
    _engine_status: str | None = None
    # the build that exited as expired, read before its replacement was installed
    _expired_build_version: str | None = None

    def __init__(
        self,
        backend: SoloistBackend,
        spotify_uri: str,
        seek_position_ms: int,
        streamdetails: StreamDetails | None,
    ) -> None:
        """
        Initialize a run (nothing is spawned yet).

        :param backend: The owning backend.
        :param spotify_uri: Canonical Spotify URI the engine is to play.
        :param seek_position_ms: Position to start from, in milliseconds.
        :param streamdetails: The StreamDetails the audio is requested for.
        """
        self.backend = backend
        self.mass = backend.mass
        self.logger: logging.Logger = backend.logger
        self.spotify_uri = spotify_uri
        self.media_key: str | None = None
        self.queue_id: str | None = None
        # what the engine was actually told at spawn, which is what the streams
        # core has to agree with - the setting may be toggled while this plays
        self.engine_normalizes = False
        self._streamdetails: StreamDetails | None = None
        self._duration_ms: int | None = None
        # the length the engine reports; the catalog's may be cut to whole seconds
        self._engine_duration_ms: int | None = None
        # a playing report gave that length, any other may round it to whole seconds
        self._length_exact = False
        self._delivery = _Delivery(seek_position_ms)
        self._client: SoloistClient | None = None
        self._sink: PipeSink | None = None
        self._proc: AsyncProcess | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._log_task: asyncio.Task[None] | None = None
        self._transport: asyncio.ReadTransport | None = None
        self._reader: asyncio.StreamReader | None = None
        self._error: str | None = None
        self._logged_in: bool | None = None
        # the known engine messages that appeared, in order
        self._engine_messages: list[str] = []
        self._unpaired = False
        self._stopped = False
        # the engine is done with the item: what the capture still holds is its last audio
        self._item_over = False
        self._engine_exited = False
        self._teardown_done = False
        # the engine is loading audio, or paused: the sink only pads meanwhile
        self._engine_buffering = False
        self._engine_paused = False
        self._sink_running = False
        self._sink_lock = asyncio.Lock()
        # the engine reported it is on this run's uri
        self._started = asyncio.Event()
        # a seek is under way (or still to come): what the capture holds belongs to nobody
        self._seeking = bool(seek_position_ms)
        self._seek_target_ms: int | None = None
        self._seek_landed = asyncio.Event()
        # where the engine was in the item when it first reported playing it
        self._start_position_ms: int | None = None
        if streamdetails is not None:
            self._bind(streamdetails)

    @property
    def stopped(self) -> bool:
        """Return whether this run's teardown has begun."""
        return self._stopped

    @property
    def held(self) -> bool:
        """Return whether the engine is kept running with no stream taking its audio."""
        return self._delivery.released and not self._stopped

    @property
    def played(self) -> bool:
        """Return whether the engine got to its item."""
        # not the started event: a teardown sets that to release its waiters
        return self._started_at is not None

    def suits_queue(self, queue_id: str | None) -> bool:
        """
        Return whether the engine's audio suits the given queue.

        :param queue_id: The queue the audio is requested for.
        """
        # the engine reads its normalization setting at startup only
        return self._engine_normalization_enabled(queue_id) == self.engine_normalizes

    def can_seek_for(self, spotify_uri: str, streamdetails: StreamDetails | None) -> bool:
        """
        Return whether this run can serve the given request by seeking its engine.

        :param spotify_uri: Canonical Spotify URI of the requested item.
        :param streamdetails: The StreamDetails the audio is requested for.
        """
        return (
            streamdetails is not None
            and streamdetails.uri == self.media_key
            and spotify_uri == self.spotify_uri
            and self._engine_alive()
            and self.suits_queue(streamdetails.queue_id)
        )

    async def start(self) -> None:
        """Spawn the engine on this run's URI and get its audio flowing."""
        backend = self.backend
        server = backend._server
        assert server is not None
        assert backend._binary is not None
        self.engine_normalizes = self._engine_normalization_enabled(self.queue_id)
        await asyncio.to_thread(
            partial(backend._prepare_data_dir, normalize=self.engine_normalizes)
        )
        self._sink = sink = await PipeSink.create(server, backend._sink_prefix)
        # unity gain so the FIFO carries the engine's PCM unaltered
        await sink.set_volume(100)
        self._sink_running = True
        # The capture is read from the spawn on, so the sink always asks the engine
        # for audio; what it renders before the item starts is dropped.
        self._reader, self._transport = await _open_fifo_reader(sink.fifo_path)
        self._proc = proc = AsyncProcess(
            backend._session_args(self.spotify_uri),
            # the daemon writes all of its logging to stdout and only ever puts
            # argument-parsing complaints on stderr, so the two are merged into
            # one captured stream. Capturing is what makes the redaction below
            # reachable at all: an unset stdout is inherited, which would leak
            # the daemon's output straight to the server console instead.
            stdout=True,
            stderr=asyncio.subprocess.STDOUT,
            # the explicit process name keeps AsyncProcess logging free of the
            # argv (which carries the API key)
            name=f"soloist[{backend.provider.name}]",
            env=server.child_env(sink.sink_name),
        )
        await proc.start()
        self._spawned_at = asyncio.get_running_loop().time()
        # kept out of _tasks so stop() does not cancel it before the daemon has
        # exited, but a reader that dies still has to fail the run: nothing
        # else drains stdout and the daemon would block on a full pipe
        self._log_task = asyncio.create_task(self._log_output(proc))
        self._log_task.add_done_callback(self._task_done)
        self._client = client = SoloistClient(self.mass, backend._data_dir, self.logger)
        client_ready = asyncio.Event()
        self._spawn_task(self._run_events(client, client_ready))
        self._spawn_task(self._watch_exit(proc))
        self._spawn_task(self._read_capture())
        # Commands travel over the events connection, and the engine takes them
        # in three stages: it publishes its endpoint, then accepts a connection,
        # then restores its session and logs in. A failure reported while the
        # endpoint is still awaited - the engine having no session to log in
        # with - is watched for throughout, and so is the engine exiting.
        try:
            async with asyncio.timeout(_STARTUP_TIMEOUT_S):
                while not (self._error or self._engine_exited) and not (
                    client_ready.is_set() and client.connected and self._logged_in
                ):
                    await asyncio.sleep(_CONNECT_POLL_S)
        except TimeoutError:
            self._raise_startup_error("could not connect and sign in")
        if self._engine_exited:
            await self._raise_failed_start(
                proc, f"stopped right after it started (exit code {proc.returncode})"
            )
        if self._error or not client.connected:
            self._raise_startup_error("did not start up correctly")
        await self._await_playback_started(proc)
        if self._seeking:
            await self._seek(client, self._delivery.seek_target_ms)
        elif self.spotify_uri.startswith("spotify:episode:"):
            await self._ensure_played_from_start(client)

    async def stream(self) -> AsyncGenerator[bytes]:
        """Yield the run's PCM audio, ending where the engine ended the item."""
        delivery = self._delivery
        while True:
            # the flag ends a delivery whose sentinel found the cushion full:
            # only an empty cushion can leave the consumer blocked below, and
            # an empty cushion always has room for the sentinel
            if delivery.done and delivery.chunks.empty():
                break
            if (chunk := await delivery.chunks.get()) is None:
                break
            delivery.taken_bytes += len(chunk)
            yield chunk
        if self._error is not None:
            raise AudioError(self._error)
        try:
            self._validate_delivery(delivery)
        except AudioError as err:
            # kept, so the run's teardown counts it as failed
            self._error = str(err)
            raise

    def release(self) -> bool:
        """
        End the stream's hold on the run.

        :return: Whether the engine is kept for a seek of its item; if not, the
            run has to be stopped.
        """
        delivery = self._delivery
        delivery.released = True
        if (
            self._stopped
            or delivery.done
            or self.media_key is None
            or self._error is not None
            or not self._engine_alive()
            or self._stalled_for >= _STUCK_ENGINE_S
        ):
            return False
        # the cushion holds audio nobody will take anymore
        self._unblock_consumer(delivery)
        self._hold_watch = self._spawn_task(self._stop_unless_taken())
        return True

    async def seek_to(self, seek_position_ms: int, streamdetails: StreamDetails) -> None:
        """
        Serve this run's item to a new stream from another position.

        :param seek_position_ms: Position the stream starts from.
        :param streamdetails: The StreamDetails the audio is requested for.
        :raises AudioError: When the engine did not get there; the run is of no
            use anymore then.
        """
        client = self._client
        if client is None or not client.connected or not self._engine_alive():
            raise AudioError("The Spotify session is no longer running")
        if self._hold_watch is not None:
            self._hold_watch.cancel()
            self._hold_watch = None
        self._seeking = True
        self._delivery = _Delivery(seek_position_ms)
        self._startup_logged = True
        self._bind(streamdetails)
        await self._seek(client, seek_position_ms)
        if self._engine_paused:
            # paused from the Spotify app, which stopped the queue
            with suppress(SoloistError, OSError):
                await client.resume()
        self.logger.debug(
            "Spotify session moved to %d ms of %s", seek_position_ms, self.spotify_uri
        )

    async def stop(self, start_error: BaseException | None = None) -> None:
        """
        Tear the run down: stop the daemon, the reader and the capture sink.

        Safe to call again after a cancelled teardown: every step is idempotent
        and the run is only marked torn down once they have all run, so a
        cancellation part-way cannot leave the daemon or the sink behind.

        A run that failed before its first audio, or waited unusually long for
        it, is logged as a warning. Every run is kept for the diagnostics.

        :param start_error: What the run's start failed with, if it did.
        """
        if self._teardown_done:
            return
        # judged before the teardown, which ends the engine with an exit code of its own
        outcome = None if self._stopped else self._outcome(start_error)
        self._stopped = True
        if outcome is not None:
            self.backend._finished_runs.append(outcome)
        self._release_waiters()
        if self._engine_exited and (proc := self._proc) is not None:
            # The engine exits on its own at its item's end: reap it before
            # anything else, so close() below finds a returncode and returns
            # right away. Closing an unreaped process instead silently waits
            # out its stream-lock and flush budgets.
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
        await _cancel_and_join(self._tasks)
        self._tasks.clear()
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        if (proc := self._proc) is not None:
            # Closed straight away, with no grace period for a natural exit: on
            # an aborted stream the engine is mid-item and never quits on its
            # own; after a natural end it has already exited and close() only
            # reaps it. The log reader stays alive across the close: nothing
            # else drains the daemon's stdout, and a full pipe would keep it
            # from exiting. A forced close must never be judged by its exit code.
            with suppress(Exception):
                await proc.close()
            if proc.returncode is None:
                # close() has exhausted its kill attempts, so nothing here can do
                # better; the daemon keeps the data directory and the next spawn
                # reports it as busy
                self.logger.warning("The Spotify Soloist daemon could not be stopped")
            # dropped only now: a cancellation during the awaits above must leave
            # the retry something to close, or the daemon keeps the data
            # directory and every later run is refused
            self._proc = None
        if self._log_task is not None:
            await _cancel_and_join([self._log_task])
            self._log_task = None
        if (sink := self._sink) is not None:
            with suppress(Exception):
                await sink.unload()
            self._sink = None
        self._teardown_done = True
        if outcome is not None and outcome["outcome"] == "failed":
            await self._warn_no_audio(outcome)

    # ---- internals ----

    def _bind(self, streamdetails: StreamDetails) -> None:
        """Have the stream of the given details take this run's audio."""
        self.media_key = streamdetails.uri
        self.queue_id = streamdetails.queue_id
        self._streamdetails = streamdetails
        if streamdetails.duration:
            self._duration_ms = round(streamdetails.duration * 1000)
        self._report_length()

    def _spawn_task(self, coro: object) -> asyncio.Task[None]:
        """Track a run-scoped task so stop() can cancel and join it."""
        task: asyncio.Task[None] = asyncio.create_task(coro)  # type: ignore[arg-type]
        task.add_done_callback(self._task_done)
        self._tasks = [running for running in self._tasks if not running.done()]
        self._tasks.append(task)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        """Fail the run when one of its tasks died of an unexpected error."""
        if task.cancelled() or (err := task.exception()) is None:
            return
        self.logger.error("Spotify Soloist task failed: %s", err, exc_info=err)
        self._fail(f"Spotify playback stopped unexpectedly: {err}")

    def _fail(self, message: str, *, stop_queue: bool = False) -> None:
        """Record a fatal error and end the run, after stopping its queue when asked."""
        if self._error is not None or self._stopped:
            return
        self._error = message
        if stop_queue and (queue_id := self.queue_id) is not None:
            # a stream that fails before the stop ended its queue session skips to
            # the next item, whose run takes the account back
            self.mass.create_task(self._stop_queue_and_end(queue_id))
            return
        self._end_failed_run()

    async def _stop_queue_and_end(self, queue_id: str) -> None:
        """Stop the queue, then end the failed run."""
        self.logger.info("Spotify plays elsewhere now, stopping queue %s", queue_id)
        try:
            await self.mass.player_queues.stop(queue_id)
        finally:
            self._end_failed_run()

    def _end_failed_run(self) -> None:
        """Unblock the consumer of a failed run and tear it down."""
        self._release_waiters()
        # the teardown runs as its own task: it cancels the very tasks this is
        # called from, and the daemon has to go either way
        self.mass.create_task(self.backend.discard_run(self))

    def _release_waiters(self) -> None:
        """Unblock everything waiting on this run: startup, seek and the consumer."""
        self._started.set()
        self._seek_landed.set()
        if self._delivery.done and self._error is None:
            # a cleanly ended run has marked its delivery done; the consumer is
            # still entitled to the cushioned tail and ends once it drains
            return
        self._unblock_consumer(self._delivery)

    def _unblock_consumer(self, delivery: _Delivery) -> None:
        """Drop the cushioned audio nobody will take anymore and wake the consumer."""
        # the sentinel has to reach the consumer either way
        while True:
            try:
                delivery.chunks.get_nowait()
            except asyncio.QueueEmpty:
                break
        with suppress(asyncio.QueueFull):
            delivery.chunks.put_nowait(None)

    def _validate_delivery(self, delivery: _Delivery) -> None:
        """Raise when the engine died on this item, or played none of it."""
        # Audio that arrives and then stops belongs to something ending the item early (a
        # skip, a seek, the Spotify app moving on or the account playing elsewhere), so a
        # partial delivery is only a failure when the engine itself did not end cleanly.
        if self._stopped:
            return
        proc = self._proc
        exit_code = proc.returncode if proc is not None else None
        if self._engine_exited and exit_code not in (None, 0):
            # audio may well have arrived first, but the engine did not end the
            # item: it died on it, whatever the queue got to play
            raise AudioError(
                f"Spotify playback stopped unexpectedly (engine exit code {exit_code})"
            )
        if (length_ms := self._length_ms) is None:
            return
        played_ms = delivery.taken_bytes / _BYTES_PER_SECOND * 1000
        expected_ms = length_ms - delivery.seek_target_ms
        if (
            played_ms > _REFUSED_DELIVERY_MS
            # a seek can leave an item with almost nothing left to play
            or expected_ms <= _REFUSED_DELIVERY_MS
            # a complete delivery arrives short by what the lead trim took off it
            or played_ms + delivery.shaper.lead_skipped * 1000 / _BYTES_PER_SECOND >= expected_ms
        ):
            return
        if self._engine_done():
            raise AudioError(
                "Spotify would not play this track: it is unavailable for this account "
                "or region, or Spotify refused it for now"
            )
        raise AudioError("Spotify stopped before it played any of this track")

    @property
    def _length_ms(self) -> int | None:
        """Return the item's length as best known."""
        return self._engine_duration_ms or self._duration_ms

    def _engine_normalization_enabled(self, queue_id: str | None) -> bool:
        """
        Return whether the engine should normalize the loudness it delivers.

        The player's own volume normalization switch decides first: turning it
        off means nobody normalizes, not that the job passes to Spotify.

        :param queue_id: The queue the audio plays on.
        """
        if not self.backend.provider.spotify_normalization_configured:
            return False
        if queue_id is None:
            # nothing to read the switch from, so the provider option stands
            return True
        return (
            self.mass.config.get_effective_player_queue_config_value(
                queue_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
            )
            != CONF_VALUE_DISABLED
        )

    def _engine_alive(self) -> bool:
        """Return whether the engine still plays (or can play on) its item."""
        return not (self._stopped or self._engine_done()) and self._error is None

    async def _await_playback_started(self, proc: AsyncProcess) -> None:
        """Wait until the engine reports it is on this run's item."""
        try:
            async with asyncio.timeout(_STARTUP_TIMEOUT_S):
                exit_task = asyncio.ensure_future(proc.wait())
                started_task = asyncio.ensure_future(self._started.wait())
                try:
                    await asyncio.wait(
                        {exit_task, started_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    exit_task.cancel()
                    started_task.cancel()
        except TimeoutError:
            self._raise_startup_error("did not start playing in time")
        if self._error or not self._started.is_set():
            await self._raise_failed_start(proc, "stopped before it started playing")

    async def _ensure_played_from_start(self, client: SoloistClient) -> None:
        """Take the engine back to the start of its item when it began further in."""
        # Spotify keeps a resume point for episodes (audiobook chapters included), and the
        # engine starts there by itself. Only a playing report tells: while it still loads,
        # the engine can report 0 and then play from further in. No stream takes the audio
        # before the start is over, so it waits in the cushion and is kept if it is right.
        if await self._played_from_start():
            return
        still_loading = self._start_position_ms is None
        await self._seek_to_start(client)
        # an engine that still loads can report 0 without having taken the seek
        if still_loading and await self._played_from_start() is False:
            await self._seek_to_start(client)

    async def _played_from_start(self) -> bool | None:
        """Return whether the engine began at the start of its item, None if it does not tell."""
        with suppress(TimeoutError):
            async with asyncio.timeout(_START_POSITION_TIMEOUT_S):
                while self._start_position_ms is None and self._engine_alive():
                    await asyncio.sleep(_CONNECT_POLL_S)
        if self._error:
            self._raise_startup_error("stopped before it started playing")
        if not self._engine_alive():
            # there is nothing to move, its stream reports how it ended
            return True
        if self._start_position_ms is None:
            return None
        return self._start_position_ms <= _ITEM_START_GRACE_MS

    async def _seek_to_start(self, client: SoloistClient) -> None:
        """Drop what the engine played of its item so far and play it from its start."""
        self.logger.debug(
            "Spotify started %s at %s ms, moving it to its start",
            self.spotify_uri,
            self._start_position_ms,
        )
        self._seeking = True
        self._delivery = _Delivery(0)
        self._first_audio_at = None
        await self._seek(client, 0)

    async def _raise_failed_start(self, proc: AsyncProcess, detail: str) -> NoReturn:
        """Raise the most specific failure for a start that ended early, the engine's own included."""
        if proc.returncode is not None:
            # let the log reader catch up, so the daemon's own complaint can
            # be reported instead of a generic startup failure
            await self._drain_log()
        if proc.returncode == EXIT_CODE_BUILD_EXPIRED:
            # an expired build exits with code 10 right at spawn
            await self._handle_expired_build()
        self._raise_startup_error(detail)

    async def _drain_log(self) -> None:
        """Give the log reader a moment to deliver the daemon's parting words."""
        if self._log_task is not None:
            with suppress(TimeoutError):
                async with asyncio.timeout(_LOG_DRAIN_TIMEOUT_S):
                    await asyncio.shield(self._log_task)

    async def _handle_expired_build(self) -> NoReturn:
        """Replace the expired soloist build and fail the item with an accurate message."""
        manager = SoloistBinaryManager(self.mass)
        build = await asyncio.to_thread(manager.diagnostics)
        self._expired_build_version = build.get("version") or "unknown"
        try:
            # bypass the verify cache — it would hand back the same expired binary
            self.backend._binary = await manager.ensure_fresh(self.backend._consent, force=True)
        except SoloistError as err:
            raise AudioError(
                "Spotify Soloist build expired and no replacement could be installed"
            ) from err
        raise AudioError("Spotify Soloist build expired; a replacement was installed, retry")

    def _raise_startup_error(self, detail: str) -> NoReturn:
        """Raise the most specific startup failure for the requested item."""
        # a lost pairing is checked first: it also fails the run, and its
        # recovery (back through the setup flow) beats failing every track with
        # a generic error. Only the confirmed loss counts: a sign-in that never
        # arrived looks the same when Spotify is slow or another player took
        # the account over, and pairing again cures neither
        if self._unpaired:
            # mirrors librespot's INVALID_CREDENTIALS handling
            error = LoginFailed(
                "Spotify Soloist pairing lost",
                translation_key="soloist_pairing_required",
                translation_owner="provider.spotify",
            )
            provider = self.backend.provider
            if provider.available:
                provider.unload_with_error(error)
            raise error
        if DATA_DIR_BUSY_MARKER in self._engine_messages:
            # a daemon from an earlier Music Assistant process is still holding
            # this provider's data directory; nothing here can reach it
            raise AudioError(
                "Another Spotify Soloist session is still running for this provider "
                "and has to be stopped first (restarting Music Assistant clears it)"
            )
        if self._error:
            raise AudioError(self._error)
        raise AudioError(f"Spotify {detail}")

    async def _seek(self, client: SoloistClient, target_ms: int) -> None:
        """Seek the engine to the target position before any PCM of it is released."""
        # The sink is suspended meanwhile, so no pre-seek audio enters the FIFO; PCM demand
        # only starts once a position report confirms the seek landed.
        self._seeking = True
        await self._set_sink(running=False)
        await self._drain()
        # the engine silently drops a seek that arrives while the track is still
        # loading (verified via event trace), so re-send it until a position
        # report confirms it landed
        self._seek_target_ms = target_ms
        self._seek_landed.clear()
        deadline = asyncio.get_running_loop().time() + _SEEK_CONFIRM_TIMEOUT_S
        try:
            while True:
                try:
                    await client.seek(target_ms)
                except (SoloistError, OSError) as err:
                    raise AudioError(f"Spotify did not seek to {target_ms} ms: {err!r}") from err
                with suppress(TimeoutError):
                    async with asyncio.timeout(_SEEK_RETRY_INTERVAL_S):
                        await self._seek_landed.wait()
                if self._seek_landed.is_set():
                    if self._error:
                        raise AudioError(f"Spotify Soloist failed: {self._error}")
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    raise AudioError(f"Spotify Soloist did not confirm seeking to {target_ms}ms")
        finally:
            self._seek_target_ms = None
        self._seeking = False
        self._pace_reset = True
        await self._set_sink(running=True)

    async def _drain(self) -> None:
        """Wait until what the suspended sink rendered has been read off (and dropped)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DRAIN_TIMEOUT_S
        while not self._stopped and loop.time() < deadline:
            # a capture waiting on the FIFO holds nothing read but not yet taken
            if (
                self._read_waiting
                and _unread_fifo_bytes(self._transport) == 0
                and loop.time() - self._last_read_at >= _DRAIN_QUIET_S
            ):
                return
            await asyncio.sleep(_DRAIN_QUIET_S / 5)

    async def _stop_unless_taken(self) -> None:
        """Stop the run when no seek came for the item its stream let go of."""
        await asyncio.sleep(_SEEK_GRACE_S)
        if self.held:
            self.logger.debug("Nothing more to play, stopping the Spotify session")
            self.mass.create_task(self.backend.discard_run(self, unless_taken=True))

    async def _pin_volume(self, volume: int) -> None:
        """
        Keep the engine at unity volume: the capture has to carry its PCM unaltered.

        :param volume: The volume the engine reports.
        """
        if volume == 100 or (client := self._client) is None or not client.connected:
            return
        # the device is controllable from the Spotify app, Music Assistant sets
        # the player's volume itself
        with suppress(SoloistError, OSError):
            await client.set_volume(100)

    async def _log_output(self, proc: AsyncProcess) -> None:
        """Log the daemon's output with the API key redacted."""
        api_key = self.backend._api_key
        async for line in proc.iter_stdout():
            # the third-party binary's own output may echo argv (which carries
            # the api key), so redact it before logging
            text = line.replace(api_key, "<redacted>") if api_key else line
            self._engine_messages.extend(
                message
                for message in KNOWN_ENGINE_MESSAGES
                if message in text and message not in self._engine_messages
            )
            if NO_STORED_LOGIN_MARKER in text and not self._unpaired:
                # nothing left to log in with, so no check against the stored session;
                # the per-user folder the engine left would still read as a pairing
                self._lose_pairing()
                await asyncio.to_thread(forget_soloist_session, self.backend._data_dir)
            if UNPAIRED_MARKER in text and not self._unpaired:
                await self._check_pairing_lost()
            if LOGIN_FAILED_MARKER in text and not self._started.is_set():
                # only a sign-in refused before the item started is this run's
                # failure; once it plays, the engine's own recovery (or the
                # stall timeout) decides
                self._fail(
                    "Spotify Soloist could not sign in for this track (the next track "
                    "tries again; check the API key if this keeps happening)"
                )
            self.logger.debug("[soloist] %s", text)

    async def _check_pairing_lost(self) -> None:
        """
        Fail the run when the engine has no stored session left to log in with.

        The engine reports being unpaired while it is still restoring a session
        too, so its report is confirmed against the stored session: acting on
        it alone would fail every playback on a perfectly good pairing.
        """
        if await asyncio.to_thread(self.backend._has_stored_session):
            return
        self._lose_pairing()

    def _lose_pairing(self) -> None:
        """Fail the run as one whose pairing is gone, which sends the user back through setup."""
        self._unpaired = True
        self._fail("Spotify is no longer signed in and has to be paired again")

    async def _watch_exit(self, proc: AsyncProcess) -> None:
        """Record the daemon's exit the moment it happens."""
        # The engine exits when its item finishes and the sink renders silence from then on:
        # the reader needs a signal that does not depend on the process being reaped to tell
        # that silence from the item's own.
        await proc.wait()
        self._engine_exited = True

    async def _read_capture(self) -> None:
        """Read the capture FIFO for the run's whole life and cushion it for the consumer."""
        # The pace is the run's clock: the pipe sink applies no rate limit of its own, so how
        # fast this reads is how fast the engine plays. Reading slightly above realtime is what
        # banks the lead a boundary's crossfade uses; reading unpaced makes PulseAudio render
        # silence instead of applying backpressure, and the engine runs off the end of its
        # content.
        reader = self._reader
        assert reader is not None
        loop = asyncio.get_running_loop()
        pace_anchor: float | None = None
        paced_bytes = 0
        while not self._stopped:
            # once the engine is done the FIFO only drains, so a short wait tells
            # an emptied pipe as well as the full slice would
            read_slice = _DRAIN_QUIET_S if self._engine_done() else _READ_SLICE_S
            self._read_waiting = True
            try:
                raw = await asyncio.wait_for(reader.read(_READ_CHUNK_SIZE), read_slice)
            except TimeoutError:
                if self._engine_done():
                    # the engine is done and its last audio has been read
                    await self._finish_delivery()
                    return
                # No data. Either the sink is suspended on purpose (the cushion
                # is at its cap, or a seek is under way) or the run has died;
                # only the former is fine.
                if self._seeking or not self._sink_running:
                    self._stalled_for = 0.0
                elif self._stalled(_READ_SLICE_S):
                    return
                # Restart the pacing clock rather than carry the gap: making up
                # lost time would mean an unpaced burst, which over-demands the
                # engine's fetch pipeline exactly when it is recovering.
                pace_anchor = None
                continue
            finally:
                self._read_waiting = False
            if not raw:
                # writer end closed: the capture sink is gone (pulse restart)
                self._fail("Spotify playback was interrupted")
                return
            now = self._last_read_at = loop.time()
            offset, self._raw_total = self._raw_total, self._raw_total + len(raw)
            silent = not raw.strip(b"\x00")
            if (over := self._engine_done()) and silent:
                # the engine is done and the sink only pads: its audio has all arrived
                await self._finish_delivery()
                return
            if (audio := self._item_audio(raw, offset, silent=silent)) is None:
                return
            if self._pace_reset:
                self._pace_reset = False
                pace_anchor = None
            # What is dropped is paced without the burst of a start, which is left
            # to the audio after it.
            dropped = len(audio) < len(raw)
            if pace_anchor is None:
                pace_anchor = now + (_PACE_BURST_S if dropped else 0.0)
                paced_bytes = 0
            paced_bytes += len(raw)
            if audio and not await self._deliver(audio):
                return
            if not over:
                # the last audio of an engine that is done has nothing left to wait for
                pace_anchor = await _keep_pace(pace_anchor, paced_bytes)
            if dropped:
                pace_anchor = None

    def _engine_done(self) -> bool:
        """Return whether the engine is done with its item, or gone."""
        return self._engine_exited or self._item_over

    def _item_audio(self, raw: bytes, offset: int, *, silent: bool) -> bytes | None:
        """Return what of a capture read is the item's audio, or None when the run failed on it."""
        if not self._started.is_set() or self._seeking or self._delivery.released:
            # rendered before the item started, before a seek landed or with no
            # stream to take it: nobody's audio
            self._aligned = False
            self._stalled_for = 0.0
            return b""
        if not self._aligned:
            if len(raw) < (skip := -offset % _FRAME_BYTES):
                return b""
            self._aligned = True
            raw = raw[skip:]
        if not silent:
            self._last_audio_at = self._last_read_at
        return self._without_padding(raw, silent=silent)

    def _without_padding(self, raw: bytes, *, silent: bool) -> bytes | None:
        """Return a capture read without the sink's padding, or None when the run failed on it."""
        # in the item's last seconds the engine reports loading while its audio still renders
        loading = self._engine_buffering and not self._in_tail()
        if not silent or not (loading or self._engine_paused):
            self._stalled_for = 0.0
            return raw
        # The sink only pads while the engine loads or is paused. The padding is nobody's
        # audio; dropped in whole frames, the item keeps its frame grid.
        if loading and self._stalled(len(raw) / _BYTES_PER_SECOND):
            # audio the engine owed for too long
            return None
        return raw[len(raw) // _FRAME_BYTES * _FRAME_BYTES :]

    def _stalled(self, seconds: float) -> bool:
        """Count time the engine sent no audio it owed; return whether the run failed on it."""
        self._stalled_for += seconds
        if self._stalled_for < _STALL_TIMEOUT_S:
            return False
        self._fail("Spotify stopped sending audio")
        return True

    def _in_tail(self) -> bool:
        """Return whether the capture has reached the last seconds of the item."""
        if (length_ms := self._length_ms) is None:
            return False
        delivery = self._delivery
        position_ms = delivery.seek_target_ms + delivery.read_bytes / _BYTES_PER_MS
        return position_ms >= length_ms - _TAIL_ZONE_S * 1000

    def _bytes_owed(self, delivery: _Delivery) -> int | None:
        """Return how much of the item's exact length is still to come, when the engine gave it."""
        if not self._length_exact or self._engine_duration_ms is None:
            return None
        frames = round(
            (self._engine_duration_ms - delivery.seek_target_ms) * CAPTURE_SAMPLE_RATE / 1000
        )
        owed = frames * _FRAME_BYTES - delivery.read_bytes
        return owed if owed >= _BYTES_PER_MS else 0

    async def _deliver(self, raw: bytes) -> bool:
        """Shape capture bytes and cushion them; return False when the run ended meanwhile."""
        delivery = self._delivery
        if not (chunk := delivery.shaper.shape(raw)):
            return True
        sounding = len(chunk)
        if chunk.endswith(_SILENT_FRAME):
            sounding = -(-len(chunk.rstrip(b"\x00")) // _FRAME_BYTES) * _FRAME_BYTES
        delivery.read_bytes += sounding
        if sounding < len(chunk) and (owed := self._bytes_owed(delivery)) is not None:
            # Silence past the item's exact length is the sink padding while the engine
            # winds down. Audio is never cut, whatever the length says.
            chunk = chunk[: sounding + min(owed, len(chunk) - sounding)]
        delivery.read_bytes += len(chunk) - sounding
        if not chunk:
            return True
        if self._first_audio_at is None:
            self._first_audio_at = asyncio.get_running_loop().time()
        if not self._startup_logged:
            self._startup_logged = True
            self._log_startup_timing()
        delivery.ends_silent = chunk.endswith(_SILENT_FRAME)
        return await self._hand_over(delivery, chunk)

    async def _hand_over(self, delivery: _Delivery, chunk: bytes) -> bool:
        """Cushion a chunk, pausing the engine while full; False if the run ended meanwhile."""
        if not delivery.chunks.full():
            delivery.chunks.put_nowait(chunk)
            return True
        # the consumer is not taking audio (its buffer is at capacity):
        # suspend the sink so the engine pauses instead of overflowing the
        # FIFO, and resume once there is room again
        await self._set_sink(running=False)
        while not self._stopped and self._error is None:
            if delivery.released:
                # the room came from its stream letting go: the engine stays held
                return True
            with suppress(TimeoutError):
                async with asyncio.timeout(_READ_SLICE_S):
                    await delivery.chunks.put(chunk)
                    break
        else:
            return False
        await self._set_sink(running=True)
        return True

    async def _finish_delivery(self) -> None:
        """Mark the item's audio as fully handed over."""
        delivery = self._delivery
        if delivery.done or delivery.released:
            return
        owed = self._bytes_owed(delivery)
        self._log_end_timing(delivery, owed)
        if owed and delivery.ends_silent and owed <= _MAX_END_PAD_S * _BYTES_PER_SECOND:
            # the engine left before the capture read the last of a silent ending
            delivery.read_bytes += owed
            await self._hand_over(delivery, bytes(owed))
        self._mark_done(delivery)

    def _mark_done(self, delivery: _Delivery) -> None:
        """End a delivery: its consumer finishes once it has drained the cushion."""
        delivery.done = True
        # the sentinel wakes a consumer already blocked on an empty cushion;
        # when the cushion is full, the flag alone ends the stream once the
        # consumer has drained it
        with suppress(asyncio.QueueFull):
            delivery.chunks.put_nowait(None)

    async def _set_sink(self, *, running: bool) -> None:
        """Suspend or resume the capture sink."""
        async with self._sink_lock:
            if (sink := self._sink) is None or running == self._sink_running:
                return
            try:
                if running:
                    await sink.resume()
                else:
                    await sink.suspend()
            except Exception as err:  # noqa: BLE001 - see the comment below
                # fail closed: a sink with unknown suspend state would leak stall
                # silence into (or withhold audio from) the delivered PCM
                self._fail(f"Spotify playback could not be controlled: {err}")
                return
            self._sink_running = running

    async def _run_events(self, client: SoloistClient, client_ready: asyncio.Event) -> None:
        """Keep the WebSocket client connected and feed its events into the run state."""
        proc = self._proc
        assert proc is not None
        if not await client.wait_until_ready(_STARTUP_TIMEOUT_S, _ENDPOINT_POLL_S):
            # a natural exit right at startup still has to release the waiters
            if not self._engine_exited and proc.returncode is None:
                self._fail("Spotify playback did not start up correctly")
            client_ready.set()
            return
        self._endpoint_at = asyncio.get_running_loop().time()
        client_ready.set()
        while not self._stopped:
            try:
                await client.listen_events(self._handle_event)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - any connection loss is retried
                if self._engine_done() or proc.returncode is not None:
                    # the daemon is on its way out (the item finished); the socket
                    # dying with it is not an error
                    return
                self.logger.debug("Soloist event connection lost, reconnecting: %s", err)
                await asyncio.sleep(_CONNECT_POLL_S)

    async def _handle_event(self, event: SoloistEvent) -> None:
        """Track what the engine is doing with this run's one item."""
        data = event.data
        if isinstance(data, SoloistAuthState):
            self._logged_in = data.logged_in
            if data.logged_in and self._login_at is None:
                self._login_at = asyncio.get_running_loop().time()
            if data.logged_in is False and not self._unpaired:
                await self._check_pairing_lost()
            return
        if isinstance(data, SoloistDeviceChanged):
            self._observe_device_active(active=data.is_active)
            return
        if isinstance(data, SoloistVolumeChanged):
            await self._pin_volume(data.volume)
            return
        if isinstance(data, SoloistTrackChanged):
            if data.item is not None and data.item.uri:
                self._observe_item(data.item)
            return
        if isinstance(data, SoloistPositionSync):
            self._observe_position(data.position.position_ms)
            return
        if isinstance(data, SoloistPlaybackState):
            self._engine_status = data.status
            if data.volume is not None:
                await self._pin_volume(data.volume)
            if data.item is not None and data.item.uri:
                self._observe_item(
                    data.item,
                    exact=data.status == "playing",
                    starts=data.status in ("buffering", "playing"),
                )
            if data.position is not None:
                self._observe_position(data.position.position_ms)
            if data.status == "idle" and self._started.is_set():
                # the engine reports this right before it exits at its item's end
                self._item_over = True
            self._engine_buffering = data.status == "buffering"
            was_paused, self._engine_paused = self._engine_paused, data.status == "paused"
            # the engine repeats a pause across events: act on the transition only
            if self._engine_paused and not was_paused:
                self._observe_external_pause()

    def _observe_item(
        self, item: SoloistEntity, *, exact: bool = False, starts: bool = True
    ) -> None:
        """Record the engine reaching an item, and the item's start if the report says so."""
        if item.uri != self.spotify_uri:
            if self._started.is_set() and not self._item_over:
                # The engine moved on by itself: this run's item is over, and what
                # renders now is not its audio. The daemon is put down rather than
                # left to play to nobody on the account's one stream.
                self._item_over = True
                self.logger.debug("Engine wandered to %s; %s has ended", item.uri, self.spotify_uri)
                self._mark_done(self._delivery)
                self.mass.create_task(self.backend.discard_run(self))
            return
        # only a playing report carries the exact length, the others may round it
        # to whole seconds
        if (duration_ms := _decorated_duration_ms(item)) and (
            exact or self._engine_duration_ms is None
        ):
            self._engine_duration_ms, self._length_exact = duration_ms, exact
            self._report_length()
        if starts and not self._started.is_set():
            self._started_at = asyncio.get_running_loop().time()
            self._started.set()

    def _report_length(self) -> None:
        """Report the item's exact length as the length of the audio of its stream."""
        if (
            (streamdetails := self._streamdetails) is None
            or (length_ms := self._engine_duration_ms) is None
            or not self._length_exact
            # a chapter is only a part of the audio of its audiobook
            or streamdetails.media_type == MediaType.AUDIOBOOK
        ):
            return
        self.mass.streams.report_source_length(streamdetails, length_ms / 1000)

    def _observe_device_active(self, *, active: bool) -> None:
        """Stop the queue and fail the run when the account starts playing somewhere else."""
        # the engine reports itself active as the run starts, and a run that is
        # ending is only shedding the device on its way out: another player took
        # the account over when a live item loses it. Auth and playback states
        # carry the same flag but report False during startup.
        if active or not self._started.is_set() or not self._engine_alive():
            return
        self.lost_account = True
        if self._delivery.released:
            # nothing is being streamed: stand down quietly
            self.mass.create_task(self.backend.discard_run(self))
            return
        self._fail(
            "Spotify is already streaming somewhere else - an account "
            "can only play in one place at a time",
            stop_queue=True,
        )

    def _observe_external_pause(self) -> None:
        """Stop the queue once a pause proves to come from outside Music Assistant."""
        if not self._item_live():
            return
        # a pause taken back and repeated gets a fresh grace, not the old deadline
        if self._pause_watch is not None:
            self._pause_watch.cancel()
        self._pause_watch = self._spawn_task(self._stop_queue_if_still_paused())

    async def _stop_queue_if_still_paused(self) -> None:
        """Stop the queue when the engine neither resumed nor ended after a pause."""
        await asyncio.sleep(_EXTERNAL_PAUSE_GRACE_S)
        if not self._engine_paused or not self._item_live() or (queue_id := self.queue_id) is None:
            return
        # only the Spotify app or Web API pauses a live engine, and a paused engine
        # stalls the stream; a stop keeps the resume position, so play restarts at it
        self.logger.info("Spotify paused %s, stopping queue %s", self.spotify_uri, queue_id)
        self.mass.create_task(self.mass.player_queues.stop(queue_id))

    def _item_live(self) -> bool:
        """Return whether this run is delivering its item to a stream."""
        delivery = self._delivery
        return (
            self._started.is_set()
            # still seeking: no audio has been released yet
            and not self._seeking
            and self._engine_alive()
            and not delivery.released
            and not delivery.done
        )

    def _observe_position(self, position_ms: int) -> None:
        """Record where the engine started, and confirm an armed seek once it is at its target."""
        if (
            self._start_position_ms is None
            and self._started.is_set()
            and self._engine_status == "playing"
        ):
            self._start_position_ms = position_ms
        if (
            self._seek_target_ms is not None
            and abs(position_ms - self._seek_target_ms) <= _SEEK_CONFIRM_GRACE_MS
        ):
            self._seek_landed.set()

    def _log_startup_timing(self) -> None:
        """Log how long each startup stage took, measured from the spawn (never the argv)."""

        def since(stamp: float | None) -> str:
            return f"{stamp - self._spawned_at:.2f}s" if stamp is not None else "n/a"

        self.logger.debug(
            "Spotify session started for %s: endpoint %s, login %s, playing %s, first audio %s",
            self.spotify_uri,
            since(self._endpoint_at),
            since(self._login_at),
            since(self._started_at),
            since(self._first_audio_at),
        )

    def _outcome(self, start_error: BaseException | None) -> dict[str, SerializableType]:
        """Return how the run went, for the diagnostics (no uri and no engine output)."""
        now = asyncio.get_running_loop().time()
        spawned = self._spawned_at > 0
        proc = self._proc
        exit_code = proc.returncode if proc is not None else None
        # a cancellation is the queue letting go, not a failure of the run
        if self._error is None and isinstance(start_error, Exception):
            error: str | None = str(start_error)
        else:
            error = self._error
        if self._first_audio_at is not None:
            outcome = "played"
        elif error is not None or (spawned and now - self._spawned_at >= _SLOW_START_S):
            outcome = "failed"
        else:
            outcome = "stopped early"

        def since(stamp: float | None) -> float | None:
            return round(stamp - self._spawned_at, 2) if spawned and stamp is not None else None

        return {
            "ended_at": utc().isoformat(timespec="seconds"),
            "outcome": outcome,
            "progress": self._progress(now, exit_code) if spawned else "engine not started",
            "seconds_from_spawn": {
                "endpoint": since(self._endpoint_at),
                "signed_in": since(self._login_at),
                "track_started": since(self._started_at),
                "first_audio": since(self._first_audio_at),
                "ended": since(now),
            },
            "exit_code": exit_code,
            "engine_status": self._engine_status,
            "engine_messages": list(self._engine_messages),
            "error": error,
        }

    def _progress(self, now: float, exit_code: int | None) -> str:
        """Return in plain words how far the engine got towards the item's audio."""
        if self._first_audio_at is not None:
            return "delivered audio"
        waited = f"within {now - self._spawned_at:.1f} s"
        exited = f"(exit code {exit_code})"
        if self._endpoint_at is None:
            if exit_code is not None:
                return f"exited right after starting {exited}"
            return f"no response from the engine {waited}"
        if self._login_at is None:
            if exit_code is not None:
                return f"exited before it signed in to Spotify {exited}"
            return f"did not sign in to Spotify {waited}"
        if self._started_at is None:
            if exit_code is not None:
                return f"signed in but exited before it started the track {exited}"
            return f"signed in but did not start the track {waited}"
        if exit_code is not None:
            return f"started the track but exited before any audio {exited}"
        return (
            f"started the track but delivered no audio {waited} "
            f"(engine status: {self._engine_status or 'unknown'})"
        )

    async def _warn_no_audio(self, outcome: dict[str, SerializableType]) -> None:
        """Log why the run ended without audio."""
        if (version := self._expired_build_version) is None:
            build = await asyncio.to_thread(SoloistBinaryManager(self.mass).diagnostics)
            version = build.get("version") or "unknown"
        messages = ", ".join(f'"{message}"' for message in self._engine_messages)
        self.logger.warning(
            "Spotify Soloist gave no audio for %s: %s (%sSoloist build %s)",
            self.spotify_uri,
            outcome["progress"],
            f"engine reported {messages}; " if messages else "",
            version,
        )

    def _log_end_timing(self, delivery: _Delivery, owed: int | None) -> None:
        """Log how the item's audio ended against its length."""
        now = asyncio.get_running_loop().time()
        self.logger.debug(
            "Spotify session ended for %s: %.3fs captured, %s short of its length, last audio %s",
            self.spotify_uri,
            delivery.read_bytes / _BYTES_PER_SECOND,
            f"{owed / _BYTES_PER_SECOND:.3f}s" if owed is not None else "n/a",
            f"{now - self._last_audio_at:.3f}s ago" if self._last_audio_at is not None else "n/a",
        )


def _decorated_duration_ms(item: object) -> int | None:
    """Return the item duration the engine reports in its playback decorations."""
    decorations = getattr(item, "decorations", None)
    if not isinstance(decorations, dict):
        return None
    playback = decorations.get("playback")
    if not isinstance(playback, dict):
        return None
    duration_ms = playback.get("duration_ms")
    return int(duration_ms) if isinstance(duration_ms, int | float) else None


class _CaptureShaper:
    """
    Turns raw FIFO reads into whole sample frames of real audio.

    Two jobs. It drops the digital silence the capture holds before an item's
    first decoded sample (bounded, see ``_MAX_LEAD_TRIM_S``). And it carries a
    partial frame across reads: ``StreamReader.read`` returns whatever is
    available, which is not always a whole number of frames, so without this an
    item change between two reads would end one item mid-frame and start the
    next on the remainder - swapping its channels.
    """

    def __init__(self) -> None:
        """Initialize the shaper for one stream."""
        self._lead_skipped = 0
        self._first_audio_seen = False
        self._carry = b""

    @property
    def lead_skipped(self) -> int:
        """Return how many bytes of pre-roll were dropped."""
        return self._lead_skipped

    def shape(self, chunk: bytes) -> bytes:
        """
        Return the next whole frames of audio, or empty when there are none yet.

        :param chunk: The bytes just read from the capture FIFO.
        """
        if self._carry:
            chunk = self._carry + chunk
            self._carry = b""
        if not self._first_audio_seen:
            chunk, skipped = _trim_lead_silence(chunk, self._lead_skipped)
            self._lead_skipped += skipped
            if not chunk.lstrip(b"\x00"):
                # still nothing but pre-roll: hold what was left of the frame so
                # the next read continues on the same grid
                self._carry = chunk
                return b""
            self._first_audio_seen = True
        if remainder := len(chunk) % _FRAME_BYTES:
            self._carry = chunk[-remainder:]
            return chunk[:-remainder]
        self._carry = b""
        return chunk


async def _cancel_and_join(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel the given tasks and wait for them to finish."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError, Exception):
            await task


async def _keep_pace(anchor: float, paced_bytes: int) -> float:
    """Wait until the capture read since `anchor` is due; return the anchor moved past lost time."""
    loop = asyncio.get_running_loop()
    paced_s = paced_bytes / (_BYTES_PER_SECOND * _PACE_RATE)
    # time lost without a read timeout (a stalled loop, a full cushion) is
    # not made up either: at most the burst is ever read unpaced
    anchor = max(anchor, loop.time() - paced_s)
    if (delay := anchor + paced_s - _PACE_BURST_S - loop.time()) > 0:
        await asyncio.sleep(delay)
    return anchor


async def _open_fifo_reader(
    fifo_path: Path,
) -> tuple[asyncio.StreamReader, asyncio.ReadTransport]:
    """Open the sink's FIFO for non-blocking reads with a small buffer limit."""
    loop = asyncio.get_running_loop()
    fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        pipe_file = os.fdopen(fd, "rb", buffering=0)
    except OSError:
        os.close(fd)
        raise
    reader = asyncio.StreamReader(limit=_READ_CHUNK_SIZE * 2)
    try:
        transport, _ = await loop.connect_read_pipe(
            partial(asyncio.StreamReaderProtocol, reader), pipe_file
        )
    except BaseException:
        pipe_file.close()
        raise
    return reader, transport


def _trim_lead_silence(chunk: bytes, already_skipped: int) -> tuple[bytes, int]:
    """Drop bounded leading digital silence from a chunk; return the rest and the bytes dropped."""
    max_lead_trim = int(_MAX_LEAD_TRIM_S * _BYTES_PER_SECOND)
    stripped = chunk.lstrip(b"\x00")
    if not stripped:
        if already_skipped + len(chunk) <= max_lead_trim:
            # whole frames only: the offset below places the first sample on the
            # session's frame grid, which holds only while everything dropped
            # before it was a whole number of frames. The leftover bytes go back
            # to the caller, which carries them into the next read.
            dropped = len(chunk) // _FRAME_BYTES * _FRAME_BYTES
            return chunk[dropped:], dropped
        # budget exhausted: this is genuine silence content, not infrastructure
        return chunk, 0
    # Keep sample-frame alignment when the audio starts mid-chunk, and never trim
    # past the budget: whatever silence is left by then is content, not pre-roll.
    remaining = max(0, max_lead_trim - already_skipped)
    offset = min(len(chunk) - len(stripped), remaining) // _FRAME_BYTES * _FRAME_BYTES
    return chunk[offset:], offset


def _unread_fifo_bytes(transport: asyncio.ReadTransport | None) -> int:
    """Return how many bytes wait unread in the capture FIFO (0 when it cannot be told)."""
    pipe = transport.get_extra_info("pipe") if transport is not None else None
    if pipe is None:
        return 0
    unread = array.array("i", [0])
    try:
        fcntl.ioctl(pipe.fileno(), termios.FIONREAD, unread, True)
    except OSError, ValueError:
        return 0
    return int(unread[0])
