"""Model/base for an Audio Analysis Provider implementation."""

from __future__ import annotations

import asyncio
import functools
import sqlite3
import time
from abc import abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType
from music_assistant_models.errors import UnsupportedSystemError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.audio import pcm_to_float
from music_assistant.helpers.util import join_task, verify_system_meets_requirements
from music_assistant.models.audio_analysis import AudioAnalysisError

from .provider import Provider

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, Callable, Mapping
    from datetime import datetime
    from typing import Any, Literal

    import numpy as np
    import numpy.typing as npt
    import soxr
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamMetadata

    from music_assistant.controllers.streams.analysis_workers import WorkerConnection
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis import AudioAnalysisData

_T = TypeVar("_T")

# DEBUG-log offloads that wait longer than this (seconds) for a permit -- time
# spent queued behind the concurrency cap rather than computing.
_PERMIT_WAIT_DEBUG_THRESHOLD = 0.5

# Providers that accumulate whole-track feature state (beat grids, per-chunk VQT, CLAP windows)
# cap analysis at this duration. Multi-hour mixes/audiobooks would hold hundreds of MB of
# feature state and tie up the scan for hours, and smart crossfade/similarity carry no meaning
# at that length. Providers opt in by setting max_analysis_duration.
ACCUMULATING_ANALYSIS_MAX_DURATION_SECONDS = 1800.0

# The sample rate of a stream is halved until it is no higher than this for the analysis audio
# (see AudioAnalysisProvider.takes_analysis_audio).
ANALYSIS_AUDIO_MAX_SAMPLE_RATE = 48000


async def host_can_analyse(
    mass: MusicAssistant,
    *,
    feature_name: str,
    min_memory_gb: float,
    min_cpu_cores: int,
) -> bool:
    """
    Return whether this host can run the on-device analysis of a provider.

    False means the provider loads without it: an analysis worker is paired with this
    server, which analyses in its place (see AudioAnalysisProvider.analyses_locally).

    :param mass: The MusicAssistant instance.
    :param feature_name: Name of the provider, for the error message.
    :param min_memory_gb: Minimum total system RAM in GB.
    :param min_cpu_cores: Minimum CPU core count.
    :raises UnsupportedSystemError: When this host can not and no analysis worker is paired.
    """
    try:
        await verify_system_meets_requirements(
            feature_name=feature_name,
            min_memory_gb=min_memory_gb,
            min_cpu_cores=min_cpu_cores,
            require_ml_inference=True,
        )
    except UnsupportedSystemError:
        if not mass.streams.audio_analysis.worker_pool.workers:
            raise
        return False
    return True


def worker_only_config_entry(provider_name: str) -> ConfigEntry:
    """
    Return the note for the settings of a provider that only an analysis worker analyses for.

    :param provider_name: Name of the provider, as the note shows it.
    """
    return ConfigEntry(
        key="analysis_on_worker_only",
        type=ConfigEntryType.ALERT,
        required=False,
        # one text for every provider, with the settings of the workers it points to
        translation_owner="core.streams",
        translation_params=[provider_name],
    )


# Subclass rather than wrap so existing isinstance(..., asyncio.Semaphore) checks keep
# working, and keep the counters here so callers read contention state without touching
# asyncio internals (_value/_waiters).
class InstrumentedSemaphore(asyncio.Semaphore):
    """asyncio.Semaphore that also exposes live in_flight/capacity/waiters counts."""

    def __init__(self, value: int) -> None:
        """Initialize with ``value`` permits."""
        super().__init__(value)
        self.capacity = value
        self.in_flight = 0
        self.waiters = 0

    async def acquire(self) -> Literal[True]:
        """Acquire a permit."""
        self.waiters += 1
        try:
            acquired = await super().acquire()
        finally:
            self.waiters -= 1
        self.in_flight += 1
        return acquired

    def release(self) -> None:
        """Release a permit."""
        self.in_flight -= 1
        super().release()


class AnalysisAudio:
    """The analysis audio of one session: mono 32-bit float PCM, made from the PCM of its stream."""

    def __init__(self, stream_format: AudioFormat) -> None:
        """
        Initialize the analysis audio of a session.

        :param stream_format: PCM format of the stream.
        """
        self._stream_format = stream_format
        self._stream_frame_size = stream_format.bit_depth // 8 * stream_format.channels
        sample_rate = stream_format.sample_rate
        while sample_rate > ANALYSIS_AUDIO_MAX_SAMPLE_RATE:
            sample_rate //= 2
        self.audio_format = AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=sample_rate, bit_depth=32, channels=1
        )
        self._resampler: soxr.ResampleStream | None = None
        # halved audio that does not fill a second yet
        self._pending = bytearray()

    @property
    def is_resampled(self) -> bool:
        """Return whether the sample rate of the stream is halved."""
        return self.audio_format.sample_rate != self._stream_format.sample_rate

    def convert(self, pcm_chunk: bytes) -> list[bytes]:
        """
        Return the analysis audio that is ready after the next chunk of the stream.

        One chunk in gives one chunk out, unless the audio is resampled: that comes in chunks of
        exactly one second, up to a second late. This is blocking work for a thread.

        :param pcm_chunk: PCM of the stream. A partial frame at its end is dropped.
        """
        if stray := len(pcm_chunk) % self._stream_frame_size:
            pcm_chunk = pcm_chunk[:-stray]
        samples = pcm_to_float(pcm_chunk, self._stream_format.content_type)
        if (channels := self._stream_format.channels) > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        if not self.is_resampled:
            return [samples.tobytes()]
        return self._resample(samples)

    def flush(self) -> list[bytes]:
        """
        Return the analysis audio still held back at the end of the stream.

        This is blocking work for a thread.
        """
        if self._resampler is None:
            return []
        # numpy is imported here to keep it off the server startup path
        import numpy as np  # noqa: PLC0415

        chunks = self._resample(np.empty(0, dtype=np.float32), last=True)
        if self._pending:
            chunks.append(bytes(self._pending))
            self._pending.clear()
        return chunks

    def _resample(self, samples: npt.NDArray[np.float32], last: bool = False) -> list[bytes]:
        """Resample mono samples and return the whole seconds that are complete."""
        if self._resampler is None:
            # soxr is imported here to keep it off the server startup path
            import soxr  # noqa: PLC0415

            self._resampler = soxr.ResampleStream(
                in_rate=self._stream_format.sample_rate,
                out_rate=self.audio_format.sample_rate,
                num_channels=1,
                dtype="float32",
            )
        # the resampler returns its audio in uneven pieces, so whole seconds are cut from it
        self._pending += self._resampler.resample_chunk(samples, last=last).tobytes()
        second = self.audio_format.pcm_sample_size
        whole = len(self._pending) // second * second
        chunks = [bytes(self._pending[start : start + second]) for start in range(0, whole, second)]
        del self._pending[:whole]
        return chunks


@dataclass
class AnalysisSessionData:
    """Base session data stored per analysis session."""

    streamdetails: StreamDetails
    # the format of the PCM the provider receives
    audio_format: AudioFormat
    # set by the base class for a provider that takes the analysis audio and analyses itself
    analysis_audio: AnalysisAudio | None = field(default=None, init=False, repr=False)
    # the link of the analysis worker that runs this session, None when this server does
    worker: WorkerConnection | None = field(default=None, init=False, repr=False)
    # set for a session of analyse(): it takes the result or the failure of the session,
    # which is then not stored
    outcome: asyncio.Future[AudioAnalysisData | AudioAnalysisError | None] | None = field(
        default=None, init=False, repr=False
    )
    # the values of analysis_settings this session uses in place of the config
    settings: Mapping[str, ConfigValueType] = field(default_factory=dict, init=False, repr=False)

    @property
    def stored(self) -> bool:
        """Return whether this session's result and failures are stored: a live source's never are."""
        return self.streamdetails.media_type != MediaType.AUDIO_SOURCE


class AudioAnalysisProvider(Provider):
    """
    Base representation of an Audio Analysis Provider.

    Receives PCM audio chunks during streaming and produces analysis results
    such as beat tracking, key detection, or loudness. The same hooks drive
    both live playback and background scans; providers do not need to know
    which context they are running in.
    """

    # Version of the analysis algorithm. Providers should increment this when
    # their algorithm changes significantly. The base class compares this against
    # the stored version to decide whether to re-analyze a track.
    analysis_version: int = 1

    # The media types this provider is offered.
    media_types: frozenset[MediaType] = frozenset({MediaType.TRACK})

    # Maximum track duration (seconds) this provider will analyze; longer tracks are skipped by
    # start_analysis. None means no limit. Providers that accumulate whole-track state set it.
    max_analysis_duration: float | None = None

    # Whether this provider takes the analysis audio instead of the PCM of the stream: mono
    # 32-bit float PCM at the sample rate of the stream, halved until it is no higher than
    # 48 kHz. _start_analysis is handed that format. False gives the PCM of the stream as is.
    takes_analysis_audio: bool = False

    # Keys of the config entries of this provider whose value changes the result of an
    # analysis. An analysis worker that runs a session gets their values with it.
    analysis_settings: tuple[str, ...] = ()

    # Whether this provider analyses on this server. False on a host that can not run its
    # analysis: an analysis worker runs its sessions, and one that finds no worker is declined.
    analyses_locally: bool = True

    # Whether this provider holds heavy ML models that can be unloaded while idle and reloaded
    # on demand. Providers that load such models set this True (see _load_models/_free_models).
    has_unloadable_models: bool = False

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize AudioAnalysisProvider."""
        super().__init__(mass, manifest, config, supported_features)
        self._sessions: dict[str, AnalysisSessionData] = {}
        # Serializes (re)loading of heavy models so concurrent session starts load them once.
        self._models_lock = asyncio.Lock()
        self._models_loaded = False
        # Tracked so unload() can cancel them before freeing the models they infer against.
        self._finalize_tasks: set[asyncio.Task[None]] = set()

    async def start_analysis(
        self,
        session_id: str,
        streamdetails: StreamDetails,
        audio_format: AudioFormat,
        on_worker_only: bool = False,
    ) -> bool:
        """
        Start analysis for a new session.

        Returns True if the provider accepted the session.

        :param session_id: Session ID created by the AudioAnalysisController.
        :param streamdetails: The stream details for the item being analyzed.
        :param audio_format: PCM format of the audio stream.
        :param on_worker_only: Decline the session when no analysis worker takes it.
        """
        if self.unloading:
            # The controller snapshots providers up front and awaits between them, so a
            # session can still arrive for a provider that is already on its way out.
            return False
        if (
            self.max_analysis_duration is not None
            and streamdetails.duration
            and streamdetails.duration > self.max_analysis_duration
        ):
            self.logger.debug(
                "Skipping analysis for %s: %.0fs exceeds the %.0fs limit",
                streamdetails.uri,
                streamdetails.duration,
                self.max_analysis_duration,
            )
            return False
        # a station's audio changes over time, so a stored analysis of it is never final
        if streamdetails.media_type != MediaType.RADIO:
            stored_version = await self.mass.streams.audio_analysis.get_audio_analysis_version(
                streamdetails.item_id,
                streamdetails.provider,
                self.domain,
                media_type=streamdetails.media_type,
            )
            if stored_version is not None and stored_version >= self.analysis_version:
                return False
        if self.takes_analysis_audio:
            worker = self.mass.streams.audio_analysis.worker_pool.take(
                session_id, self.domain, self.analysis_version
            )
            if worker is not None:
                # the worker analyses: its link makes the analysis audio, and no models load here
                settings = {key: self.config.get_value(key) for key in self.analysis_settings}
                worker.join(self.domain, settings, audio_format, streamdetails.duration)
                session = AnalysisSessionData(streamdetails, audio_format)
                session.worker = worker
                self._sessions[session_id] = session
                return True
        if on_worker_only or not self.analyses_locally:
            # declined without a failure: a later play or scan of the item is offered to a
            # worker again
            return False
        if self.has_unloadable_models and not await self.ensure_models_loaded():
            return False
        analysis_audio: AnalysisAudio | None = None
        if self.takes_analysis_audio:
            analysis_audio = AnalysisAudio(audio_format)
            audio_format = analysis_audio.audio_format
        self._sessions[session_id] = AnalysisSessionData(
            streamdetails=streamdetails,
            audio_format=audio_format,
        )
        session = self._sessions[session_id]
        try:
            accepted = await self._start_analysis(session_id, streamdetails, audio_format)
        except AudioAnalysisError as err:
            await self._record_failure(session, err.reason, err.retry_at)
            self._sessions.pop(session_id, None)
            return False
        except asyncio.CancelledError:
            # Cancellation is not an analysis failure: let it propagate without recording.
            raise
        except Exception as err:
            # _start_analysis is provider-implemented (ffmpeg/torch/numpy decode); its
            # failure surface is open-ended, so the catch stays broad. Any unexpected
            # error is logged with a traceback and recorded as a failure.
            self.logger.error(
                "_start_analysis raised for session %s: %s", session_id, err, exc_info=err
            )
            await self._record_failure(session, str(err), None)
            self._sessions.pop(session_id, None)
            return False
        if not accepted:
            self._sessions.pop(session_id, None)
            return False
        # looked up again, as a provider may have put session data of its own in its place
        if analysis_audio is not None and (started := self._sessions.get(session_id)) is not None:
            started.analysis_audio = analysis_audio
        return True

    async def feed_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        """
        Hand the next chunk of the stream to the provider, in the format it takes.

        :param session_id: The analysis session ID.
        :param pcm_chunk: PCM of the stream, in the format given to start_analysis.
        """
        if not self.takes_analysis_audio:
            await self.process_pcm_chunk(session_id, pcm_chunk)
            return
        session = self._sessions.get(session_id)
        if session is None:
            return
        if session.worker is not None:
            if not await session.worker.feed(self.domain, pcm_chunk, self._run_offloaded):
                # the answer of the worker is in, or its link has ended
                await self.finalize(session_id)
            return
        if session.analysis_audio is None:
            return
        for chunk in await self._run_offloaded(session.analysis_audio.convert, pcm_chunk):
            await self.process_pcm_chunk(session_id, chunk)

    async def analyse(
        self,
        audio: AsyncIterable[bytes],
        audio_format: AudioFormat,
        duration: float | None = None,
        settings: Mapping[str, ConfigValueType] | None = None,
    ) -> AudioAnalysisData | None:
        """
        Analyse audio and return the result, without storing anything.

        Returns None when the provider has no result. May return before the audio ends.

        :param audio: The audio in chunks, in the format this provider takes.
        :param audio_format: PCM format of that audio.
        :param duration: Duration of the audio in seconds, if known.
        :param settings: Values of analysis_settings to use in place of the config.
        :raises AudioAnalysisError: When the analysis fails, with its reason and retry time.
        """
        if self.has_unloadable_models and not await self.ensure_models_loaded():
            return None
        session_id = uuid4().hex
        # the audio is of no item: the session id stands in where a provider logs one
        streamdetails = StreamDetails(
            provider=self.domain, item_id=session_id, audio_format=audio_format, duration=duration
        )
        session = AnalysisSessionData(streamdetails, audio_format)
        outcome = session.outcome = asyncio.get_running_loop().create_future()
        session.settings = settings or {}
        self._sessions[session_id] = session
        try:
            try:
                if not await self._start_analysis(session_id, streamdetails, audio_format):
                    return None
                # looked up again, as a provider may have put session data of its own in its place
                started = self._sessions.get(session_id)
                if started is not None and started is not session:
                    started.outcome, started.settings = outcome, session.settings
                    session = started
                async for chunk in audio:
                    if outcome.done() or self._sessions.get(session_id) is not session:
                        break
                    await self.process_pcm_chunk(session_id, chunk)
            except AudioAnalysisError:
                raise
            except Exception as err:
                # _start_analysis and process_pcm_chunk are provider-implemented, with an
                # open-ended failure surface
                self.logger.error(
                    "Analysis of session %s failed: %s", session_id, err, exc_info=err
                )
                reason = f"audio processing failed ({str(err) or type(err).__name__})"
                raise AudioAnalysisError(reason) from err
            if not outcome.done() and self._sessions.get(session_id) is session:
                await self.finalize(session_id)
            # without an outcome the session was cancelled
            answer = outcome.result() if outcome.done() else None
            if isinstance(answer, AudioAnalysisError):
                raise answer
            return answer
        finally:
            if session_id in self._sessions:
                await self.cancel(session_id)

    @abstractmethod
    async def process_pcm_chunk(
        self,
        session_id: str,
        pcm_chunk: bytes,
    ) -> None:
        """
        Process a PCM audio chunk.

        Implementations MUST `await` all chunk-processing work; the controller
        relies on this to backpressure the audio source.

        :param session_id: The analysis session ID.
        :param pcm_chunk: Raw PCM audio data.
        """

    async def finalize(self, session_id: str) -> None:
        """
        Finalize analysis, persist the result, fire post_analysis, then clean up.

        A provider that has all the audio it needs may call this itself from
        process_pcm_chunk; it then ignores the later chunks of the session.

        :param session_id: The analysis session ID.
        """
        if self.unloading:
            # Too late to be cancelled by unload(); the models are about to be freed.
            session = self._sessions.pop(session_id, None)
            if session is not None and session.worker is not None:
                session.worker.leave(self.domain)
            return
        task = asyncio.current_task()
        if task is not None:
            self._finalize_tasks.add(task)
        try:
            analysis: AudioAnalysisData | None = None
            session = self._sessions.get(session_id)
            if session is not None:
                await self._feed_held_back_audio(session_id, session)
                if self._sessions.get(session_id) is not session:
                    # the session ended on the held back audio: finalized, failed or cancelled
                    return
            try:
                if session is not None and session.worker is not None:
                    analysis = await session.worker.result(self.domain, self._run_offloaded)
                else:
                    analysis = await self._finalize(session_id)
            except AudioAnalysisError as err:
                if session is not None:
                    await self._record_failure(session, err.reason, err.retry_at)
            except asyncio.CancelledError:
                # Cancellation is not an analysis failure: let it propagate without recording.
                raise
            except Exception as err:
                # _finalize is provider-implemented (torch/ffmpeg inference); its failure
                # surface is open-ended, so the catch stays broad — logged and recorded.
                self.logger.error(
                    "_finalize raised for session %s: %s", session_id, err, exc_info=err
                )
                if session is not None:
                    await self._record_failure(session, str(err), None)
            if session is not None and session.outcome is not None:
                # handed to the caller of analyse(), unless the session failed
                if not session.outcome.done():
                    session.outcome.set_result(analysis)
            elif analysis is not None and session is not None and session.stored:
                try:
                    await self.mass.streams.audio_analysis.set_audio_analysis(
                        item_id=session.streamdetails.item_id,
                        provider_instance_id_or_domain=session.streamdetails.provider,
                        aa_provider_domain=self.domain,
                        analysis=analysis,
                        analysis_version=self.analysis_version,
                        media_type=session.streamdetails.media_type,
                    )
                except Exception as err:
                    # Persisting (DB write + provider lookup) must never break session
                    # cleanup below, so the catch stays broad — logged and skipped.
                    self.logger.warning(
                        "set_audio_analysis raised for %s: %s", self.domain, err, exc_info=err
                    )
                else:
                    try:
                        await self.post_analysis(session.streamdetails, analysis)
                    except Exception as err:
                        # post_analysis is a provider-implemented hook with an open-ended
                        # failure surface; a failing side effect must not break cleanup.
                        self.logger.warning(
                            "post_analysis raised for %s: %s", self.domain, err, exc_info=err
                        )
            # a worker can answer after the same item started a session again
            if self._sessions.get(session_id) is session:
                self._sessions.pop(session_id, None)
        finally:
            if task is not None:
                self._finalize_tasks.discard(task)

    async def post_analysis(
        self,
        streamdetails: StreamDetails,
        analysis: AudioAnalysisData,
    ) -> None:
        """
        Run side effects after analysis is finalized and persisted.

        Default is a no-op. Implementations MUST self-gate on whether
        `streamdetails.path` is a writable filesystem path, since this hook
        fires for both live and background-scan analyses.

        :param streamdetails: The stream details for the analyzed item.
        :param analysis: The analysis data that was persisted by `_finalize`.
        """
        return

    def report_stream_metadata(self, session_id: str, stream_metadata: StreamMetadata) -> bool:
        """
        Report what plays right now in the stream of an analysis session, such as a recognised song.

        Reported metadata is shown for a live source while the source's plugin reports none
        itself, and for a radio station that sends none itself once the listener reaches the
        audio it was recognised in. It is shown until replaced or the session ends, and never
        stored.

        Returns whether the report is accepted. On False (the stream has metadata of its own,
        the session is gone, or this provider no longer takes part) stop recognising for this
        session.

        A recogniser declares MediaType.RADIO (and AUDIO_SOURCE if wanted), returns quickly
        from process_pcm_chunk by copying the audio into a small ring buffer, runs the
        recognition in a task of its own throttled to one sample every 30 to 60 seconds, and
        returns None from _finalize so nothing is stored.

        :param session_id: The analysis session ID.
        :param stream_metadata: What plays right now.
        """
        if session_id not in self._sessions:
            return False
        return self.mass.streams.audio_analysis.show_stream_metadata(
            self, session_id, stream_metadata
        )

    def running_loudness(self, session_id: str) -> tuple[float, float] | None:
        """
        Return the loudness of the audio measured so far in a session.

        Only a provider that measures loudness reports it; the default reports nothing.

        :param session_id: The analysis session ID.
        :returns: The integrated loudness in LUFS and the seconds of audio it covers, or None.
        """
        return None

    async def cancel(self, session_id: str) -> None:
        """Cancel an in-progress analysis session."""
        session = self._sessions.pop(session_id, None)
        if session is not None and session.worker is not None:
            session.worker.leave(self.domain)

    async def abort(self, session_id: str, reason: str, retry_at: datetime | None = None) -> None:
        """
        Abort an in-progress analysis session and record it as a failure.

        The track is skipped on future scans until the user clears the failure, or
        until ``retry_at`` passes when one is given.

        :param session_id: The analysis session ID.
        :param reason: Human-readable reason shown in the failures overview.
        :param retry_at: Timezone-aware datetime when a retry is allowed; None (default)
            means do not retry.
        """
        session = self._sessions.get(session_id)
        # cancel() carries the subclass resource cleanup (decoder handles, sample buffers)
        await self.cancel(session_id)
        if session is not None:
            await self._record_failure(session, reason, retry_at)

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload, cancelling in-flight analysis work and freeing models."""
        # an instance loaded later under the same id must not inherit the running sessions
        self.mass.streams.audio_analysis.release_provider(self.instance_id)
        for session_id in list(self._sessions):
            await self.cancel(session_id)
        # Cancelled, not awaited: inference runs for minutes and records no failure, so the
        # track is simply analyzed again on its next play.
        current_task = asyncio.current_task()
        # Reaching unload() from inside a finalize must not cancel that finalize itself.
        finalize_tasks = [task for task in self._finalize_tasks if task is not current_task]
        for task in finalize_tasks:
            task.cancel()
        await asyncio.gather(*finalize_tasks, return_exceptions=True)
        async with self._models_lock:
            self._free_models()
            self._models_loaded = False
        await super().unload(is_removed)

    async def ensure_models_loaded(self) -> bool:
        """
        Load this provider's heavy models if they are not resident, returning success.

        Safe to call from concurrent sessions: the models are loaded once. Returns False
        when loading fails, or when the provider is unloading, so the caller can decline
        the session.
        """
        async with self._models_lock:
            # Checked under the lock unload() frees within: the lock alone only serializes
            # the two, so a loader that wins it afterwards would strand the models.
            if self.unloading:
                return False
            if self._models_loaded:
                return True
            try:
                await self._load_models()
            except Exception as err:
                self.logger.error("Failed to load analysis models: %s", err, exc_info=err)
                return False
            self._models_loaded = True
            return True

    async def unload_idle_models(self) -> None:
        """Free heavy models to reclaim memory while idle; the next analysis reloads them."""
        async with self._models_lock:
            if not self._models_loaded:
                return
            self._free_models()
            self._models_loaded = False
            self.logger.debug("Unloaded idle analysis models")

    @abstractmethod
    async def _start_analysis(
        self,
        session_id: str,
        streamdetails: StreamDetails,
        audio_format: AudioFormat,
    ) -> bool:
        """
        Provider-specific initialization for a new analysis session.

        Return False to reject the session (e.g. unsupported format).

        :param session_id: The analysis session ID.
        :param streamdetails: The stream details for the item being analyzed.
        :param audio_format: PCM format of the audio stream.
        """

    @abstractmethod
    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        """
        Compute and return the analysis for this session (or None to skip).

        The base class persists the returned value via set_audio_analysis() and
        then fires post_analysis(). Return None to skip both.

        :param session_id: The analysis session ID.
        """

    async def _feed_held_back_audio(self, session_id: str, session: AnalysisSessionData) -> None:
        """Hand the provider the held back analysis audio, or abort the session if that fails."""
        analysis_audio = session.analysis_audio
        # taken first: a provider that finalizes from process_pcm_chunk gets here again
        session.analysis_audio = None
        if analysis_audio is None or not analysis_audio.is_resampled:
            return
        try:
            for chunk in await self._run_offloaded(analysis_audio.flush):
                if self._sessions.get(session_id) is not session:
                    return
                await self.process_pcm_chunk(session_id, chunk)
            return
        except AudioAnalysisError as err:
            reason, retry_at = err.reason, err.retry_at
        except Exception as err:  # noqa: BLE001 - process_pcm_chunk is provider-implemented
            reason = f"audio processing failed ({str(err) or type(err).__name__})"
            retry_at = None
        self.logger.warning("Error processing the last audio of %s: %s", session_id, reason)
        # a session that ended meanwhile is not a failure, and its id may be in use again
        if self._sessions.get(session_id) is session:
            await self.abort(session_id, reason, retry_at)

    def _analysis_setting(
        self, session_id: str, key: str, default: ConfigValueType = None
    ) -> ConfigValueType:
        """Return the value of one of analysis_settings for a session: its own, else the config's."""
        session = self._sessions.get(session_id)
        if session is not None and (value := session.settings.get(key)) is not None:
            return value
        return self.config.get_value(key, default)

    async def _load_models(self) -> None:
        """Load heavy models into memory. Override when has_unloadable_models is True."""
        return

    def _free_models(self) -> None:
        """Drop references to heavy models so memory can be reclaimed. Override as needed."""
        return

    async def _run_offloaded(self, func: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """
        Run a blocking analysis function on the niced analysis thread pool.

        Route all CPU-heavy analysis work through this. The controller's semaphore caps
        concurrency, and while any player is streaming the solo lock holds analysis to one
        offload at a time so it stays below playback. Falls back to asyncio.to_thread when the
        controller has no pool configured.

        The slot (semaphore permit and solo lock) is held until the worker thread finishes,
        even if the awaiting coroutine is cancelled: the thread keeps running, so it must keep
        counting against the caps.

        :param func: The blocking callable to run off the event loop.
        :param args: Positional arguments passed to func.
        :param kwargs: Keyword arguments passed to func.
        """
        controller = self.mass.streams.audio_analysis
        semaphore = controller.analysis_semaphore
        if not isinstance(semaphore, asyncio.Semaphore):
            return await asyncio.to_thread(func, *args, **kwargs)

        # While a player streams, take the solo lock so analysis runs one offload at a time:
        # the GIL serializes Python execution, so concurrent inference starves the playback
        # loop. Idle, the semaphore alone caps concurrency and background work uses spare cores.
        solo = getattr(controller, "analysis_solo_lock", None)
        solo_lock = solo if isinstance(solo, asyncio.Lock) else None
        take_solo = False
        if solo_lock is not None:
            take_solo = bool(controller.playback_active())

        solo_held = False

        def _release(done: asyncio.Future[_T]) -> None:
            if solo_held and solo_lock is not None:
                solo_lock.release()
            semaphore.release()
            # Retrieve any exception so a cancelled awaiter doesn't leave it unretrieved.
            if not done.cancelled():
                done.exception()

        wait_start = time.monotonic()
        await semaphore.acquire()
        try:
            if take_solo and solo_lock is not None:
                await solo_lock.acquire()
                solo_held = True
        except BaseException:
            # Cancelled (or failed) waiting for the solo lock — give the permit back.
            semaphore.release()
            raise
        wait_seconds = time.monotonic() - wait_start
        if wait_seconds >= _PERMIT_WAIT_DEBUG_THRESHOLD and isinstance(
            semaphore, InstrumentedSemaphore
        ):
            self.logger.debug(
                "Analysis offload waited %.1fs for a slot (%d/%d permits in use, %d queued)",
                wait_seconds,
                semaphore.in_flight,
                semaphore.capacity,
                semaphore.waiters,
            )
        executor = getattr(controller, "analysis_executor", None)
        try:
            if isinstance(executor, ThreadPoolExecutor):
                loop = asyncio.get_running_loop()
                future: asyncio.Future[_T] = asyncio.ensure_future(
                    loop.run_in_executor(executor, functools.partial(func, *args, **kwargs))
                )
            else:
                future = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
        except RuntimeError:
            # Scheduling the worker failed (e.g. the loop is shutting down) — release the
            # permit we just took so it isn't leaked, which would shrink the cap over time.
            if solo_held and solo_lock is not None:
                solo_lock.release()
            semaphore.release()
            raise
        future.add_done_callback(_release)
        # join: a cancelled awaiter leaves the thread and its slot held until the work finishes.
        return await join_task(future)

    async def _run_offloaded_timed(
        self, func: Callable[..., _T], /, *args: Any, **kwargs: Any
    ) -> tuple[_T, float]:
        """
        Run a blocking analysis function offloaded, returning its result and execution seconds.

        Same slot semantics as ``_run_offloaded``; the returned seconds cover only the
        callable's own execution, never the time spent queued for a slot.

        :param func: The blocking callable to run off the event loop.
        :param args: Positional arguments passed to func.
        :param kwargs: Keyword arguments passed to func.
        """

        def _timed() -> tuple[_T, float]:
            start = time.perf_counter()
            return func(*args, **kwargs), time.perf_counter() - start

        return await self._run_offloaded(_timed)

    async def _record_failure(
        self,
        session: AnalysisSessionData,
        reason: str,
        retry_at: datetime | None,
    ) -> None:
        """Record a failure for this session's track, or hand it to the caller of analyse()."""
        if session.outcome is not None:
            if not session.outcome.done():
                session.outcome.set_result(AudioAnalysisError(reason, retry_at))
            return
        if not session.stored:
            return
        # Swallow DB write errors so a failed recorder write never breaks the session
        # lifecycle (record_analysis_failure only performs a sqlite insert).
        try:
            sd = session.streamdetails
            await self.mass.streams.audio_analysis.record_analysis_failure(
                item_id=sd.item_id,
                provider_instance_id_or_domain=sd.provider,
                aa_provider_domain=self.domain,
                reason=reason,
                retry_at=retry_at,
                analysis_version=self.analysis_version,
                media_type=sd.media_type,
            )
        except sqlite3.Error as err:
            self.logger.warning(
                "record_analysis_failure raised for %s: %s", self.domain, err, exc_info=err
            )


class RemoteOnlyAnalysisProvider(AudioAnalysisProvider):
    """
    An audio analysis provider on a server that can not run its analysis.

    It loads in place of the provider's own class, which such a server does not import. Its
    sessions run on an analysis worker, and their results are stored as those of the provider.
    A provider subclasses it with its own analysis_version and session limits.
    """

    takes_analysis_audio = True
    analyses_locally = False

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the config entries of this provider."""
        return (worker_only_config_entry(self.manifest.name),)

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        """
        Process a PCM audio chunk, which never comes: a worker gets the audio of a session.

        :param session_id: The analysis session ID.
        :param pcm_chunk: Raw PCM audio data.
        """

    async def _start_analysis(
        self,
        session_id: str,
        streamdetails: StreamDetails,
        audio_format: AudioFormat,
    ) -> bool:
        """Decline a session, as none runs on this server."""
        return False

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        """Return no analysis, as no session runs on this server."""
        return None
