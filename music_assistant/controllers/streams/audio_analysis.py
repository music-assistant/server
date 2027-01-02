"""
Controller for distributing audio analysis to providers.

Analysis rows live in `audio_analysis.db` on a connection of their own; its lifecycle
lives in `AudioAnalysisDatabaseMixin`.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import sys
import time
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from functools import partial
from itertools import batched
from math import isfinite, log10
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from music_assistant_models.audio_analysis import AudioAnalysisCoverage
from music_assistant_models.auth import Scope
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.enums import ContentType, MediaType, ProviderType, StreamType
from music_assistant_models.errors import ProviderUnavailableError
from music_assistant_models.media_items import PodcastEpisode, Track

from music_assistant.constants import (
    CONF_ANALYSIS_SPEED,
    DB_TABLE_ARTISTS,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACK_ARTISTS,
    DEFAULT_BACKGROUND_SCAN_CONCURRENCY,
    FILESYSTEM_PROVIDER_DOMAINS,
    LOUDNESS_MEASUREMENT_MIN_LUFS,
    MASS_LOGGER_NAME,
    UNKNOWN_ARTIST,
    AnalysisSpeed,
)
from music_assistant.controllers.streams.analysis_workers import AnalysisWorkerPool
from music_assistant.controllers.streams.audio_analysis_codec import (
    decode,
    decode_extra_data,
    encode,
)
from music_assistant.controllers.streams.audio_analysis_database import AudioAnalysisDatabaseMixin
from music_assistant.controllers.streams.audio_buffer import AudioBufferDiscarded, AudioBufferEOF
from music_assistant.controllers.streams.constants import (
    AA_TABLE_ANALYSIS,
    AA_TABLE_FAILURES,
    AA_TABLE_RELATIONS,
    AA_TABLE_SETTINGS,
    ALBUM_LOUDNESS_MIN_COVERAGE,
)
from music_assistant.controllers.streams.stream_sources import rank_provider_mappings
from music_assistant.helpers.api import api_command
from music_assistant.helpers.audio import fold_pcm_to_stereo, pcm_container_bit_depth
from music_assistant.helpers.datetime import local_clock_time_to_utc, utc_timestamp
from music_assistant.helpers.ffmpeg import get_stereo_mix_offset
from music_assistant.helpers.process import lowered_process_priority
from music_assistant.helpers.processor_budget import ProcessorBudget
from music_assistant.helpers.util import inference_thread_budget, is_arm
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import (
    AudioAnalysisProvider,
    InstrumentedSemaphore,
)
from music_assistant.models.music_provider import MusicProvider

LOUDNESS_ANALYSIS_DOMAIN = "loudness_analysis"
# Virtual AA domain for loudness supplied by music providers (tags, ReplayGain). No AA
# provider backs it, so it bypasses the provider-availability gate when merging rows.
PROVIDER_LOUDNESS_DOMAIN = "provider_loudness"
# Playback normalization prefers provider-supplied loudness over the builtin measurement.
LOUDNESS_PROVIDER_PRIORITY = (PROVIDER_LOUDNESS_DOMAIN, LOUDNESS_ANALYSIS_DOMAIN)
SMART_FADES_ANALYSIS_DOMAIN = "smart_fades"
SONIC_ANALYSIS_DOMAIN = "sonic_analysis"
# AA domains trusted for frontend-facing track data (bpm/key/energy/waveform), authoritative
# first. The loudness providers precede Sonic Analysis, whose loudness is an RMS approximation.
TRACK_EXPORT_AA_PRIORITY = (
    SMART_FADES_ANALYSIS_DOMAIN,
    *LOUDNESS_PROVIDER_PRIORITY,
    SONIC_ANALYSIS_DOMAIN,
)
BACKGROUND_SCAN_TASK_ID = "audio_analysis_background_scan"
# The scan that starts when an analysis worker connects, for what the connected workers run.
WORKER_SCAN_TASK_ID = "audio_analysis_worker_scan"
# Seconds between a provider that the analysis workers start to run and the scan for them: a
# worker opens its links again for every provider it loads. A scan that runs is waited for
# in steps of this long.
WORKER_SCAN_SETTLE_SECONDS = 30
BACKGROUND_PER_TRACK_TIMEOUT_SECONDS = 300
BACKGROUND_PER_TRACK_TIMEOUT_DURATION_MULTIPLIER = 1.5
# Per-run wall-clock cap; in-flight tracks finish, new ones defer to the next run.
BACKGROUND_SCAN_RUN_BUDGET_SECONDS = 4 * 3600
# Per-chunk processing ceiling for live and background analysis; a provider that exceeds it is
# treated as stuck and evicted. Generous because analysis runs one offload at a time while a
# player streams, so a chunk may wait behind other work before it computes.
CHUNK_HANG_GUARD_SECONDS = 120.0
# Slowest pace of the background scan: wall-seconds between consecutive chunk dispatches of a
# track (one chunk = one audio-second), capping it at ~4x realtime so a background analyse
# doesn't consume all resources.
BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR = 0.250
# Share of the cores the server may use on average during a background scan, by the analysis
# speed and whether a player streams. At a combination that is not listed the scan keeps its
# slowest pace, except that Fast takes no rests while nothing plays.
BACKGROUND_SCAN_CORE_SHARES: Final[dict[tuple[AnalysisSpeed, bool], float]] = {
    (AnalysisSpeed.BALANCED, False): 0.5,
    (AnalysisSpeed.FAST, True): 0.25,
}
# Wall-seconds between two looks of a worker of the background scan at whether it may go on, while
# fewer tracks are analyzed at once than the scan has workers.
BACKGROUND_SCAN_WORKER_RECHECK_SECONDS = 1.0
# OS nice value for analysis worker threads (Linux) and the ffmpeg processes of the background
# scan: keeps analysis below playback so the scheduler favors the event loop and the ffmpeg of
# a stream under contention.
ANALYSIS_THREAD_NICE = 10
# Cap on concurrent realtime analysis sessions (the playing track plus the preloaded next).
# Rapid track skipping would otherwise spawn an analysis per abandoned track; the oldest is
# evicted to keep the count bounded.
REALTIME_ANALYSIS_MAX_SESSIONS = 2
# Minimum fraction of the expected track duration that must have been received before an
# ended stream is finalized. A source that ends far short of it (e.g. a stream that died
# without raising an error) is discarded instead, so no truncated analysis is persisted.
ANALYSIS_MIN_COMPLETENESS_RATIO = 0.9
# Free the heavy analysis models after this long with no analysis activity; they are reloaded
# on the next track. Long enough that gaps between tracks/sessions don't thrash the reload.
MODEL_IDLE_UNLOAD_SECONDS = 300
MODEL_IDLE_CHECK_INTERVAL_SECONDS = 60
# Seconds of a live source's audio held for its analysis while the providers work on earlier
# audio; beyond it new audio is dropped, so a slow provider never holds up the source.
LIVE_SOURCE_BACKLOG_SECONDS = 10
# Seconds a provider gets to release its part of a live source's analysis when it ends.
LIVE_SOURCE_CANCEL_TIMEOUT_SECONDS = 5.0
# Seconds of stereo mix a session keeps of a buffer in more than two channels, for its
# providers to share.
SHARED_STEREO_MIX_SECONDS = 8

# TEMP table on the analysis connection holding the library's filesystem track keys while a
# candidate query runs; filled in batches of this size.
_CANDIDATE_TRACKS_TABLE = "candidate_tracks"
_CANDIDATE_KEYS_BATCH_SIZE = 5000
# Candidate query filter: the loudness provider does not measure a track with a loudness value
# from its source, so that track never needs a measurement. {domain} is the AA domain to check.
_SKIP_PROVIDER_LOUDNESS_FILTER = (
    "NOT ({domain} = :loudness_domain AND EXISTS ("
    f"SELECT 1 FROM {AA_TABLE_ANALYSIS} pl "
    "WHERE pl.item_id = pm.provider_item_id AND pl.provider = pm.provider_instance "
    "AND pl.aa_provider_domain = :provider_loudness_domain AND pl.media_type = :media_type))"
)
# Item ids per audio-metadata lookup query, well below SQLite's bound-variable limit.
_AUDIO_METADATA_BATCH_SIZE = 500
# Analysis ids per query when only some of the stored rows are read, below the same limit.
_ANALYSIS_ROWS_BATCH_SIZE = 500
# Items a provider or media type estimate of the loudness needs in its sample.
RELATED_LOUDNESS_MIN_MEASUREMENTS = 20
# Joined analysis rows the estimate from related items reads at most (up to two per item).
RELATED_LOUDNESS_MAX_ROWS = 200
# Relation rows the estimate walks at most: many played items have no value, and a provider
# or media type has a relation row for every item played from it.
RELATED_LOUDNESS_MAX_RELATIONS = 2000
# Key in the analysis settings table, set once the provider and media type relations of the
# items measured before they were recorded have been written.
RELATED_LOUDNESS_SEEDED_KEY = "related_loudness_seeded"

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.audio_analysis")

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from datetime import datetime

    from music_assistant_models.media_items import (
        AudioFormat,
        AudioMetadata,
        AudioSource,
        PlayableMediaItemType,
        ProviderMapping,
    )
    from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession
    from music_assistant.controllers.streams.analysis_workers import WorkerConnection
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.controllers.streams.controller import StreamsController
    from music_assistant.helpers.database import DatabaseConnection


class RelatedLoudnessBasis(StrEnum):
    """What a loudness estimate of an item is taken from."""

    # a radio station's own loudness, measured on an earlier play
    STATION = "station"
    ALBUM = "album"
    ARTIST = "artist"
    PODCAST = "podcast"
    PROVIDER = "provider"
    MEDIA_TYPE = "media_type"


@dataclasses.dataclass(frozen=True)
class RelatedLoudness:
    """A loudness estimate for an item from related audio measured on this install."""

    # integrated loudness in LUFS
    loudness: float
    basis: RelatedLoudnessBasis
    # number of items the estimate is the mean of
    sample_count: int


def album_loudness_from_tracks(
    tracks: Iterable[tuple[float | None, float | None]],
) -> float | None:
    """
    Return the integrated loudness of an album from the loudness of its tracks.

    The tracks with a value must cover at least ALBUM_LOUDNESS_MIN_COVERAGE of the album's
    playing time. A track without a duration does not count.

    :param tracks: The integrated loudness in LUFS (None when unknown) and the duration in
        seconds of each track of the album.
    :returns: The loudness of the album in LUFS, or None when too little of it is known.
    """
    total_seconds = known_seconds = energy = 0.0
    for loudness, duration in tracks:
        if not duration or duration <= 0:
            continue
        total_seconds += duration
        if loudness is not None:
            known_seconds += duration
            energy += duration * 10 ** (loudness / 10)
    if not known_seconds or known_seconds / total_seconds < ALBUM_LOUDNESS_MIN_COVERAGE:
        return None
    # the mean energy, weighted by duration, comes close to a measurement of the whole album,
    # where a plain mean of the values can be off by several dB
    return round(10 * log10(energy / known_seconds), 2)


def is_same_loudness(first: float | None, second: float | None) -> bool:
    """Return whether two loudness values in LUFS are one, at the two decimals tags hold."""
    return first is not None and second is not None and round(first, 2) == round(second, 2)


def stereo_mix_loudness(
    provided: float | None, measured: float | None, channels: int
) -> float | None:
    """
    Return the loudness of the stereo mix of an item in LUFS, or None when it has no value.

    :param provided: The loudness from tags or the music provider, which wins over the measured
        one and is that of the audio in its own layout.
    :param measured: The measured loudness, which is that of the stereo mix.
    :param channels: Channel count of the audio.
    """
    # a tag can hold the measurement itself, and so the loudness of the stereo mix
    if provided is None or is_same_loudness(provided, measured):
        return measured
    return provided + get_stereo_mix_offset(channels)


def _get_row_value(row: Mapping[str, Any], key: str) -> Any:
    """Return a database row value without assuming dict-only helpers."""
    try:
        return row[key]
    except IndexError, KeyError, TypeError:
        return None


def _parse_row(
    row: Mapping[str, Any],
    unparsable_ids: list[Any] | None = None,
    *,
    arrays: Collection[str] | None = None,
) -> AudioAnalysisData | None:
    """
    Parse a single audio_analysis row's packed record, logging and skipping on error.

    :param row: The audio_analysis row to parse.
    :param unparsable_ids: When given, the id of a row that fails to parse is appended.
    :param arrays: The array fields to unpack (see :func:`decode`); None unpacks them all.
    """
    try:
        return decode(row["header"], row["payload"], arrays=arrays)
    except (IndexError, KeyError, TypeError, ValueError) as err:
        row_id = _get_row_value(row, "id")
        # the error itself may embed the full (huge) field value, so log only
        # the error type plus the offending field name when available
        error_detail = type(err).__name__
        if field_name := getattr(err, "field_name", None):
            error_detail = f"{error_detail} in field {field_name}"
        LOGGER.warning(
            "Skipping unparsable audio_analysis row (id=%s, domain=%s, error=%s)",
            row_id,
            _get_row_value(row, "aa_provider_domain"),
            error_detail,
        )
        if unparsable_ids is not None and row_id is not None:
            unparsable_ids.append(row_id)
        return None


def _merged_from_rows(
    rows: Iterable[Mapping[str, Any]],
    available_aa_domains: set[str],
    priority: tuple[str, ...] | None = None,
    unparsable_ids: list[Any] | None = None,
    *,
    arrays: Collection[str] | None = None,
) -> AudioAnalysisData | None:
    """
    Fold audio_analysis rows into one merged result.

    Rows from AA providers not in available_aa_domains, and rows whose packed record
    is unparsable, are always skipped. Returns None when no usable row remains.

    :param rows: audio_analysis rows ordered oldest-first; each must carry
        aa_provider_domain, header and payload.
    :param available_aa_domains: AA provider domains currently available.
    :param priority: When None, merge all available providers' rows with latest-write-wins
        (non-None fields). When a tuple of AA provider domains is given, only those domains
        are considered and the first-listed domain wins each per-field conflict.
    :param unparsable_ids: When given, ids of rows whose packed record fails to parse
        are appended.
    :param arrays: The array fields to unpack (see :func:`decode`); None unpacks them all.
    """
    merged = AudioAnalysisData()
    found = False
    if priority is None:
        for row in rows:
            if row["aa_provider_domain"] not in available_aa_domains:
                continue
            if (row_data := _parse_row(row, unparsable_ids, arrays=arrays)) is None:
                continue
            merged.update(row_data)
            found = True
        return merged if found else None

    # priority given: merge only these domains, first-listed wins each field.
    wanted = tuple(d for d in priority if d in available_aa_domains)
    wanted_set = set(wanted)
    by_domain: dict[str, AudioAnalysisData] = {}
    for row in rows:
        domain = row["aa_provider_domain"]
        if domain not in wanted_set or domain in by_domain:
            continue
        if (row_data := _parse_row(row, unparsable_ids, arrays=arrays)) is None:
            continue
        by_domain[domain] = row_data
    for domain in reversed(wanted):
        if (row_data := by_domain.get(domain)) is not None:
            merged.update(row_data)
            found = True
    return merged if found else None


def _first_non_finite_field(analysis: AudioAnalysisData) -> str | None:
    """Return the name of the first float field holding a non-finite value, if any."""
    for fld in dataclasses.fields(analysis):
        value = getattr(analysis, fld.name)
        if isinstance(value, float):
            if not isfinite(value):
                return fld.name
        elif isinstance(value, list) and any(
            isinstance(item, float) and not isfinite(item) for item in value
        ):
            return fld.name
    return None


def _nice_analysis_worker() -> None:
    """
    Lower the OS scheduling priority of the calling analysis worker thread.

    Runs once per worker thread (ThreadPoolExecutor initializer). Linux-only, where the nice
    value is per-thread and so affects just this pool; a no-op on other platforms.
    """
    if sys.platform != "linux" or not hasattr(os, "setpriority"):
        return
    with contextlib.suppress(OSError):
        os.setpriority(os.PRIO_PROCESS, 0, ANALYSIS_THREAD_NICE)


class _SharedStereoMix:
    """
    The stereo mix of a playback buffer in more than two channels, for the providers of a session.

    A chunk is folded once for the providers that read it within seconds of each other. One
    that reads further behind gets it folded again.
    """

    def __init__(self, fold: Callable[[bytes], Awaitable[bytes]]) -> None:
        """
        Initialize the shared stereo mix.

        :param fold: Returns the stereo mix of a chunk of the buffer.
        """
        self._fold = fold
        self._mixes: dict[int, asyncio.Future[bytes]] = {}

    async def get(self, chunk_number: int, chunk: bytes) -> bytes:
        """
        Return the stereo mix of a chunk of the buffer.

        :param chunk_number: The number of the chunk in the buffer.
        :param chunk: The audio of the chunk.
        """
        if (mix := self._mixes.get(chunk_number)) is None:
            mix = self._mixes[chunk_number] = asyncio.ensure_future(self._fold(chunk))
            while len(self._mixes) > SHARED_STEREO_MIX_SECONDS:
                del self._mixes[next(iter(self._mixes))]
        # shielded, as a reader that is cancelled leaves the mix to the others
        return await asyncio.shield(mix)


@dataclasses.dataclass
class _LiveSourceAnalysis:
    """The audio of a live source on its way to the analysis providers."""

    source_session: AudioSourceSession
    # the stream this analysis follows: what it recognises is shown for that stream only
    playback_session_id: str
    stream_session_id: str | None
    # one second of audio per block, as the providers get it from a buffer
    block_size: int
    blocks: asyncio.Queue[bytes] = dataclasses.field(
        default_factory=lambda: asyncio.Queue(maxsize=LIVE_SOURCE_BACKLOG_SECONDS)
    )
    pending: bytearray = dataclasses.field(default_factory=bytearray)
    dropped_seconds: int = 0
    # the metadata a provider reported that the source shows, and that provider
    reported: StreamMetadata | None = None
    reported_by: AudioAnalysisProvider | None = None


@dataclasses.dataclass
class _RadioAnalysis:
    """The analysis of a radio station, shared by every buffer that plays it."""

    session_key: str
    # the playback buffers that play the station with their stream details, in joining order
    buffers: dict[AudioBuffer, StreamDetails] = dataclasses.field(default_factory=dict)
    # the buffer the reader reads, and the chunk it reads next
    reading: AudioBuffer | None = None
    cursor: int = 0
    # set for good once the station sends metadata of its own
    own_metadata: bool = False
    # the recognised metadata shown and its provider, and the report shown next with the
    # monotonic time at which the listener reaches the audio it came from
    shown: StreamMetadata | None = None
    shown_by: AudioAnalysisProvider | None = None
    pending: tuple[StreamMetadata, AudioAnalysisProvider, float] | None = None


@dataclasses.dataclass
class _BackgroundScan:
    """A run of the background scan: what it scans for and the tracks it still has to do."""

    # the providers the run scans for, by domain
    providers: dict[str, AudioAnalysisProvider]
    # whether the run is for the analysis workers, so that nothing is analyzed on this server
    on_workers_only: bool
    # monotonic time after which the run starts no track
    deadline: float
    # the tracks for this server, and the tracks that wait for a link of an analysis worker
    pending: deque[dict[str, Any]] = dataclasses.field(default_factory=deque)
    for_workers: deque[dict[str, Any]] = dataclasses.field(default_factory=deque)
    processed: int = 0
    # the tracks that were passed over as no analysis worker was left for them
    left_by_workers: int = 0


class AudioAnalysisController(AudioAnalysisDatabaseMixin):
    """Controller that distributes PCM chunks to all registered AudioAnalysisProviders."""

    def __init__(self, streams: StreamsController) -> None:
        """Initialize the AudioAnalysisController."""
        self.streams = streams
        self.mass = streams.mass
        self.logger = self.mass.logger.getChild("audio_analysis")
        self._database: DatabaseConnection | None = None
        self._database_ready = False
        # Serializes use of the TEMP table that holds the library's filesystem track keys.
        self._candidate_keys_lock = asyncio.Lock()
        self._active_sessions: dict[str, set[str]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        # Realtime session key -> queue id, insertion-ordered, so the session cap is applied
        # per queue (concurrent queues don't evict each other's still-playing analysis).
        self._session_queues: dict[str, str] = {}
        self._inference_runtime_configured = False
        # Bounds how many analysis offloads run concurrently (see _get_analysis_step_cap);
        # created in ensure_inference_runtime_configured once the core count is known (None
        # until then), and honored by AudioAnalysisProvider._run_offloaded.
        self.analysis_semaphore: InstrumentedSemaphore | None = None
        # Held by an analysis offload while any player streams, capping analysis to one offload
        # at a time; honored by AudioAnalysisProvider._run_offloaded.
        self.analysis_solo_lock: asyncio.Lock | None = None
        # Niced worker pool that runs analysis offloads, so the lower priority applies to
        # analysis threads only; created in ensure_inference_runtime_configured.
        self.analysis_executor: ThreadPoolExecutor | None = None
        # Monotonic time of the last analysis start, and the monitor that unloads idle models.
        self._last_analysis_activity: float = 0.0
        self._idle_unload_task: asyncio.Task[None] | None = None
        # In-flight provider finalizes: their session is already gone, but the models are not.
        self._finalize_tasks: set[asyncio.Task[None]] = set()
        # Processor budget of the running background scan, None while it works without one.
        self._scan_budget: ProcessorBudget | None = None
        # Live source sessions by session key, from their start until their worker ends.
        self._live_sources: dict[str, _LiveSourceAnalysis] = {}
        # Radio sessions by station uri, from their start until their last buffer ends.
        self._radio_analyses: dict[str, _RadioAnalysis] = {}
        # The paired analysis workers: a provider that takes the analysis audio runs a
        # session on a free link of one instead of on this server.
        self.worker_pool = AnalysisWorkerPool(self.mass, self._schedule_worker_scan)
        # Held by the background scan that runs: the nightly one or the one for the workers.
        self._scan_lock = asyncio.Lock()
        # Whether a nightly scan waits for a scan for the workers to make room.
        self._nightly_scan_waits = False

    def setup(self) -> None:
        """Register the nightly background scan task."""
        utc_hour, utc_minute = local_clock_time_to_utc(0, 0)
        self.mass.tasks.register_scheduled_task(
            task_id=BACKGROUND_SCAN_TASK_ID,
            name="Audio analysis — background scan of local files",
            handler=self._run_nightly_scan,
            schedule=TaskSchedule.daily(hour=utc_hour, minute=utc_minute),
            metadata={"task_domain": "audio_analysis"},
            allow_retry=True,
        )

    async def close(self) -> None:
        """Drain in-flight sessions and chunk workers on shutdown."""
        try:
            self.worker_pool.close()
            tasks = list(self._workers.values())
            self._workers.clear()
            if self._idle_unload_task is not None:
                tasks.append(self._idle_unload_task)
                self._idle_unload_task = None
            for task in tasks:
                # a stopped live source worker is already releasing its session
                if not task.done() and not task.cancelling():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            # the workers released their own sessions: what is left has no worker
            for session_key in list(self._active_sessions):
                self._cancel_providers(session_key)
            if self.analysis_executor is not None:
                # A running CPU-bound thread can't be cancelled, so shut down without waiting on it.
                self.analysis_executor.shutdown(wait=False, cancel_futures=True)
                self.analysis_executor = None
        finally:
            await self.close_database()

    def ensure_inference_runtime_configured(self) -> None:
        """
        Configure the on-device inference runtime for analysis (process-wide, applied once).

        Torch-backed analysis providers call this at the start of their handle_async_init,
        before loading their models.
        """
        if self._inference_runtime_configured:
            return
        # Lazy import: only torch-backed providers call this, so a host running no such
        # provider never imports torch. Running before the first model load also lets
        # set_num_interop_threads take effect (only settable before the first op).
        import torch  # noqa: PLC0415

        budget = self._aa_thread_budget()
        torch.set_num_threads(budget)
        with contextlib.suppress(RuntimeError):
            # set_num_interop_threads can only be called before the first torch op
            torch.set_num_interop_threads(1)
        # torch.set_num_threads only governs torch's own ops. The per-block librosa/numpy
        # feature extraction runs through the native BLAS pool (OpenBLAS), which is capped to
        # the same budget from the environment at process start (cap_native_thread_pools);
        # it cannot be capped from here without deadlocking against a concurrent import.
        arm = is_arm()
        if arm:
            # NNPACK frequently fails to initialize on ARM SBCs (e.g. Raspberry Pi); torch
            # then re-logs "Could not initialize NNPACK" to stderr on every conv op. The fp32
            # conv fallback is used on those hosts regardless, so disabling it only removes
            # the log spam.
            with contextlib.suppress(RuntimeError):
                torch.backends.nnpack.set_flags(False)  # type: ignore[no-untyped-call]
        # Cap concurrent analysis offloads to half the cores so analysis (live or background)
        # never occupies the whole box and starves playback/the host — slow and steady on any
        # machine. Applies to every host; honored by AudioAnalysisProvider._run_offloaded. A
        # background scan at the Fast analysis speed raises it while it runs.
        concurrency_cap = self._get_analysis_step_cap(AnalysisSpeed.BALANCED)
        self.analysis_semaphore = InstrumentedSemaphore(concurrency_cap)
        self.analysis_solo_lock = asyncio.Lock()
        # Niced pool sized to the idle cap plus headroom; the semaphore and solo lock bound
        # how many of its threads run at once.
        self.analysis_executor = ThreadPoolExecutor(
            max_workers=max(2, self._cpu_count()),
            thread_name_prefix="analysis",
            initializer=_nice_analysis_worker,
        )
        self.logger.info(
            "AudioAnalysis runtime: torch intra=%d interop=%d, blas<=%s, "
            "analysis concurrency<=%d (1 while a player streams), nnpack=%s",
            torch.get_num_threads(),
            torch.get_num_interop_threads(),
            os.environ.get("OPENBLAS_NUM_THREADS", "uncapped"),
            concurrency_cap,
            "off" if arm else "on",
        )
        # Only mark done once configuration actually succeeded, so a failure retries.
        self._inference_runtime_configured = True

    @property
    def providers(self) -> list[AudioAnalysisProvider]:
        """Return all available audio analysis providers."""
        if not self._database_ready:
            return []
        return [
            prov
            for prov in self.mass.get_providers(ProviderType.AUDIO_ANALYSIS)
            if isinstance(prov, AudioAnalysisProvider) and prov.available
        ]

    @property
    def smart_fades_provider_available(self) -> bool:
        """Return whether the smart fades audio analysis provider is loaded and available."""
        return any(prov.domain == SMART_FADES_ANALYSIS_DOMAIN for prov in self.providers)

    def playback_active(self) -> bool:
        """Return whether a queue stream is actively serving a player right now."""
        return self.streams.output_stream_active()

    async def on_provider_loaded(self, provider: AudioAnalysisProvider) -> None:
        """
        Handle logic when an audio analysis provider is loaded.

        :param provider: The provider that finished loading.
        """
        if self._runs_on_worker(provider):
            # the scan its worker asked for when it connected had no such provider to scan for
            self._schedule_worker_scan()

    async def start_analysis(
        self,
        audio_buffer: AudioBuffer,
        streamdetails: StreamDetails,
    ) -> None:
        """
        Start analysis session for a track across all providers.

        A radio station has one session, which every buffer that plays the station joins.

        :param audio_buffer: The shared playback AudioBuffer the analysis reads PCM from.
        :param streamdetails: The stream details for the item being analyzed.
        """
        providers = self.providers
        if not providers:
            self.logger.debug("No audio analysis providers available")
            return

        if streamdetails.media_type == MediaType.RADIO:
            await self._start_radio_analysis(audio_buffer, streamdetails, providers)
            return

        session_key = streamdetails.uri

        # Skip if another queue already has an analysis running for the same item
        if session_key in self._active_sessions:
            self.logger.debug(
                "Analysis session already active for %s, ignoring start request",
                session_key,
            )
            return

        provider_ids = await self._start_analysis_on_providers(
            session_key, streamdetails, audio_buffer.pcm_format, providers
        )
        if not provider_ids:
            self.logger.debug("No providers accepted analysis for %s", session_key)
            return

        # Bound concurrent realtime sessions per queue, evicting the oldest in this queue (the
        # current track and its preloaded next are the youngest, so they survive a burst of
        # skips). Scoping per queue keeps simultaneous queues from evicting each other.
        queue_id = streamdetails.queue_id or session_key
        in_queue = [key for key, qid in self._session_queues.items() if qid == queue_id]
        for stale_key in in_queue[: max(0, len(in_queue) - REALTIME_ANALYSIS_MAX_SESSIONS + 1)]:
            self._evict_realtime_session(stale_key)

        self._active_sessions[session_key] = provider_ids
        self._session_queues[session_key] = queue_id
        worker = self.mass.create_task(
            self._buffer_reader_worker(session_key, audio_buffer, streamdetails.duration)
        )
        self._workers[session_key] = worker

        def _on_cancel() -> None:
            # Buffer torn down (track skipped / inactivity) — free the session.
            self._evict_realtime_session(session_key)

        audio_buffer.register_cancel_callback(_on_cancel)

    def start_source_analysis(
        self,
        source_session: AudioSourceSession,
        stream_session_id: str,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
    ) -> str | None:
        """
        Start offering the audio of a live source to the providers that may analyse it.

        Returns the session key to pass to feed_source_analysis and stop_source_analysis, or
        None when no provider analyses this source or the stream no longer serves it.
        Nothing of the session is stored.

        :param source_session: The live source session the stream plays.
        :param stream_session_id: Token of the stream request the stream was opened with.
        :param streamdetails: The stream details of the source.
        :param pcm_format: PCM format of the audio that will be fed.
        """
        if (
            self.mass.players.audio_sources.get(source_session.player_id) is not source_session
            or source_session.stream_session_id != stream_session_id
        ):
            return None
        providers = [
            provider
            for provider in self.providers
            if self._is_offered(provider, streamdetails, source_session.source)
        ]
        if not providers:
            return None
        # one session per stream: the key of a buffer session (the uri) is not unique here,
        # as a reconnect can open the next stream of a source before the last one ends
        session_key = f"{streamdetails.uri}#{uuid4().hex[:8]}"
        live = _LiveSourceAnalysis(
            source_session=source_session,
            playback_session_id=source_session.playback_session_id,
            stream_session_id=stream_session_id,
            block_size=pcm_format.pcm_sample_size,
        )
        self._live_sources[session_key] = live
        worker = self.mass.create_task(
            self._source_analysis_worker(session_key, live, streamdetails, pcm_format, providers)
        )
        if worker.done():
            # every provider declined before the worker had to wait for anything
            return None
        self._workers[session_key] = worker
        return session_key

    def feed_source_analysis(self, session_key: str, pcm_chunk: bytes) -> None:
        """
        Hand audio of a live source to its analysis, without ever waiting for it.

        Audio is dropped while the providers are too far behind.

        :param session_key: The key start_source_analysis returned.
        :param pcm_chunk: The next PCM audio of the source.
        """
        if (live := self._live_sources.get(session_key)) is None:
            return
        live.pending += pcm_chunk
        while len(live.pending) >= live.block_size:
            block = bytes(live.pending[: live.block_size])
            del live.pending[: live.block_size]
            try:
                live.blocks.put_nowait(block)
            except asyncio.QueueFull:
                live.dropped_seconds += 1
                if live.dropped_seconds == 1:
                    self.logger.debug(
                        "Analysis of %s falls behind the live source, dropping audio",
                        session_key,
                    )

    def stop_source_analysis(self, session_key: str) -> None:
        """
        End the analysis of a live source when its stream ends.

        :param session_key: The key start_source_analysis returned.
        """
        if self._live_sources.pop(session_key, None) is None:
            # the worker already ended, or is releasing the session
            return
        if (worker := self._workers.get(session_key)) is not None:
            worker.cancel()

    def show_stream_metadata(
        self,
        provider: AudioAnalysisProvider,
        session_key: str,
        stream_metadata: StreamMetadata,
    ) -> bool:
        """
        Show the metadata an analysis provider reported for the stream of a session.

        Called by AudioAnalysisProvider.report_stream_metadata. A live source shows it right
        away, a radio station once the listener reaches the audio it was recognised in. It is
        withdrawn when the session ends or the provider leaves it.

        Returns whether the report is accepted: not when the stream has metadata of its own,
        for any other session, or from a provider no longer part of it.

        :param provider: The reporting provider.
        :param session_key: The analysis session the metadata is about.
        :param stream_metadata: What plays right now.
        """
        if not self._takes_part(session_key, provider):
            return False
        if (live := self._live_sources.get(session_key)) is not None:
            if not self.mass.players.audio_sources.show_analysis_metadata(
                live.source_session,
                live.playback_session_id,
                live.stream_session_id,
                stream_metadata,
            ):
                return False
            live.reported = stream_metadata
            live.reported_by = provider
            return True
        radio = next(
            (radio for radio in self._radio_analyses.values() if radio.session_key == session_key),
            None,
        )
        if radio is None or radio.reading is None or self._has_own_metadata(radio):
            return False
        lead = self._radio_lead(radio.reading, radio.cursor)
        if stream_metadata.elapsed_time is not None:
            stream_metadata = dataclasses.replace(
                stream_metadata,
                elapsed_time_last_updated=(stream_metadata.elapsed_time_last_updated or time.time())
                + lead,
            )
        radio.pending = (stream_metadata, provider, time.monotonic() + lead)
        return True

    def shown_stream_metadata(self, streamdetails: StreamDetails) -> StreamMetadata | None:
        """
        Return the metadata to show for what a stream plays right now.

        That is the stream's own metadata, or else, for a radio station, what an analysis
        provider recognised in it while this stream plays the station.

        :param streamdetails: The stream details of the playing item.
        """
        if streamdetails.stream_metadata is not None or streamdetails.media_type != MediaType.RADIO:
            return streamdetails.stream_metadata
        radio = self._radio_analyses.get(streamdetails.uri)
        audio_buffer = streamdetails.buffer
        if (
            radio is None
            or radio.shown is None
            or audio_buffer not in radio.buffers
            # an ended buffer stays joined until the reader gets to it
            or audio_buffer.cancelled
            or audio_buffer.eof
            or self._has_own_metadata(radio)
        ):
            return None
        return radio.shown

    def release_provider(self, instance_id: str) -> None:
        """
        Remove an unloading provider from every running analysis session.

        The running sessions send no further audio to this instance id, and do not finalize it.

        :param instance_id: Instance id of the unloading audio analysis provider.
        """
        for session_key, provider_ids in list(self._active_sessions.items()):
            provider_ids.discard(instance_id)
            if not provider_ids:
                # with no provider left, the session's reader stops at its next chunk
                self._active_sessions.pop(session_key, None)

    async def set_audio_analysis(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        aa_provider_domain: str,
        analysis: AudioAnalysisData,
        analysis_version: int = 1,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Store audio analysis results from an Audio Analysis provider.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param aa_provider_domain: Domain of the AA provider that produced the data.
        :param analysis: The analysis data to store.
        :param analysis_version: Version of the AA provider's algorithm.
        :param media_type: The media type of the item being analyzed.
        :raises ValueError: When a float field of the analysis holds a non-finite value.
        """
        self._require_database()
        # non-finite floats serialize to JSON null, which corrupts the stored row;
        # refuse them here so a bad payload can never poison the database
        if (field_name := _first_non_finite_field(analysis)) is not None:
            raise ValueError(
                f"audio analysis for {item_id} contains a non-finite value in {field_name}"
            )
        prov_key = self._analysis_provider_key(provider_instance_id_or_domain)
        if prov_key is None:
            return
        header, payload = encode(analysis)
        await self.database.insert_or_replace(
            AA_TABLE_ANALYSIS,
            {
                "media_type": media_type.value,
                "item_id": item_id,
                "provider": prov_key,
                "aa_provider_domain": aa_provider_domain,
                "analysis_version": analysis_version,
                "header": header,
                "payload": payload,
            },
        )
        await self.clear_analysis_failure(
            item_id=item_id,
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            aa_provider_domain=aa_provider_domain,
            media_type=media_type,
        )

    async def record_analysis_failure(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        aa_provider_domain: str,
        reason: str,
        retry_at: datetime | None = None,
        analysis_version: int = 1,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Record an analysis failure for a track.

        No-op when the provider does not resolve to a loaded music provider.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param aa_provider_domain: Domain of the AA provider that failed.
        :param reason: Human-readable failure reason.
        :param retry_at: Timezone-aware datetime when to allow a retry; None (default)
            means never auto-retry.
        :param analysis_version: The AA provider's algorithm version at failure time.
        :param media_type: The media type of the item.
        """
        self._require_database()
        prov_key = self._analysis_provider_key(provider_instance_id_or_domain)
        if prov_key is None:
            self.logger.debug(
                "Skipping failure record for %s: not a loaded music provider",
                provider_instance_id_or_domain,
            )
            return
        await self.database.insert_or_replace(
            AA_TABLE_FAILURES,
            {
                "media_type": media_type.value,
                "item_id": item_id,
                "provider": prov_key,
                "aa_provider_domain": aa_provider_domain,
                "reason": reason,
                "analysis_version": analysis_version,
                "next_retry": int(retry_at.timestamp()) if retry_at is not None else None,
            },
        )

    async def clear_analysis_failure(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Delete a recorded analysis failure (e.g. after a later success).

        No-op when the provider does not resolve to a loaded music provider.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param aa_provider_domain: Domain of the AA provider whose failure to clear.
        :param media_type: The media type of the item.
        """
        self._require_database()
        prov_key = self._analysis_provider_key(provider_instance_id_or_domain)
        if prov_key is None:
            self.logger.debug(
                "Skipping failure clear for %s: not a loaded music provider",
                provider_instance_id_or_domain,
            )
            return
        await self.database.delete(
            AA_TABLE_FAILURES,
            {
                "item_id": item_id,
                "provider": prov_key,
                "aa_provider_domain": aa_provider_domain,
                "media_type": media_type.value,
            },
        )

    async def delete_audio_analysis(
        self,
        item_id: str,
        provider_key: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Delete every AA provider's analysis and failure rows for one provider mapping.

        The relations of the item (see set_related_items) are deleted with them.

        :param item_id: Provider-native item ID.
        :param provider_key: Stored music-provider key (domain or instance_id).
        :param media_type: The media type of the item.
        """
        self._require_database()
        for table in (AA_TABLE_ANALYSIS, AA_TABLE_FAILURES, AA_TABLE_RELATIONS):
            await self.database.delete(
                table,
                {"media_type": media_type.value, "item_id": item_id, "provider": provider_key},
            )

    async def delete_measured_loudness(self, provider_mappings: Iterable[ProviderMapping]) -> None:
        """
        Delete the measured loudness of a track, keeping the loudness its tags or source supply.

        :param provider_mappings: The provider mappings of the track.
        """
        if not self._database_ready:
            return
        for mapping in provider_mappings:
            # analysis is stored under the domain or the instance id of the music source
            for provider_key in {mapping.provider_domain, mapping.provider_instance}:
                for table in (AA_TABLE_ANALYSIS, AA_TABLE_FAILURES):
                    await self.database.delete(
                        table,
                        {
                            "media_type": MediaType.TRACK.value,
                            "item_id": mapping.item_id,
                            "provider": provider_key,
                            "aa_provider_domain": LOUDNESS_ANALYSIS_DOMAIN,
                        },
                    )

    async def delete_supplied_loudness(self, provider_key: str) -> None:
        """
        Delete the loudness a music provider supplied for its items, that of their album included.

        Their measured loudness and all other analysis are kept.

        :param provider_key: Stored music-provider key (domain or instance_id). The instances
            of a streaming provider share their analysis under its domain.
        """
        await self.database.delete(
            AA_TABLE_ANALYSIS,
            {"provider": provider_key, "aa_provider_domain": PROVIDER_LOUDNESS_DOMAIN},
        )

    async def get_audio_analysis(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        media_type: MediaType = MediaType.TRACK,
        priority: tuple[str, ...] | None = None,
    ) -> AudioAnalysisData | None:
        """
        Get merged audio analysis data for a track.

        Only rows from currently available AA providers are included; the virtual
        provider_loudness domain is always included. Rows that fail to parse are
        deleted, so the track can be re-analyzed.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param media_type: The media type of the item.
        :param priority: AA provider domains the values must come from. When None, all
            available providers are merged latest-write-wins. With a single domain, only
            that provider's values are used. With multiple domains, only those are merged
            and the first-listed domain wins each per-field conflict. Use this when a field
            (e.g. loudness_integrated) is written by several providers with different
            semantics, so the authoritative source is selected.
        """
        if not self._database_ready:
            return None
        if (prov_key := self._analysis_provider_key(provider_instance_id_or_domain)) is None:
            return None
        rows = await self.database.get_rows_from_query(
            f"SELECT id, aa_provider_domain, CAST(header AS BLOB) AS header, payload "
            f"FROM {AA_TABLE_ANALYSIS} "
            "WHERE item_id = :item_id AND provider = :provider AND media_type = :media_type "
            "ORDER BY timestamp_created ASC",
            {
                "item_id": item_id,
                "provider": prov_key,
                "media_type": media_type.value,
            },
        )
        if not rows:
            return None

        available_aa_domains = self._available_aa_domains()
        unparsable_ids: list[Any] = []
        merged = _merged_from_rows(rows, available_aa_domains, priority, unparsable_ids)
        # corrupt rows would otherwise block re-analysis forever (their stored
        # analysis_version still gates new sessions), so drop them right away
        for row_id in unparsable_ids:
            await self.database.delete(AA_TABLE_ANALYSIS, {"id": row_id})
        if unparsable_ids:
            self.logger.info(
                "Deleted %d corrupt audio_analysis row(s) for %s/%s; "
                "the item is eligible for re-analysis",
                len(unparsable_ids),
                prov_key,
                item_id,
            )
        return merged

    async def get_track_audio_metadata(self, track: Track) -> AudioMetadata | None:
        """
        Return AudioMetadata (bpm, musical key, energy level) for a track, or None without analysis.

        Provider mappings are tried in the order playback would pick them; per field the
        Smart Fades AA provider is preferred over other AA providers.

        :param track: The track to look up stored analysis data for.
        """
        priority = TRACK_EXPORT_AA_PRIORITY
        for mapping in rank_provider_mappings(track.provider_mappings):
            analysis = await self.get_audio_analysis(
                mapping.item_id, mapping.provider_instance, priority=priority
            )
            if analysis is not None and (metadata := analysis.as_audio_metadata()) is not None:
                return metadata
        return None

    async def get_tracks_audio_metadata(
        self, tracks: Sequence[Track]
    ) -> list[AudioMetadata | None]:
        """
        Return AudioMetadata (bpm, musical key, energy level) for many tracks at once.

        Each entry matches what get_track_audio_metadata returns for that track. Only the
        scalars are read from the stored headers, in a few queries instead of one per track.

        :param tracks: The tracks to look up stored analysis data for.
        :returns: One entry per given track, in the same order; None where no analysis exists.
        """
        results: list[AudioMetadata | None] = []
        for copies in await self._get_tracks_analysis(tracks, TRACK_EXPORT_AA_PRIORITY):
            metadata: AudioMetadata | None = None
            for _, by_domain in copies:
                analysis = AudioAnalysisData()
                # lowest priority first, so the first-listed domain wins each field,
                # as in _merged_from_rows
                for domain in reversed(TRACK_EXPORT_AA_PRIORITY):
                    if (domain_analysis := by_domain.get(domain)) is not None:
                        analysis.update(domain_analysis)
                if (metadata := analysis.as_audio_metadata()) is not None:
                    break
            results.append(metadata)
        return results

    async def get_album_loudness(self, tracks: Sequence[Track]) -> float | None:
        """
        Return the integrated loudness of the stereo mix of an album from that of its tracks.

        Per track the value from tags or its provider wins over the measured one, as in
        playback. See album_loudness_from_tracks for how much of the album must be known.

        :param tracks: All tracks of the album.
        :returns: The loudness of the album in LUFS, or None when too little of it is known.
        """
        track_loudness: list[tuple[float | None, float | None]] = []
        for track, copies in zip(
            tracks,
            await self._get_tracks_analysis(tracks, LOUDNESS_PROVIDER_PRIORITY),
            strict=True,
        ):
            loudness = None
            for mapping, by_domain in copies:
                provided = by_domain.get(PROVIDER_LOUDNESS_DOMAIN)
                measured = by_domain.get(LOUDNESS_ANALYSIS_DOMAIN)
                loudness = stereo_mix_loudness(
                    provided.loudness_integrated if provided else None,
                    measured.loudness_integrated if measured else None,
                    mapping.audio_format.channels,
                )
                if loudness is not None:
                    break
            track_loudness.append((loudness, track.duration))
        return album_loudness_from_tracks(track_loudness)

    async def get_vocal_onset(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> float | None:
        """
        Return the second at which singing starts, from the stored analysis, or None when unknown.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param media_type: The media type of the item.
        """
        # imported here: the smart_fades package imports this module
        from music_assistant.controllers.streams.smart_fades.vocal import (  # noqa: PLC0415
            first_vocal_onset,
        )

        analysis = await self.get_audio_analysis(
            item_id, provider_instance_id_or_domain, media_type
        )
        return first_vocal_onset(analysis) if analysis is not None else None

    @api_command("audio_analysis/wave_form")
    async def get_wave_form(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> list[float] | None:
        """
        Return the RMS energy waveform for a track, or None when no analysis exists.

        The waveform is a fixed array of 1800 bins (normalized 0.0-1.0) evenly covering
        the track duration. Values come from the Smart Fades AA provider when available,
        falling back to any other AA provider that stored RMS energy.

        :param item_id: Provider-native item ID.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        """
        analysis = await self.get_audio_analysis(
            item_id,
            provider_instance_id_or_domain,
            priority=TRACK_EXPORT_AA_PRIORITY,
        )
        if analysis is None or analysis.rms_energy is None:
            return None
        return [float(value) for value in analysis.rms_energy]

    async def set_track_loudness(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        loudness: float,
        loudness_album: float | None = None,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Store track loudness measurement from an external source (tags, ReplayGain, etc).

        Persists the values under the virtual provider_loudness AA domain; during
        playback they take precedence over the builtin loudness measurement.

        The values are the loudness of the audio as the source carries it: that of a 5.1 or
        7.1 track in its own layout, not of its stereo mix.

        :param item_id: Provider-native item ID.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param loudness: Integrated track loudness in LUFS.
        :param loudness_album: Optional album-level integrated loudness in LUFS.
        :param media_type: The media type of the item.
        """
        if not self._database_ready:
            return
        if loudness is None or not isfinite(loudness) or loudness <= LOUDNESS_MEASUREMENT_MIN_LUFS:
            return
        if (
            loudness_album is None
            or not isfinite(loudness_album)
            or loudness_album <= LOUDNESS_MEASUREMENT_MIN_LUFS
        ):
            loudness_album = None
        analysis = AudioAnalysisData(
            loudness_integrated=loudness,
            loudness_album=loudness_album,
        )
        await self.set_audio_analysis(
            item_id=item_id,
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            aa_provider_domain=PROVIDER_LOUDNESS_DOMAIN,
            analysis=analysis,
            media_type=media_type,
        )

    def record_related_items(
        self,
        streamdetails: StreamDetails,
        media_item: PlayableMediaItemType | None,
    ) -> None:
        """
        Remember in the background which items a streamed item belongs to.

        Returns at once and never raises; see set_related_items.

        :param streamdetails: The stream details of the item.
        :param media_item: The media item the stream details were made for.
        """
        # the write runs as a task of its own, which logs its errors, so a stream start
        # never waits for the database nor fails on it
        self.mass.create_task(self.set_related_items(streamdetails, media_item))

    async def set_related_items(
        self,
        streamdetails: StreamDetails,
        media_item: PlayableMediaItemType | None,
    ) -> None:
        """
        Remember which items a streamed item belongs to.

        Every item belongs to its provider and its media type; a track also to its album
        and artists, a podcast episode to its podcast, when the media item carries them.
        Used for the loudness estimate of related items (see get_related_loudness).

        :param streamdetails: The stream details of the item.
        :param media_item: The media item the stream details were made for.
        """
        if not self._database_ready:
            return
        if (item_key := self._stream_item_key(streamdetails)) is None:
            return
        media_type, item_id, provider = item_key
        rows = [
            {
                "media_type": media_type.value,
                "item_id": item_id,
                "provider": provider,
                "relation": relation.value,
                "related_item_id": related_item_id,
                "related_provider": related_provider,
            }
            for relation, related_item_id, related_provider in self._related_item_keys(
                item_key, media_item
            )
        ]
        await self.database.upsert_many(AA_TABLE_RELATIONS, rows)

    async def get_related_loudness(
        self,
        streamdetails: StreamDetails,
        media_item: PlayableMediaItemType | None,
    ) -> RelatedLoudness | None:
        """
        Return a loudness estimate for an item from the loudness of related items.

        Meant for an item without a loudness value of its own. The first available basis
        wins: for a radio station its own loudness from an earlier play, the other tracks
        of its album, the tracks of its artists, the other episodes of its podcast, the
        other items of its provider, all other items of its media type. An estimate is the
        mean of a sample of at most RELATED_LOUDNESS_MAX_ROWS stored values; the last two
        need RELATED_LOUDNESS_MIN_MEASUREMENTS items in it.

        :param streamdetails: The stream details of the item.
        :param media_item: The media item the stream details were made for.
        :returns: The estimate, or None when no basis is available.
        """
        if not self._database_ready:
            return None
        if (item_key := self._stream_item_key(streamdetails)) is None:
            return None
        if streamdetails.media_type == MediaType.RADIO:
            station = await self.get_audio_analysis(
                streamdetails.item_id,
                streamdetails.provider,
                media_type=MediaType.RADIO,
                priority=LOUDNESS_PROVIDER_PRIORITY,
            )
            if station is not None and station.loudness_integrated is not None:
                return RelatedLoudness(station.loudness_integrated, RelatedLoudnessBasis.STATION, 1)
        related_keys = self._related_item_keys(item_key, media_item)
        for basis, min_items in (
            (RelatedLoudnessBasis.ALBUM, 1),
            (RelatedLoudnessBasis.ARTIST, 1),
            (RelatedLoudnessBasis.PODCAST, 1),
            (RelatedLoudnessBasis.PROVIDER, RELATED_LOUDNESS_MIN_MEASUREMENTS),
            (RelatedLoudnessBasis.MEDIA_TYPE, RELATED_LOUDNESS_MIN_MEASUREMENTS),
        ):
            keys = [(key[1], key[2]) for key in related_keys if key[0] == basis]
            if not keys:
                continue
            estimate = await self._get_related_items_loudness(item_key, basis, keys)
            if estimate is not None and estimate.sample_count >= min_items:
                return estimate
        return None

    async def seed_related_loudness(self) -> None:
        """
        Record the provider and media type relations of the items measured so far, once.

        Never raises: a seed that fails is logged, and the relations then fill by playing.
        """
        if not self._database_ready:
            return
        try:
            if await self.database.get_row(AA_TABLE_SETTINGS, {"key": RELATED_LOUDNESS_SEEDED_KEY}):
                return
            domain_params = {
                f"domain{i}": domain for i, domain in enumerate(LOUDNESS_PROVIDER_PRIORITY)
            }
            # reads only the unique index of the analysis table, never its rows
            await self.database.execute(
                f"INSERT OR IGNORE INTO {AA_TABLE_RELATIONS}"
                "(media_type, item_id, provider, relation, related_item_id, related_provider) "
                "WITH items AS (SELECT DISTINCT media_type, item_id, provider "
                f"FROM {AA_TABLE_ANALYSIS} WHERE aa_provider_domain IN "
                f"({','.join(f':{name}' for name in domain_params)})) "
                "SELECT media_type, item_id, provider, :provider_relation, media_type, provider "
                "FROM items UNION ALL "
                "SELECT media_type, item_id, provider, :media_type_relation, media_type, '' "
                "FROM items",
                {
                    **domain_params,
                    "provider_relation": RelatedLoudnessBasis.PROVIDER.value,
                    "media_type_relation": RelatedLoudnessBasis.MEDIA_TYPE.value,
                },
            )
            await self.database.insert_or_replace(
                AA_TABLE_SETTINGS,
                {"key": RELATED_LOUDNESS_SEEDED_KEY, "value": "1", "type": "str"},
            )
        except Exception as err:  # noqa: BLE001 - a failed seed only means the relations fill by playing
            self.logger.warning("Could not record the relations of measured items: %s", err)

    def get_running_loudness(self, streamdetails: StreamDetails) -> tuple[float, float] | None:
        """
        Return the loudness of what the analysis of an item that plays has measured so far.

        :param streamdetails: The stream details of the item.
        :returns: The integrated loudness in LUFS and the seconds of audio it covers, or None
            when no loudness measurement of the item runs.
        """
        if streamdetails.media_type == MediaType.RADIO:
            radio = self._radio_analyses.get(streamdetails.uri)
            session_key = radio.session_key if radio is not None else None
        else:
            session_key = streamdetails.uri
        if session_key is None:
            return None
        for prov_id in self._active_sessions.get(session_key, ()):
            provider = self.mass.get_provider(prov_id)
            if isinstance(provider, AudioAnalysisProvider) and (
                running := provider.running_loudness(session_key)
            ):
                return running
        return None

    async def get_extra_data_for_album_tracks(
        self,
        track_item_ids: list[str],
        provider_instance_id_or_domain: str,
        aa_provider_domain: str,
    ) -> list[dict[str, Any]]:
        """
        Return one AA provider's ``extra_data`` for each given track that has one.

        :param track_item_ids: Provider-native track IDs to look up.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param aa_provider_domain: Domain of the AA provider whose rows to fetch.
        """
        if not self._database_ready:
            return []
        if not track_item_ids:
            return []
        prov_key = self._analysis_provider_key(provider_instance_id_or_domain)
        if prov_key is None:
            return []

        placeholders = ",".join(f":id{i}" for i in range(len(track_item_ids)))
        params: dict[str, Any] = {f"id{i}": tid for i, tid in enumerate(track_item_ids)}
        params["provider"] = prov_key
        params["domain"] = aa_provider_domain
        params["media_type"] = MediaType.TRACK.value

        query = (
            # fetch the header as blob: the sqlite driver raises on corrupt non-UTF-8
            # TEXT, and the codec reads bytes just as well
            f"SELECT CAST(header AS BLOB) AS header FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :domain "
            f"AND media_type = :media_type "
            f"AND provider = :provider "
            f"AND item_id IN ({placeholders})"
        )
        rows = await self.database.get_rows_from_query(query, params, limit=len(track_item_ids))

        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                extra = decode_extra_data(row["header"])
            except ValueError, TypeError:
                continue
            if extra is not None:
                results.append(extra)
        return results

    async def get_audio_analysis_version(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> int | None:
        """
        Get the stored analysis version for a specific AA provider and track.

        :param item_id: Provider-native item ID from streamdetails.item_id.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param aa_provider_domain: Domain of the AA provider.
        :param media_type: The media type of the item.
        """
        self._require_database()
        prov_key = self._analysis_provider_key(provider_instance_id_or_domain)
        if prov_key is None:
            return None
        rows = await self.database.get_rows_from_query(
            f"SELECT analysis_version FROM {AA_TABLE_ANALYSIS} "
            "WHERE item_id = :item_id AND provider = :provider "
            "AND aa_provider_domain = :aa_provider_domain AND media_type = :media_type",
            {
                "item_id": item_id,
                "provider": prov_key,
                "aa_provider_domain": aa_provider_domain,
                "media_type": media_type.value,
            },
            limit=1,
        )
        if not rows:
            return None
        return int(rows[0]["analysis_version"])

    async def get_audio_analysis_count(
        self,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> int:
        """
        Count audio_analysis rows for a given aa_provider_domain.

        :param aa_provider_domain: Domain of the AA provider whose rows to count.
        :param media_type: The media type to count rows for.
        """
        self._require_database()
        return await self.database.get_count_from_query(
            f"SELECT id FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :aa_provider_domain AND media_type = :media_type",
            {"aa_provider_domain": aa_provider_domain, "media_type": media_type.value},
        )

    async def get_audio_analysis_count_and_latest_id(
        self,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> tuple[int, int]:
        """
        Return the number of stored analyses and the id of the most recently stored one.

        The id is 0 when there are none. It changes with every analysis that is stored, also
        when that replaces an older one of the same item and the number stays the same.

        :param aa_provider_domain: Domain of the AA provider whose rows to look at.
        :param media_type: The media type to filter rows by.
        """
        self._require_database()
        rows = await self.database.get_rows_from_query(
            f"SELECT COUNT(*) AS row_count, MAX(id) AS latest_id FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :aa_provider_domain AND media_type = :media_type",
            {"aa_provider_domain": aa_provider_domain, "media_type": media_type.value},
            limit=1,
        )
        return int(rows[0]["row_count"]), int(rows[0]["latest_id"] or 0)

    async def iter_audio_analysis_ids(
        self,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> AsyncGenerator[tuple[str, str, int]]:
        """
        Yield (item_id, provider, id) of every stored analysis, without reading the analysis.

        An analysis that replaces an older one of the same item has a new id.

        :param aa_provider_domain: Domain of the AA provider whose rows to yield.
        :param media_type: The media type to filter rows by.
        """
        self._require_database()
        async for row in self.database.iter_rows_from_query(
            f"SELECT item_id, provider, id FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :aa_provider_domain AND media_type = :media_type",
            {"aa_provider_domain": aa_provider_domain, "media_type": media_type.value},
        ):
            yield row["item_id"], row["provider"], row["id"]

    async def iter_audio_analysis_rows(
        self,
        aa_provider_domain: str,
        media_type: MediaType = MediaType.TRACK,
        *,
        analysis_ids: Collection[int] | None = None,
    ) -> AsyncGenerator[Mapping[str, Any]]:
        """
        Stream audio_analysis rows for a given aa_provider_domain.

        Rows carry the stored record as its ``header``/``payload`` pair; use
        :func:`_parse_row` to turn one into an AudioAnalysisData.

        :param aa_provider_domain: Domain of the AA provider whose rows to yield.
        :param media_type: The media type to filter rows by.
        :param analysis_ids: Yield only the rows with these ids (see
            :meth:`iter_audio_analysis_ids`). None yields them all.
        """
        self._require_database()
        # fetch the header as blob: the sqlite driver raises OperationalError on corrupt
        # non-UTF-8 TEXT, which would abort the whole scan; decode() takes str or bytes
        query = (
            f"SELECT id, media_type, item_id, provider, aa_provider_domain, "
            f"CAST(header AS BLOB) AS header, payload, analysis_version, timestamp_created "
            f"FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :aa_provider_domain AND media_type = :media_type"
        )
        params = {"aa_provider_domain": aa_provider_domain, "media_type": media_type.value}
        if analysis_ids is None:
            async for row in self.database.iter_rows_from_query(query, params):
                yield row
            return
        for batch in batched(analysis_ids, _ANALYSIS_ROWS_BATCH_SIZE, strict=False):
            async for row in self.database.iter_rows_from_query(
                f"{query} AND id IN :batch", {**params, "batch": batch}
            ):
                yield row

    async def iter_merged_audio_analysis_rows(
        self,
        primary_aa_domain: str,
        media_type: MediaType = MediaType.TRACK,
        priority: tuple[str, ...] | None = None,
        *,
        arrays: Collection[str] | None = None,
    ) -> AsyncGenerator[tuple[str, str, AudioAnalysisData]]:
        """
        Yield one merged AudioAnalysisData per track present in primary_aa_domain.

        Unlike get_audio_analysis, the music provider need not be loaded — rows
        are merged purely from the database, gated on AA-provider availability
        (the virtual provider_loudness domain always passes this gate). Used by
        bulk consumers (e.g. similarity index rebuild).

        Rows are streamed and grouped on the fly: only the rows for the
        currently-folding (item_id, provider) pair are held in memory at once,
        so peak memory is proportional to one track, not the whole library.

        If primary_aa_domain is not currently available, no rows can satisfy
        the availability gate and the generator yields nothing (a WARNING is
        logged so callers can distinguish "offline" from "empty").

        :param primary_aa_domain: AA provider domain that defines the universe of
            tracks to yield. Only (item_id, provider) pairs with at least one
            row in this domain are emitted.
        :param media_type: The media type to filter on.
        :param priority: AA provider domains the merged values must come from, first-listed
            wins per-field conflicts (see get_audio_analysis). When None, all available
            providers are merged latest-write-wins.
        :param arrays: The array fields to unpack; every other array field is left None on
            the yielded records. None unpacks them all. A consumer that needs only a few
            arrays saves most of the decode work of a fully analysed track.
        """
        self._require_database()
        available_aa_domains = self._available_aa_domains()
        if primary_aa_domain not in available_aa_domains:
            LOGGER.warning(
                "iter_merged_audio_analysis_rows called with offline primary AA domain "
                "%r; yielding no rows. Available domains: %s",
                primary_aa_domain,
                sorted(available_aa_domains),
            )
            return
        # EXISTS subquery scopes to the primary domain's universe at the DB level;
        # ORDER BY (item_id, provider, ts) lets us fold each track in one streaming pass.
        query = (
            f"SELECT item_id, provider, aa_provider_domain, "
            # fetch the header as blob: the sqlite driver raises OperationalError on corrupt
            # non-UTF-8 TEXT; bytes let _parse_row skip just the bad row
            f"CAST(aa1.header AS BLOB) AS header, aa1.payload AS payload, id "
            f"FROM {AA_TABLE_ANALYSIS} aa1 "
            f"WHERE aa1.media_type = :media_type "
            f"AND EXISTS ("
            f"    SELECT 1 FROM {AA_TABLE_ANALYSIS} aa2 "
            f"    WHERE aa2.item_id = aa1.item_id "
            f"    AND aa2.provider = aa1.provider "
            f"    AND aa2.aa_provider_domain = :primary_aa_domain "
            f"    AND aa2.media_type = :media_type"
            f") "
            f"ORDER BY aa1.item_id, aa1.provider, aa1.timestamp_created ASC"
        )
        current_key: tuple[str, str] | None = None
        current_group: list[Mapping[str, Any]] = []
        async for row in self.database.iter_rows_from_query(
            query,
            {"media_type": media_type.value, "primary_aa_domain": primary_aa_domain},
        ):
            key = (row["item_id"], row["provider"])
            if current_key is not None and key != current_key:
                merged = _merged_from_rows(
                    current_group, available_aa_domains, priority, arrays=arrays
                )
                if merged is not None:
                    yield (*current_key, merged)
                current_group = []
            current_key = key
            current_group.append(row)
        if current_key is not None:
            merged = _merged_from_rows(current_group, available_aa_domains, priority, arrays=arrays)
            if merged is not None:
                yield (*current_key, merged)

    @api_command("audio_analysis/coverage", required_scope=Scope.SYSTEM_MANAGE)
    async def get_coverage(self, aa_domain: str) -> AudioAnalysisCoverage:
        """
        Return analysis-coverage health counts for an AA provider.

        :param aa_domain: AA provider domain to query.
        :returns: Counts where ``pending`` reflects filesystem-source tracks only;
            streaming-provider tracks are never considered for background analysis
            and are excluded.
        """
        self._require_database()
        provider = self.mass.get_provider(
            aa_domain,
            provider_type=AudioAnalysisProvider,  # type: ignore[type-abstract]
        )
        if provider is None:
            raise ProviderUnavailableError(f"{aa_domain} is not available")
        if MediaType.TRACK not in provider.media_types:
            return AudioAnalysisCoverage(
                analyzed=0, pending=0, stale_version=0, analysis_version=provider.analysis_version
            )

        analyzed = await self.get_audio_analysis_count(aa_domain)
        pending = await self._count_candidates_missing_analysis(
            aa_domain, provider.analysis_version
        )
        # NULL analysis_version (pre-versioning rows) is treated as stale: SQLite
        # evaluates `NULL < N` as NULL (falsy), so it must be matched explicitly.
        stale_query = (
            f"SELECT id FROM {AA_TABLE_ANALYSIS} "
            f"WHERE aa_provider_domain = :aa_domain "
            f"  AND media_type = :media_type "
            f"  AND (analysis_version IS NULL OR analysis_version < :current_version)"
        )
        stale_version = await self.database.get_count_from_query(
            stale_query,
            {
                "aa_domain": aa_domain,
                "media_type": MediaType.TRACK.value,
                "current_version": provider.analysis_version,
            },
        )
        return AudioAnalysisCoverage(
            analyzed=analyzed,
            pending=pending,
            stale_version=stale_version,
            analysis_version=provider.analysis_version,
        )

    @api_command("audio_analysis/failures", required_scope=Scope.SYSTEM_MANAGE)
    async def get_failures(self, aa_domain: str | None = None) -> list[dict[str, Any]]:
        """
        Return recorded analysis failures, optionally filtered by AA provider domain.

        :param aa_domain: When given, only failures for this AA provider domain are returned.
        """
        self._require_database()
        match = {"aa_provider_domain": aa_domain} if aa_domain is not None else None
        rows = await self.database.get_rows(AA_TABLE_FAILURES, match, limit=0)
        return [
            {
                "item_id": r["item_id"],
                "provider": r["provider"],
                "aa_provider_domain": r["aa_provider_domain"],
                "reason": r["reason"],
                "next_retry": r["next_retry"],
                "timestamp_created": r["timestamp_created"],
            }
            for r in rows
        ]

    @api_command("audio_analysis/failures/clear", required_scope=Scope.SYSTEM_MANAGE)
    async def clear_failures(
        self,
        item_id: str | None = None,
        provider: str | None = None,
        aa_domain: str | None = None,
    ) -> int:
        """
        Delete recorded failures matching the given filters; returns the number deleted.

        At least one filter is required; a call with all filters None deletes nothing.

        :param item_id: Provider-native item ID to clear.
        :param provider: Stored music-provider key (domain or instance_id) to clear.
        :param aa_domain: AA provider domain to clear.
        """
        self._require_database()
        match: dict[str, Any] = {}
        if item_id is not None:
            match["item_id"] = item_id
        if provider is not None:
            match["provider"] = provider
        if aa_domain is not None:
            match["aa_provider_domain"] = aa_domain
        if not match:
            return 0
        rows = await self.database.get_rows(AA_TABLE_FAILURES, match, limit=0)
        count = len(rows)
        if count:
            await self.database.delete(AA_TABLE_FAILURES, match)
        return count

    async def _run_nightly_scan(self) -> None:
        """Run the nightly scan, once a scan for the analysis workers that runs has made room."""
        # the nightly scan does all that a scan for the workers does, so that one ends for it
        self._nightly_scan_waits = True
        try:
            await self._scan_lock.acquire()
        finally:
            self._nightly_scan_waits = False
        try:
            await self._run_background_scan()
        finally:
            self._scan_lock.release()

    def _schedule_worker_scan(self) -> None:
        """Start a scan for the analysis workers once the settle time has passed."""
        self.mass.call_later(
            WORKER_SCAN_SETTLE_SECONDS,
            self._start_worker_scan,
            task_id=f"{WORKER_SCAN_TASK_ID}_settle",
        )

    def _start_worker_scan(self) -> None:
        """Start a scan for the analysis workers, or try again later while a scan runs."""
        if self._scan_lock.locked():
            self._schedule_worker_scan()
            return
        self.mass.tasks.run_background_task(
            name="Audio analysis — scan of local files on an analysis worker",
            handler=self._run_worker_scan,
            task_id=WORKER_SCAN_TASK_ID,
            metadata={"task_domain": "audio_analysis"},
        )

    async def _run_worker_scan(self) -> None:
        """Run a scan for the analysis workers, unless a scan started while this one was queued."""
        if self._scan_lock.locked():
            return
        async with self._scan_lock:
            await self._run_background_scan(on_workers_only=True)

    async def _run_background_scan(self, on_workers_only: bool = False) -> None:
        """
        Run the scan as decode-once-fan-out streaming over candidate tracks.

        :param on_workers_only: Scan only for the providers a connected analysis worker runs,
            and analyze nothing on this server.
        """
        # a provider that a connected worker runs goes to that worker. Without such a worker
        # this server analyses for it, unless it cannot or the scan is for the workers.
        providers = [
            p
            for p in self.providers
            if MediaType.TRACK in p.media_types
            and (self._runs_on_worker(p) or (p.analyses_locally and not on_workers_only))
        ]
        if not providers:
            return

        provider_versions = {p.domain: p.analysis_version for p in providers}
        candidates = await self._find_candidates_missing_analysis(provider_versions, limit=0)
        if not candidates:
            return

        scan_started = time.monotonic()
        scan = _BackgroundScan(
            providers={p.domain: p for p in providers},
            on_workers_only=on_workers_only,
            deadline=scan_started + BACKGROUND_SCAN_RUN_BUDGET_SECONDS,
        )
        self.logger.info(
            "Background analysis (streaming): %d track(s) pending across %d provider(s); "
            "run budget %.1fh",
            len(candidates),
            len(providers),
            BACKGROUND_SCAN_RUN_BUDGET_SECONDS / 3600,
        )

        if on_workers := {p.domain for p in providers if self._runs_on_worker(p)}:
            for candidate in candidates:
                waits = not on_workers.isdisjoint(candidate["missing_domains"])
                (scan.for_workers if waits else scan.pending).append(candidate)
                await asyncio.sleep(0)
        else:
            scan.pending.extend(candidates)

        speed = self._get_analysis_speed()
        self._apply_analysis_step_cap(speed)
        try:
            # a lane ends when it has no track left, and the other can hand it one after that:
            # a track goes to a worker that connects, and back to the server when it leaves
            while (scan.pending or scan.for_workers) and self._scan_goes_on(scan):
                lanes: list[Coroutine[Any, Any, None]] = []
                if scan.pending:
                    track_count = self._get_scan_track_count(speed, playing=False)
                    lanes += [self._scan_on_server(scan, index) for index in range(track_count)]
                if scan.for_workers:
                    lanes.append(self._scan_on_workers(scan))
                await asyncio.gather(*lanes)
        finally:
            self._apply_analysis_step_cap(AnalysisSpeed.BALANCED)

        # Whatever was never pulled is left for the next run: the run budget cut it short, a
        # nightly scan took over or the analysis workers left.
        deferred = len(scan.pending) + len(scan.for_workers) + scan.left_by_workers

        elapsed = time.monotonic() - scan_started
        if deferred:
            self.logger.info(
                "Background analysis: ended early "
                "(%d processed, %d deferred to next run, %.1fs elapsed)",
                scan.processed,
                deferred,
                elapsed,
            )
        else:
            self.logger.info(
                "Background analysis: complete (%d candidates processed in %.1fs)",
                scan.processed,
                elapsed,
            )

    def _scan_goes_on(self, scan: _BackgroundScan) -> bool:
        """Return whether a background scan may start another track."""
        # only a scan for the workers runs while a nightly scan waits
        return time.monotonic() < scan.deadline and not self._nightly_scan_waits

    async def _scan_on_server(self, scan: _BackgroundScan, index: int) -> None:
        """
        Run the tracks of a background scan for this server, one after the other.

        :param scan: The run of the scan.
        :param index: The number of this worker among those of the scan, from 0.
        """
        while scan.pending and time.monotonic() < scan.deadline:
            # the workers beyond the number of tracks that fits now wait between two tracks
            if index >= self._get_scan_track_count(
                self._get_analysis_speed(), playing=self.playback_active()
            ):
                await asyncio.sleep(BACKGROUND_SCAN_WORKER_RECHECK_SECONDS)
            else:
                await self._scan_track(scan, scan.pending.popleft())
                # a skipped candidate returns without suspending
                await asyncio.sleep(0)

    async def _scan_on_workers(self, scan: _BackgroundScan) -> None:
        """
        Run the tracks of a background scan for the analysis workers, one on every free link.

        :param scan: The run of the scan.
        """
        async with asyncio.TaskGroup() as tracks:
            while scan.for_workers and self._scan_goes_on(scan):
                candidate = scan.for_workers.popleft()
                providers, on_worker = self._get_scan_offer(scan, candidate)
                if not on_worker:
                    # no worker is left for this track: the server does what it can of it
                    if providers:
                        scan.pending.append(candidate)
                    else:
                        scan.left_by_workers += 1
                elif (streamdetails := await self._get_scan_stream_details(candidate)) is not None:
                    # the wait for a free link is what paces this loop
                    link = await self.worker_pool.reserve(streamdetails.uri, on_worker)
                    if link is not None and self._scan_goes_on(scan):
                        tracks.create_task(
                            self._scan_track_on_link(scan, streamdetails, providers, link)
                        )
                    else:
                        # the workers left during the wait, or the scan ended in it
                        scan.for_workers.appendleft(candidate)
                        if link is not None:
                            self.worker_pool.release(link)
                # a candidate that is passed over returns without suspending
                await asyncio.sleep(0)

    async def _scan_track(self, scan: _BackgroundScan, candidate: dict[str, Any]) -> None:
        """
        Run a candidate track of a background scan on this server.

        :param scan: The run of the scan.
        :param candidate: The track, as _find_candidates_missing_analysis returns it.
        """
        providers_for_track, on_worker = self._get_scan_offer(scan, candidate)
        if on_worker:
            # a worker that runs it connected after the scan started
            scan.for_workers.append(candidate)
            return
        if not providers_for_track:
            return
        if (streamdetails := await self._get_scan_stream_details(candidate)) is None:
            return

        await self._run_background_streaming_for_track(
            streamdetails,
            providers_for_track,
        )
        scan.processed += 1

    async def _scan_track_on_link(
        self,
        scan: _BackgroundScan,
        streamdetails: StreamDetails,
        providers: list[AudioAnalysisProvider],
        link: WorkerConnection,
    ) -> None:
        """
        Run a track of a background scan for which a link of an analysis worker is reserved.

        :param scan: The run of the scan.
        :param streamdetails: Stream details of the track.
        :param providers: The providers to offer the track to.
        :param link: The reserved link.
        """
        try:
            await self._run_background_streaming_for_track(
                streamdetails,
                providers,
                # a scan for the workers analyzes nothing here, whichever worker is left
                on_worker=[
                    p.domain for p in providers if scan.on_workers_only or self._runs_on_worker(p)
                ],
                task_id=WORKER_SCAN_TASK_ID if scan.on_workers_only else BACKGROUND_SCAN_TASK_ID,
            )
            scan.processed += 1
        finally:
            # a link that no provider joined is free for the next track
            self.worker_pool.release(link)

    def _get_scan_offer(
        self, scan: _BackgroundScan, candidate: dict[str, Any]
    ) -> tuple[list[AudioAnalysisProvider], dict[str, int]]:
        """
        Return the providers a background scan offers a candidate track to right now.

        :param scan: The run of the scan.
        :param candidate: The track, as _find_candidates_missing_analysis returns it.
        :returns: The providers, and the analysis_version per domain of those among them
            that go to an analysis worker.
        """
        providers: list[AudioAnalysisProvider] = []
        on_worker: dict[str, int] = {}
        for domain in candidate["missing_domains"]:
            provider = scan.providers.get(domain)
            if provider is None or not provider.available:
                continue
            if self._runs_on_worker(provider):
                on_worker[domain] = provider.analysis_version
            elif not provider.analyses_locally or scan.on_workers_only:
                continue
            providers.append(provider)
        return providers, on_worker

    def _runs_on_worker(self, provider: AudioAnalysisProvider) -> bool:
        """Return whether a connected analysis worker runs a provider as this server does."""
        return provider.takes_analysis_audio and self.worker_pool.runs(
            provider.domain, provider.analysis_version
        )

    async def _get_scan_stream_details(self, candidate: dict[str, Any]) -> StreamDetails | None:
        """
        Return the stream details of a candidate track, None when it is no local file to scan.

        :param candidate: The track, as _find_candidates_missing_analysis returns it.
        """
        item_id = candidate["item_id"]
        provider_instance = candidate["provider_instance"]

        music_prov = self.mass.get_provider(provider_instance, provider_type=MusicProvider)
        if music_prov is None or not music_prov.available:
            self.logger.debug(
                "Skipping %s: music provider %s unavailable", item_id, provider_instance
            )
            return None

        try:
            streamdetails = await music_prov.get_stream_details(item_id, MediaType.TRACK)
        except Exception as err:  # noqa: BLE001 - see the comment below
            # Provider method with an open-ended failure surface; any failure
            # just skips this scan candidate.
            self.logger.debug("Skipping %s: stream details failed: %s", item_id, err)
            return None

        if streamdetails.stream_type != StreamType.LOCAL_FILE:
            return None
        if not isinstance(streamdetails.path, str) or not streamdetails.path:
            return None
        return streamdetails

    async def _run_background_streaming_for_track(
        self,
        streamdetails: StreamDetails,
        providers: list[AudioAnalysisProvider],
        on_worker: Collection[str] = (),
        task_id: str = BACKGROUND_SCAN_TASK_ID,
    ) -> None:
        """
        Run a single track through the streaming pipeline using ffmpeg as the source.

        :param streamdetails: Stream details for the track being analyzed.
        :param providers: Audio analysis providers to dispatch chunks to.
        :param on_worker: Domains of the providers that decline the track when no analysis
            worker takes it.
        :param task_id: The task of the scan, which a failure of the track is recorded on.
        """
        session_key = streamdetails.uri
        if session_key in self._active_sessions:
            self.logger.debug(
                "Background streaming: session already active for %s, skipping", session_key
            )
            return

        # Floor at the fixed budget so short tracks keep ffmpeg-startup headroom.
        timeout_seconds = max(
            BACKGROUND_PER_TRACK_TIMEOUT_SECONDS,
            int((streamdetails.duration or 0) * BACKGROUND_PER_TRACK_TIMEOUT_DURATION_MULTIPLIER),
        )

        try:
            await asyncio.wait_for(
                self._run_background_streaming_inner(
                    session_key, streamdetails, providers, on_worker=on_worker
                ),
                timeout=timeout_seconds,
            )
        except asyncio.CancelledError:
            # CancelledError inherits from BaseException — the broad except below
            # does not catch it. Clean up the session, then re-raise.
            self.logger.debug("Background analysis cancelled for %s", session_key)
            self._cancel_providers(session_key)
            raise
        except TimeoutError:
            self.logger.warning(
                "Background analysis exceeded %ds budget for %s, skipping",
                timeout_seconds,
                session_key,
            )
            self._cancel_providers(session_key)
            self.mass.tasks.add_task_failure(
                task_id,
                f"Timed out after {timeout_seconds}s: {session_key}",
            )
        except Exception as err:  # noqa: BLE001 - the background scan must go on with the next item
            self.logger.warning("Background analysis failed for %s: %s", session_key, err)
            self._cancel_providers(session_key)
            self.mass.tasks.add_task_failure(
                task_id,
                f"Failed: {session_key}: {err}",
            )

    async def _run_background_streaming_inner(
        self,
        session_key: str,
        streamdetails: StreamDetails,
        providers: list[AudioAnalysisProvider],
        on_worker: Collection[str] = (),
    ) -> None:
        """
        Inner body of _run_background_streaming_for_track, wrapped by wait_for.

        :param session_key: Active-session key for this track.
        :param streamdetails: Stream details for the track being analyzed.
        :param providers: Audio analysis providers to dispatch chunks to.
        :param on_worker: Domains of the providers that decline the track when no analysis
            worker takes it.
        """
        if not isinstance(streamdetails.path, str) or not streamdetails.path:
            return

        # Override content_type so ffmpeg decodes rather than re-muxing the source codec.
        source_bit_depth = streamdetails.audio_format.bit_depth
        pcm_format = dataclasses.replace(
            streamdetails.audio_format,
            content_type=ContentType.from_bit_depth(source_bit_depth),
            bit_depth=pcm_container_bit_depth(source_bit_depth),
            # a surround file is measured on the same stereo mix as during its playback
            channels=min(streamdetails.audio_format.channels, 2),
        )

        with lowered_process_priority(ANALYSIS_THREAD_NICE):
            accepted = await self._start_analysis_on_providers(
                session_key, streamdetails, pcm_format, providers, on_worker=on_worker
            )
        if not accepted:
            self.logger.debug("No providers accepted background analysis for %s", session_key)
            return
        self._active_sessions[session_key] = accepted

        audio_source = self.mass.streams.audio.get_media_stream(streamdetails, pcm_format)
        last_dispatch: float | None = None
        # the first read starts the decoder. Finalizing is left out, as the updates it sends
        # can start work for playback.
        with lowered_process_priority(ANALYSIS_THREAD_NICE):
            # aclosing guarantees the source (and any provider stream slot it holds)
            # is released promptly when the loop breaks out early
            async with contextlib.aclosing(audio_source):
                async for chunk in audio_source:
                    if session_key not in self._active_sessions:
                        # all providers evicted — bail early
                        break
                    if last_dispatch is not None:
                        await self._pace_background_scan(last_dispatch)
                    await self._distribute_chunk(
                        session_key, chunk, max_interval=CHUNK_HANG_GUARD_SECONDS
                    )
                    last_dispatch = time.monotonic()
        if session_key in self._active_sessions:
            self._finalize_providers(session_key)

    async def _pace_background_scan(self, last_dispatch: float) -> None:
        """
        Rest before the next second of a scanned track, as the analysis speed asks.

        :param last_dispatch: Monotonic time at which the previous second was analyzed.
        """
        speed, playing = self._get_analysis_speed(), self.playback_active()
        if speed == AnalysisSpeed.FAST and not playing:
            self._scan_budget = None
            return
        rest = last_dispatch + BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR - time.monotonic()
        core_share = BACKGROUND_SCAN_CORE_SHARES.get((speed, playing))
        if core_share is None:
            self._scan_budget = None
        else:
            cores = self._cpu_count() * core_share
            if self._scan_budget is None or self._scan_budget.cores != cores:
                # a budget starts from zero, so the time before it is not made up for
                self._scan_budget = ProcessorBudget(cores)
            # other work of the server can use up the budget for a long time: the scan then
            # goes on at its slowest pace, which its per-track timeout allows for
            rest = min(rest, await self._scan_budget.get_rest_seconds())
        if rest > 0:
            await asyncio.sleep(rest)

    def _available_filesystem_domains(self) -> tuple[str, ...]:
        """Return configured filesystem provider domains that are currently available."""
        return tuple(
            domain
            for domain in FILESYSTEM_PROVIDER_DOMAINS
            if any(p.domain == domain and p.available for p in self.mass.providers)
        )

    async def _find_candidates_missing_analysis(
        self,
        aa_provider_versions: Mapping[str, int],
        limit: int,
    ) -> list[dict[str, Any]]:
        """
        Return tracks that need (re)analysis for one or more AA providers.

        Tracks without a known artist (their only artist is ``UNKNOWN_ARTIST``) come first.

        A track is a candidate for a given AA provider domain when it has no analysis row for
        that domain, when its stored row predates the provider's current analysis_version (a
        NULL stored version, from pre-versioning rows, is also treated as stale), and when no
        blocking failure row exists (a failure at the current-or-newer analysis_version whose
        retry is NULL or still in the future). A track with loudness from its source is no
        loudness_analysis candidate, as that provider does not measure it. The version check
        mirrors the per-track gate in AudioAnalysisProvider.start_analysis so a provider bumping
        its analysis_version triggers a background re-scan.

        :param aa_provider_versions: Mapping of AA provider domain to the provider's current
            analysis_version.
        :param limit: Maximum number of candidate rows to return (0 for no limit).
        :returns: Rows {item_id, provider_instance, missing_domains} where missing_domains
            lists the AA provider domains needing analysis.
        """
        if not aa_provider_versions:
            return []

        filesystem_domains = self._available_filesystem_domains()
        if not filesystem_domains:
            return []

        # CROSS JOIN (track x possible domain), keep pairs with no up-to-date analysis row and
        # no blocking failure row, then GROUP_CONCAT the missing domains per track. An analysis
        # row counts as up-to-date only when its analysis_version is non-NULL and >= the
        # provider's current version, so missing and stale-version rows both surface.
        aa_domains = list(aa_provider_versions)
        aa_select_terms = " UNION ALL ".join(
            f"SELECT :aa_{i} AS aa_provider_domain, :ver_{i} AS current_version"
            for i in range(len(aa_domains))
        )
        params: dict[str, Any] = {
            "media_type": MediaType.TRACK.value,
            "now": int(utc_timestamp()),
            "loudness_domain": LOUDNESS_ANALYSIS_DOMAIN,
            "provider_loudness_domain": PROVIDER_LOUDNESS_DOMAIN,
            **{f"aa_{i}": d for i, d in enumerate(aa_domains)},
            **{f"ver_{i}": aa_provider_versions[d] for i, d in enumerate(aa_domains)},
        }
        # The NOT EXISTS gate only counts an analysis row as up-to-date when its
        # analysis_version is non-NULL and >= the provider's current version, so
        # missing rows and stale-version rows both surface as candidates.
        query = (
            f"SELECT pm.provider_item_id AS item_id, "
            f"       pm.provider_instance AS provider_instance, "
            f"       GROUP_CONCAT(possible.aa_provider_domain) AS missing_domains "
            f"FROM temp.{_CANDIDATE_TRACKS_TABLE} pm "
            f"CROSS JOIN ({aa_select_terms}) possible "
            f"WHERE NOT EXISTS ("
            f"    SELECT 1 FROM {AA_TABLE_ANALYSIS} an "
            f"    WHERE an.item_id = pm.provider_item_id "
            f"      AND an.provider = pm.provider_instance "
            f"      AND an.aa_provider_domain = possible.aa_provider_domain "
            f"      AND an.media_type = :media_type "
            f"      AND an.analysis_version IS NOT NULL "
            f"      AND an.analysis_version >= possible.current_version"
            f"  ) "
            f"  AND NOT EXISTS ("
            f"    SELECT 1 FROM {AA_TABLE_FAILURES} f "
            f"    WHERE f.item_id = pm.provider_item_id "
            f"      AND f.provider = pm.provider_instance "
            f"      AND f.aa_provider_domain = possible.aa_provider_domain "
            f"      AND f.media_type = :media_type "
            f"      AND f.analysis_version >= possible.current_version "
            f"      AND (f.next_retry IS NULL OR f.next_retry > :now)"
            f"  ) "
            f"  AND {_SKIP_PROVIDER_LOUDNESS_FILTER.format(domain='possible.aa_provider_domain')} "
            f"GROUP BY pm.provider_item_id, pm.provider_instance "
            f"ORDER BY pm.unknown_artist DESC, pm.provider_item_id, pm.provider_instance"
        )
        async with self._filesystem_track_keys(filesystem_domains):
            rows = await self.database.get_rows_from_query(query, params, limit=limit)
        results: list[dict[str, Any]] = []
        for r in rows:
            missing_raw = r["missing_domains"]
            if not missing_raw:
                continue
            results.append(
                {
                    "item_id": str(r["item_id"]),
                    "provider_instance": str(r["provider_instance"]),
                    "missing_domains": sorted(set(missing_raw.split(","))),
                }
            )
        return results

    async def _count_candidates_missing_analysis(self, aa_domain: str, current_version: int) -> int:
        """Count filesystem candidate tracks lacking a current analysis row or blocking failure."""
        filesystem_domains = self._available_filesystem_domains()
        if not filesystem_domains:
            return 0
        query = (
            f"SELECT pm.provider_item_id FROM temp.{_CANDIDATE_TRACKS_TABLE} pm "
            f"WHERE NOT EXISTS ("
            f"    SELECT 1 FROM {AA_TABLE_ANALYSIS} an "
            f"    WHERE an.item_id = pm.provider_item_id "
            f"      AND an.provider = pm.provider_instance "
            f"      AND an.aa_provider_domain = :aa_domain "
            f"      AND an.media_type = :media_type "
            f"      AND an.analysis_version IS NOT NULL "
            f"      AND an.analysis_version >= :current_version"
            f"  ) "
            f"  AND NOT EXISTS ("
            f"    SELECT 1 FROM {AA_TABLE_FAILURES} f "
            f"    WHERE f.item_id = pm.provider_item_id "
            f"      AND f.provider = pm.provider_instance "
            f"      AND f.aa_provider_domain = :aa_domain "
            f"      AND f.media_type = :media_type "
            f"      AND f.analysis_version >= :current_version "
            f"      AND (f.next_retry IS NULL OR f.next_retry > :now)"
            f"  ) "
            f"  AND {_SKIP_PROVIDER_LOUDNESS_FILTER.format(domain=':aa_domain')}"
        )
        async with self._filesystem_track_keys(filesystem_domains):
            return await self.database.get_count_from_query(
                query,
                {
                    "media_type": MediaType.TRACK.value,
                    "aa_domain": aa_domain,
                    "current_version": current_version,
                    "now": int(utc_timestamp()),
                    "loudness_domain": LOUDNESS_ANALYSIS_DOMAIN,
                    "provider_loudness_domain": PROVIDER_LOUDNESS_DOMAIN,
                },
            )

    @contextlib.asynccontextmanager
    async def _filesystem_track_keys(
        self, filesystem_domains: Iterable[str]
    ) -> AsyncGenerator[None]:
        """
        Hold the library's filesystem track keys in a TEMP table on the analysis connection.

        library.db is opened exclusively by the music connection, so the keys are copied
        over instead of joined across databases.

        :param filesystem_domains: Provider domains whose tracks are candidates.
        """
        fs_inline = ", ".join(f"'{d}'" for d in filesystem_domains)
        async with self._candidate_keys_lock:
            database = self.database
            await database.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {_CANDIDATE_TRACKS_TABLE}("
                "provider_item_id TEXT NOT NULL, provider_instance TEXT NOT NULL, "
                "unknown_artist INTEGER NOT NULL, "
                "PRIMARY KEY(provider_item_id, provider_instance))"
            )
            await database.execute(f"DELETE FROM temp.{_CANDIDATE_TRACKS_TABLE}")
            batch: list[dict[str, Any]] = []
            # unknown_artist: the track has artists and every one of them is UNKNOWN_ARTIST
            track_artist = (
                f"SELECT 1 FROM {DB_TABLE_TRACK_ARTISTS} ta "
                f"JOIN {DB_TABLE_ARTISTS} a ON a.item_id = ta.artist_id "
                "WHERE ta.track_id = pm.item_id"
            )
            async for row in self.mass.music.database.iter_rows_from_query(
                "SELECT pm.provider_item_id, pm.provider_instance, "
                f"EXISTS({track_artist} AND a.name = :unknown_artist) "
                f"AND NOT EXISTS({track_artist} AND a.name != :unknown_artist) AS unknown_artist "
                f"FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
                f"WHERE pm.media_type = :media_type AND pm.provider_domain IN ({fs_inline})",
                {"media_type": MediaType.TRACK.value, "unknown_artist": UNKNOWN_ARTIST},
            ):
                batch.append(dict(row))
                if len(batch) >= _CANDIDATE_KEYS_BATCH_SIZE:
                    await database.upsert_many(f"temp.{_CANDIDATE_TRACKS_TABLE}", batch)
                    batch = []
            await database.upsert_many(f"temp.{_CANDIDATE_TRACKS_TABLE}", batch)
            try:
                yield
            finally:
                await database.execute(f"DELETE FROM temp.{_CANDIDATE_TRACKS_TABLE}")
                await database.commit()

    async def _start_analysis_on_providers(
        self,
        session_key: str,
        streamdetails: StreamDetails,
        audio_format: AudioFormat,
        providers: list[AudioAnalysisProvider],
        source: AudioSource | None = None,
        on_worker: Collection[str] = (),
    ) -> set[str]:
        """
        Call start_analysis on each provider, returning IDs of those that accepted.

        :param session_key: Active-session key of the session.
        :param streamdetails: The stream details of the item being analyzed.
        :param audio_format: PCM format of the audio the session reads. The providers get
            its stereo mix when it has more than two channels (see `_stereo_mix`).
        :param providers: The providers to offer the session to.
        :param source: The live source the audio comes from, if any.
        :param on_worker: Domains of the providers that decline the session when no analysis
            worker takes it.
        """
        self._mark_analysis_activity()
        if audio_format.channels > 2:
            # emptied, the format string is made again for two channels
            audio_format = dataclasses.replace(audio_format, channels=2, output_format_str="")
        provider_ids: set[str] = set()
        try:
            for provider in providers:
                if not self._is_offered(provider, streamdetails, source):
                    continue
                try:
                    if await provider.start_analysis(
                        session_id=session_key,
                        streamdetails=streamdetails,
                        audio_format=audio_format,
                        on_worker_only=provider.domain in on_worker,
                    ):
                        provider_ids.add(provider.instance_id)
                except Exception as err:  # noqa: BLE001 - see the comment below
                    # provider.start_analysis is provider-implemented; skip the one that
                    # fails to start and keep the rest of the session going.
                    self.logger.warning(
                        "Failed to start analysis on provider %s: %s", provider.name, err
                    )
        except asyncio.CancelledError:
            # the session is not tracked yet, so nothing else ends it on those that accepted
            for provider in providers:
                if provider.instance_id in provider_ids:
                    self.mass.create_task(provider.cancel(session_key))
            raise
        return provider_ids

    @staticmethod
    def _is_offered(
        provider: AudioAnalysisProvider,
        streamdetails: StreamDetails,
        source: AudioSource | None = None,
    ) -> bool:
        """
        Return whether a provider may analyze the given stream.

        :param provider: The audio analysis provider.
        :param streamdetails: Stream details of the item being analyzed.
        :param source: The live source the stream plays, for an audio source.
        """
        if streamdetails.media_type not in provider.media_types:
            return False
        if streamdetails.media_type == MediaType.AUDIO_SOURCE:
            return source is not None and source.allow_audio_analysis
        return True

    def _finalize_providers(self, session_key: str) -> None:
        """Finalize each provider in the session."""
        for provider_id in list(self._active_sessions.get(session_key, ())):
            self._end_provider(session_key, provider_id, finalize=True)
        self._active_sessions.pop(session_key, None)

    def _cancel_providers(self, session_key: str) -> None:
        """Cancel each provider in the session."""
        for provider_id in list(self._active_sessions.get(session_key, ())):
            self._end_provider(session_key, provider_id, finalize=False)
        self._active_sessions.pop(session_key, None)

    def _end_provider(self, session_key: str, provider_id: str, finalize: bool) -> None:
        """Take a provider out of a session, finalizing or cancelling its analysis."""
        provider_ids = self._active_sessions.get(session_key)
        if provider_ids is None or provider_id not in provider_ids:
            return
        provider_ids.discard(provider_id)
        if not provider_ids:
            self._active_sessions.pop(session_key, None)
        provider = self.mass.get_provider(provider_id)
        if not (provider and isinstance(provider, AudioAnalysisProvider) and provider.available):
            return
        if finalize:
            # finalize runs the whole-track inference, long after the provider left the
            # session above, so track it: it is what keeps the models in use from here on.
            task = self.mass.create_task(provider.finalize(session_key))
            self._finalize_tasks.add(task)
            task.add_done_callback(self._finalize_tasks.discard)
        else:
            self.mass.create_task(provider.cancel(session_key))

    def _evict_realtime_session(self, session_key: str) -> None:
        """Stop a realtime analysis worker and cancel its providers, freeing the session slot."""
        self._session_queues.pop(session_key, None)
        worker = self._workers.pop(session_key, None)
        if worker is not None and not worker.done():
            worker.cancel()
        # Cancel providers directly: a task cancelled before it first runs has no finally to run.
        self._cancel_providers(session_key)
        self.logger.debug("Stopped realtime analysis session %s", session_key)

    async def _start_radio_analysis(
        self,
        audio_buffer: AudioBuffer,
        streamdetails: StreamDetails,
        providers: list[AudioAnalysisProvider],
    ) -> None:
        """
        Add a buffer of a radio station to its analysis, starting one when none runs.

        :param audio_buffer: The playback buffer of the station.
        :param streamdetails: The stream details of the station.
        :param providers: The available analysis providers.
        """
        uri = streamdetails.uri
        starting = uri not in self._radio_analyses
        if starting:
            # a key of its own, so the cancel of a stopped session never reaches a new one
            self._radio_analyses[uri] = _RadioAnalysis(f"{uri}#{uuid4().hex[:8]}")
        radio = self._radio_analyses[uri]
        radio.buffers[audio_buffer] = streamdetails
        audio_buffer.register_cancel_callback(
            partial(self._leave_radio_analysis, uri, radio, audio_buffer)
        )
        if not starting:
            return
        session_key = radio.session_key
        provider_ids = await self._start_analysis_on_providers(
            session_key, streamdetails, audio_buffer.pcm_format, providers
        )
        if not provider_ids:
            self.logger.debug("No providers accepted analysis for %s", session_key)
            if self._radio_analyses.get(uri) is radio:
                del self._radio_analyses[uri]
            return
        # radio sessions are not capped per queue: they last as long as their buffers
        self._active_sessions[session_key] = provider_ids
        worker = self.mass.create_task(self._radio_reader_worker(uri, radio))
        if not worker.done():
            # a station stopped while its providers started has nothing left to read
            self._workers[session_key] = worker

    def _leave_radio_analysis(
        self, uri: str, radio: _RadioAnalysis, audio_buffer: AudioBuffer
    ) -> None:
        """Remove a torn-down buffer from the analysis of its station, ending it with the last."""
        radio.buffers.pop(audio_buffer, None)
        if radio.buffers:
            return
        if self._radio_analyses.get(uri) is radio:
            del self._radio_analyses[uri]
        self._evict_realtime_session(radio.session_key)

    def _mark_analysis_activity(self) -> None:
        """Record analysis activity and ensure the idle-model monitor is running."""
        self._last_analysis_activity = time.monotonic()
        if self._idle_unload_task is None or self._idle_unload_task.done():
            self._idle_unload_task = self.mass.create_task(self._monitor_idle_models())

    async def _monitor_idle_models(self) -> None:
        """Unload heavy models once no analysis has run for MODEL_IDLE_UNLOAD_SECONDS."""
        while True:
            await asyncio.sleep(MODEL_IDLE_CHECK_INTERVAL_SECONDS)
            if self._active_sessions or self._finalize_tasks:
                # Keep the timer fresh while analysis is running.
                self._last_analysis_activity = time.monotonic()
                continue
            if time.monotonic() - self._last_analysis_activity < MODEL_IDLE_UNLOAD_SECONDS:
                continue
            await self._unload_idle_models()
            return  # stop until the next analysis restarts the monitor

    async def _unload_idle_models(self) -> None:
        """Free heavy models on every provider that supports unloading them."""
        for provider in self.providers:
            if not provider.has_unloadable_models:
                continue
            try:
                await provider.unload_idle_models()
            except Exception as err:  # noqa: BLE001 - provider code, the other providers go on
                self.logger.warning("Failed to unload models for %s: %s", provider.name, err)

    async def _distribute_chunk(
        self,
        session_key: str,
        pcm_data: bytes,
        max_interval: float = CHUNK_HANG_GUARD_SECONDS,
    ) -> None:
        """
        Fan a single PCM chunk to every provider in the session.

        :param session_key: Active-session key for the dispatch.
        :param pcm_data: The 1-second PCM chunk to hand to each provider.
        :param max_interval: Per-provider processing timeout; providers exceeding this are evicted.
        """
        provider_ids = self._active_sessions.get(session_key)
        if not provider_ids:
            return
        await asyncio.gather(
            *[
                self._process_chunk(session_key, prov_id, pcm_data, max_interval)
                for prov_id in provider_ids
            ]
        )

    async def _process_chunk(
        self,
        session_key: str,
        prov_id: str,
        pcm_data: bytes,
        max_interval: float,
    ) -> None:
        """
        Hand a single PCM chunk to one provider of the session.

        :param session_key: Active-session key for the dispatch.
        :param prov_id: Instance id of the provider.
        :param pcm_data: The 1-second PCM chunk to hand to the provider.
        :param max_interval: Processing timeout; a provider exceeding it is evicted.
        """
        provider = self.mass.get_provider(prov_id)
        if not (
            isinstance(provider, AudioAnalysisProvider)
            and provider.available
            and self._takes_part(session_key, provider)
        ):
            return
        failure: tuple[str, datetime | None] | None = None
        try:
            await asyncio.wait_for(
                provider.feed_pcm_chunk(session_key, pcm_data),
                timeout=max_interval,
            )
            return
        except TimeoutError:
            sem = self.analysis_semaphore
            contention = (
                f"{sem.in_flight}/{sem.capacity} permits in use, {sem.waiters} queued"
                if isinstance(sem, InstrumentedSemaphore)
                else "concurrency gauge unavailable"
            )
            self.logger.warning(
                "Provider %s timed out after %.1fs processing chunk for %s "
                "(%s, %d active sessions), removing from session",
                prov_id,
                max_interval,
                session_key,
                contention,
                len(self._active_sessions),
            )
            # a timeout tracks server load rather than the audio, so the track stays
            # pending for the next run instead of being recorded against it
        except AudioAnalysisError as err:
            # the provider judged this track unanalyzable, so its own wording is what
            # the user should see in the failures overview
            self.logger.warning(
                "Provider %s failed analysis for %s: %s", prov_id, session_key, err.reason
            )
            failure = (err.reason, err.retry_at)
        except Exception as err:  # noqa: BLE001 - see the comment below
            # process_pcm_chunk is implemented by the provider (torch/numpy/ffmpeg), so evict
            # the provider that fails on a chunk rather than crashing the session.
            self.logger.warning("Error processing PCM chunk on provider %s: %s", prov_id, err)
            failure = (f"audio processing failed ({str(err) or type(err).__name__})", None)
        if (provider_ids := self._active_sessions.get(session_key)) is not None:
            provider_ids.discard(prov_id)
            if not provider_ids:
                self._active_sessions.pop(session_key, None)
        if provider.available:
            if failure is None:
                self.mass.create_task(provider.cancel(session_key))
            else:
                reason, retry_at = failure
                await provider.abort(session_key, reason, retry_at)

    async def _buffer_reader_worker(
        self,
        session_key: str,
        audio_buffer: AudioBuffer,
        expected_duration: float | None,
    ) -> None:
        """
        Read PCM straight from the shared playback buffer and distribute it to providers.

        Every provider reads at its own pace from the buffer's retained window, so a slow
        provider never holds back another. On clean end-of-stream a provider is finalized,
        unless the session started past the item's start or the source ended far short of
        the expected duration. A provider that falls behind the played audio the buffer keeps
        (the chunk it needs has been evicted) is dropped from the session, and so is every
        provider when the buffer is torn down.

        :param session_key: Active-session key for this worker.
        :param audio_buffer: The shared playback buffer to read PCM from.
        :param expected_duration: Expected track duration in seconds (None when unknown),
            used to discard sessions of streams that ended prematurely.
        """
        start_chunk = audio_buffer.first_buffered_chunk
        stereo_mix = (
            _SharedStereoMix(partial(self._stereo_mix, audio_buffer.pcm_format))
            if audio_buffer.pcm_format.channels > 2
            else None
        )
        try:
            # the session stays tracked until every reader is done, whatever another one does
            results = await asyncio.gather(
                *[
                    self._provider_reader(
                        session_key,
                        prov_id,
                        audio_buffer,
                        start_chunk,
                        expected_duration,
                        stereo_mix,
                    )
                    for prov_id in self._active_sessions.get(session_key, ())
                ],
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    self.logger.warning(
                        "Analysis reader failed for %s: %s", session_key, result, exc_info=result
                    )
        finally:
            self._workers.pop(session_key, None)
            self._session_queues.pop(session_key, None)

    async def _provider_reader(
        self,
        session_key: str,
        prov_id: str,
        audio_buffer: AudioBuffer,
        start_chunk: int,
        expected_duration: float | None,
        stereo_mix: _SharedStereoMix | None,
    ) -> None:
        """
        Feed one provider of a session from the playback buffer, then finalize or cancel it.

        :param session_key: Active-session key of the session.
        :param prov_id: Instance id of the provider.
        :param audio_buffer: The shared playback buffer to read PCM from.
        :param start_chunk: The chunk the session starts at.
        :param expected_duration: Expected track duration in seconds (None when unknown).
        :param stereo_mix: The stereo mix of the buffer the readers of the session share,
            None for a buffer the providers read as it is.
        """
        cursor = start_chunk
        completed = False
        try:
            while prov_id in self._active_sessions.get(session_key, ()):
                try:
                    chunk = await audio_buffer.read_chunk_for_analysis(cursor)
                    if stereo_mix is not None:
                        chunk = await stereo_mix.get(cursor, chunk)
                except AudioBufferEOF:
                    completed = True
                    break
                except AudioBufferDiscarded:
                    self.logger.debug(
                        "Analysis by %s fell behind the playback buffer for %s "
                        "(chunk %d evicted); dropping it",
                        prov_id,
                        session_key,
                        cursor,
                    )
                    break
                except Exception as err:  # noqa: BLE001 - the source's own error ends only the analysis
                    self.logger.debug("Analysis read failed for %s: %s", session_key, err)
                    break
                await self._process_chunk(
                    session_key, prov_id, chunk, max_interval=CHUNK_HANG_GUARD_SECONDS
                )
                cursor += 1
        finally:
            # one chunk equals one second of audio
            received_seconds = cursor - start_chunk
            if completed and start_chunk > 0:
                # only part of the item was heard: a provider that stores at a cap of its
                # own keeps that, nothing is stored at the end of the audio
                completed = False
            elif (
                completed
                and expected_duration
                and received_seconds < expected_duration * ANALYSIS_MIN_COMPLETENESS_RATIO
            ):
                self.logger.debug(
                    "Analysis received only %ds of the expected %ds for %s; "
                    "discarding incomplete session",
                    received_seconds,
                    expected_duration,
                    session_key,
                )
                completed = False
            self._end_provider(session_key, prov_id, finalize=completed)

    async def _radio_reader_worker(self, uri: str, radio: _RadioAnalysis) -> None:
        """
        Read the PCM of a radio station from its buffers and distribute it to providers.

        Reads one buffer at a time and goes on with another buffer of the station when it
        ends or fails. Audio the reader fell behind on is skipped. What a provider recognised is
        shown once the listener reaches it. Once no buffer is left, the providers are finalized
        when the last buffer ended cleanly, and cancelled otherwise.

        :param uri: The uri of the station.
        :param radio: The analysis of the station.
        """
        session_key = radio.session_key
        completed = False
        skipped_seconds = 0
        try:
            while session_key in self._active_sessions:
                if (audio_buffer := radio.reading) is None:
                    audio_buffer = next((b for b in radio.buffers if not b.cancelled), None)
                    if audio_buffer is None:
                        break
                    radio.reading = audio_buffer
                    radio.cursor = audio_buffer.first_buffered_chunk
                    completed = False
                try:
                    chunk = await audio_buffer.read_chunk_for_analysis(radio.cursor)
                    # each buffer of the station in the channels of its own stream
                    chunk = await self._stereo_mix(audio_buffer.pcm_format, chunk)
                except AudioBufferEOF:
                    completed = True
                except AudioBufferDiscarded:
                    if not audio_buffer.cancelled:
                        # one chunk equals one second of audio
                        skipped_seconds += audio_buffer.first_buffered_chunk - radio.cursor
                        radio.cursor = audio_buffer.first_buffered_chunk
                        continue
                except Exception as err:  # noqa: BLE001 - the source's own error ends only the analysis
                    self.logger.debug("Analysis read failed for %s: %s", session_key, err)
                else:
                    await self._distribute_chunk(session_key, chunk)
                    radio.cursor += 1
                    self._update_radio_metadata(radio)
                    continue
                # this buffer ended: the next pass goes on with another buffer of the station
                radio.buffers.pop(audio_buffer, None)
                radio.reading = None
        finally:
            self._workers.pop(session_key, None)
            if self._radio_analyses.get(uri) is radio:
                del self._radio_analyses[uri]
            radio.pending = None
            self._withdraw_radio_metadata(radio)
            if completed:
                self._finalize_providers(session_key)
            else:
                self._cancel_providers(session_key)
            if skipped_seconds:
                self.logger.debug(
                    "Analysis of %s skipped %ds of the station it fell behind on",
                    session_key,
                    skipped_seconds,
                )

    async def _source_analysis_worker(
        self,
        session_key: str,
        live: _LiveSourceAnalysis,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        providers: list[AudioAnalysisProvider],
    ) -> None:
        """
        Run the analysis of a live source until it may no longer be analysed.

        That is when its stream ends, no provider is left or the source stops allowing it.

        Owns everything of the session: on its way out it releases it at whatever stage
        it was in.

        :param session_key: Key of the live source session.
        :param live: The live source session.
        :param streamdetails: The stream details of the source.
        :param pcm_format: PCM format of the fed audio.
        :param providers: The providers offered this source.
        """
        try:
            # every offered provider takes part until it declines, so one released while it
            # starts (an unload or a reload) is not part of the analysis afterwards
            self._active_sessions[session_key] = provider_ids = {p.instance_id for p in providers}
            accepted = await self._start_analysis_on_providers(
                session_key, streamdetails, pcm_format, providers, live.source_session.source
            )
            provider_ids.intersection_update(accepted)
            while provider_ids and session_key in self._active_sessions:
                block = await live.blocks.get()
                if not live.source_session.source.allow_audio_analysis:
                    # the plugin handed the session a source that no longer allows it
                    break
                await self._distribute_chunk(session_key, await self._stereo_mix(pcm_format, block))
                if live.reported_by is not None and not self._takes_part(
                    session_key, live.reported_by
                ):
                    self._withdraw_source_metadata(live)
        finally:
            self._live_sources.pop(session_key, None)
            self._active_sessions.pop(session_key, None)
            try:
                self._withdraw_source_metadata(live)
                # every offered provider, as one whose start was interrupted holds part of a session
                for provider in providers:
                    try:
                        await asyncio.wait_for(
                            provider.cancel(session_key), LIVE_SOURCE_CANCEL_TIMEOUT_SECONDS
                        )
                    except Exception as err:  # noqa: BLE001 - provider code, cleanup must reach every provider
                        self.logger.warning(
                            "Failed to cancel analysis on provider %s: %s",
                            provider.name,
                            str(err) or type(err).__name__,
                        )
            finally:
                self._workers.pop(session_key, None)
                if live.dropped_seconds:
                    self.logger.debug(
                        "Analysis of %s dropped %ds of the live source",
                        session_key,
                        live.dropped_seconds,
                    )

    async def _stereo_mix(self, pcm_format: AudioFormat, pcm_data: bytes) -> bytes:
        """
        Return a chunk of audio as the providers get it: the stereo mix of more than two channels.

        :param pcm_format: PCM format of the audio.
        :param pcm_data: The chunk of audio.
        """
        if pcm_format.channels <= 2:
            return pcm_data
        return await asyncio.get_running_loop().run_in_executor(
            self.analysis_executor, fold_pcm_to_stereo, pcm_data, pcm_format
        )

    def _takes_part(self, session_key: str, provider: AudioAnalysisProvider) -> bool:
        """Return whether a provider instance is part of an analysis session right now."""
        return not provider.unloading and provider.instance_id in self._active_sessions.get(
            session_key, ()
        )

    def _has_own_metadata(self, radio: _RadioAnalysis) -> bool:
        """Return whether a radio station sent metadata of its own during its analysis."""
        if not radio.own_metadata:
            radio.own_metadata = any(
                streamdetails.stream_metadata is not None
                for streamdetails in radio.buffers.values()
            )
        return radio.own_metadata

    def _radio_lead(self, audio_buffer: AudioBuffer, cursor: int) -> float:
        """Return the seconds until the listener of a buffer reaches a media second of it."""
        position = (
            audio_buffer.playback_position(audio_buffer) if audio_buffer.playback_position else None
        )
        if position is None:
            # a lower bound: what the buffer holds is not played yet
            return audio_buffer.seconds_available
        return max(0.0, cursor - position)

    def _update_radio_metadata(self, radio: _RadioAnalysis) -> None:
        """Show the pending report of a radio station once due, and withdraw what no longer holds."""
        session_key = radio.session_key
        own_metadata = self._has_own_metadata(radio)
        if radio.shown_by is not None and (
            own_metadata or not self._takes_part(session_key, radio.shown_by)
        ):
            self._withdraw_radio_metadata(radio)
        if radio.pending is None:
            return
        stream_metadata, provider, due = radio.pending
        if own_metadata or not self._takes_part(session_key, provider):
            radio.pending = None
        elif time.monotonic() >= due:
            radio.pending = None
            radio.shown, radio.shown_by = stream_metadata, provider
            self._update_radio_players(radio)

    def _withdraw_radio_metadata(self, radio: _RadioAnalysis) -> None:
        """Withdraw the recognised metadata a radio station shows."""
        if radio.shown is None:
            return
        radio.shown = radio.shown_by = None
        self._update_radio_players(radio)

    def _update_radio_players(self, radio: _RadioAnalysis) -> None:
        """Signal the players of every queue that plays a radio station to update."""
        for streamdetails in radio.buffers.values():
            if streamdetails.queue_id:
                self.mass.players.trigger_player_update(
                    self.mass.player_queues.player_id_for(streamdetails.queue_id)
                )

    def _withdraw_source_metadata(self, live: _LiveSourceAnalysis) -> None:
        """Withdraw what the analysis of a live source reported, if the source still shows it."""
        if live.reported is None:
            return
        self.mass.players.audio_sources.withdraw_analysis_metadata(
            live.source_session, live.reported
        )
        live.reported = live.reported_by = None

    async def _get_tracks_analysis(
        self, tracks: Sequence[Track], aa_domains: tuple[str, ...]
    ) -> list[list[tuple[ProviderMapping, dict[str, AudioAnalysisData]]]]:
        """Return the stored scalar analysis by AA domain of each track's copies, in play order."""
        results: list[list[tuple[ProviderMapping, dict[str, AudioAnalysisData]]]] = [
            [] for _ in tracks
        ]
        if not self._database_ready or not tracks:
            return results
        available_aa_domains = self._available_aa_domains()
        wanted_domains = [d for d in aa_domains if d in available_aa_domains]
        if not wanted_domains:
            return results

        prov_keys: dict[str, str | None] = {}
        ranked_keys: list[list[tuple[ProviderMapping, tuple[str, str]]]] = []
        item_ids_by_prov_key: dict[str, set[str]] = defaultdict(set)
        for track in tracks:
            track_keys: list[tuple[ProviderMapping, tuple[str, str]]] = []
            for mapping in rank_provider_mappings(track.provider_mappings):
                instance = mapping.provider_instance
                if instance not in prov_keys:
                    prov_keys[instance] = self._analysis_provider_key(instance)
                if (prov_key := prov_keys[instance]) is None:
                    continue
                track_keys.append((mapping, (prov_key, mapping.item_id)))
                item_ids_by_prov_key[prov_key].add(mapping.item_id)
            ranked_keys.append(track_keys)

        domain_params = {f"domain{i}": domain for i, domain in enumerate(wanted_domains)}
        domain_placeholders = ",".join(f":{name}" for name in domain_params)
        analysis_by_key: dict[tuple[str, str], dict[str, AudioAnalysisData]] = defaultdict(dict)
        for prov_key, item_ids in item_ids_by_prov_key.items():
            for chunk in batched(item_ids, _AUDIO_METADATA_BATCH_SIZE, strict=False):
                params: dict[str, Any] = {f"id{i}": item_id for i, item_id in enumerate(chunk)}
                id_placeholders = ",".join(f":id{i}" for i in range(len(chunk)))
                rows = await self.database.get_rows_from_query(
                    "SELECT item_id, aa_provider_domain, json_extract(header, '$.bpm') AS bpm, "
                    "json_extract(header, '$.key') AS key, json_extract(header, '$.mode') AS mode, "
                    "json_extract(header, '$.brightness') AS brightness, "
                    "json_extract(header, '$.arousal') AS arousal, "
                    "json_extract(header, '$.loudness_integrated') AS loudness_integrated "
                    f"FROM {AA_TABLE_ANALYSIS} "
                    "WHERE provider = :provider AND media_type = :media_type "
                    f"AND aa_provider_domain IN ({domain_placeholders}) "
                    f"AND item_id IN ({id_placeholders}) AND json_valid(header)",
                    {
                        **params,
                        **domain_params,
                        "provider": prov_key,
                        "media_type": MediaType.TRACK.value,
                    },
                    limit=0,
                )
                for row in rows:
                    by_domain = analysis_by_key[(prov_key, row["item_id"])]
                    by_domain[row["aa_provider_domain"]] = AudioAnalysisData(
                        bpm=_float_or_none(row["bpm"]),
                        key=row["key"],
                        mode=row["mode"],
                        brightness=_float_or_none(row["brightness"]),
                        arousal=_float_or_none(row["arousal"]),
                        loudness_integrated=_float_or_none(row["loudness_integrated"]),
                    )

        for index, track_keys in enumerate(ranked_keys):
            results[index] = [
                (mapping, analysis_by_key[key])
                for mapping, key in track_keys
                if key in analysis_by_key
            ]
        return results

    def _stream_item_key(self, streamdetails: StreamDetails) -> tuple[MediaType, str, str] | None:
        """Return the media type, item id and provider key analysis rows of a stream use."""
        if (prov_key := self._analysis_provider_key(streamdetails.provider)) is None:
            return None
        return streamdetails.media_type, streamdetails.item_id, prov_key

    def _related_item_keys(
        self, item_key: tuple[MediaType, str, str], media_item: PlayableMediaItemType | None
    ) -> list[tuple[RelatedLoudnessBasis, str, str]]:
        """
        Return the relation, item id and provider key of each item the given item belongs to.

        :param item_key: Media type, item id and provider key of the item as it streams.
        :param media_item: The media item to read the album, artists or podcast from.
        """
        media_type, _, provider = item_key
        related: list[tuple[RelatedLoudnessBasis, Any]] = []
        if media_type == MediaType.TRACK and isinstance(media_item, Track):
            if media_item.album is not None:
                related.append((RelatedLoudnessBasis.ALBUM, media_item.album))
            related.extend((RelatedLoudnessBasis.ARTIST, artist) for artist in media_item.artists)
        elif media_type == MediaType.PODCAST_EPISODE and isinstance(media_item, PodcastEpisode):
            related.append((RelatedLoudnessBasis.PODCAST, media_item.podcast))
        keys: list[tuple[RelatedLoudnessBasis, str, str]] = []
        for relation, item in related:
            # a library item keeps its library id; a provider item takes the key its
            # analysis rows are stored under
            if item.provider == "library":
                prov_key: str | None = "library"
            else:
                prov_key = self._analysis_provider_key(item.provider)
            if prov_key is not None and item.item_id:
                keys.append((relation, item.item_id, prov_key))
        # both carry the media type, so a provider estimate never mixes media types
        keys.append((RelatedLoudnessBasis.PROVIDER, media_type.value, provider))
        keys.append((RelatedLoudnessBasis.MEDIA_TYPE, media_type.value, ""))
        return keys

    async def _get_related_items_loudness(
        self,
        item_key: tuple[MediaType, str, str],
        relation: RelatedLoudnessBasis,
        related_keys: list[tuple[str, str]],
    ) -> RelatedLoudness | None:
        """
        Return the mean loudness of the other items with the given relation, or None.

        :param item_key: Media type, item id and provider key of the item itself.
        :param relation: The relation the items share.
        :param related_keys: Item id and provider key of each item they belong to.
        """
        if not (domains := self._loudness_domains()):
            return None
        params: dict[str, Any] = {
            "relation": relation.value,
            "media_type": item_key[0].value,
            "item_id": item_key[1],
            "provider": item_key[2],
        }
        related_values = []
        for index, (related_item_id, related_provider) in enumerate(related_keys):
            params[f"related_id{index}"] = related_item_id
            params[f"related_prov{index}"] = related_provider
            related_values.append(f"(:related_id{index}, :related_prov{index})")
        domain_params = {f"domain{i}": domain for i, domain in enumerate(domains)}
        # both limits bound the work: the relation rows walked (many have no value) and
        # the joined rows read; a sample is enough for a mean
        rows = await self.database.get_rows_from_query(
            "SELECT DISTINCT a.media_type, a.item_id, a.provider, a.aa_provider_domain, "
            "json_extract(a.header, '$.loudness_integrated') AS loudness "
            f"FROM (SELECT media_type, item_id, provider FROM {AA_TABLE_RELATIONS} "
            # a row value IN keeps the walk on the related index for several artists
            "WHERE relation = :relation AND (related_item_id, related_provider) "
            f"IN (VALUES {', '.join(related_values)}) "
            "AND NOT (media_type = :media_type AND item_id = :item_id "
            f"AND provider = :provider) LIMIT {RELATED_LOUDNESS_MAX_RELATIONS}) r "
            f"JOIN {AA_TABLE_ANALYSIS} a "
            "ON a.media_type = r.media_type AND a.item_id = r.item_id "
            "AND a.provider = r.provider "
            f"WHERE a.aa_provider_domain IN ({','.join(f':{name}' for name in domain_params)}) "
            "AND json_valid(a.header)",
            {**params, **domain_params},
            limit=RELATED_LOUDNESS_MAX_ROWS,
        )
        values: dict[tuple[str, str, str], tuple[int, float]] = {}
        for row in rows:
            if row["loudness"] is None:
                continue
            key = (row["media_type"], row["item_id"], row["provider"])
            rank = domains.index(row["aa_provider_domain"])
            if key not in values or rank < values[key][0]:
                values[key] = (rank, float(row["loudness"]))
        if not values:
            return None
        loudness = sum(value for _, value in values.values()) / len(values)
        return RelatedLoudness(loudness, relation, len(values))

    def _loudness_domains(self) -> list[str]:
        """Return the available AA domains that store loudness, the preferred one first."""
        available = self._available_aa_domains()
        return [domain for domain in LOUDNESS_PROVIDER_PRIORITY if domain in available]

    def _cpu_count(self) -> int:
        """Return the CPU core count available to this process (fallback 4 when unknown)."""
        return os.process_cpu_count() or os.cpu_count() or 4

    def _aa_thread_budget(self) -> int:
        """Return the per-op PyTorch intra-op thread budget for inference (~25% of cpu_count)."""
        # Shared with the native BLAS cap applied at process start, so torch and BLAS agree.
        return inference_thread_budget()

    def _get_scan_track_count(self, speed: AnalysisSpeed, playing: bool) -> int:
        """
        Return how many tracks the background scan analyzes at once.

        :param speed: The analysis speed of the scan.
        :param playing: Whether a player streams.
        """
        if speed == AnalysisSpeed.FAST and not playing:
            return max(DEFAULT_BACKGROUND_SCAN_CONCURRENCY, self._get_steps_to_fill_cores())
        return DEFAULT_BACKGROUND_SCAN_CONCURRENCY

    def _get_analysis_step_cap(self, speed: AnalysisSpeed) -> int:
        """
        Return how many analysis offloads may run at once while no player streams.

        :param speed: The analysis speed of the background scan.
        """
        half_the_cores = max(1, self._cpu_count() // 2)
        if speed == AnalysisSpeed.FAST:
            return max(half_the_cores, self._get_steps_to_fill_cores())
        return half_the_cores

    def _get_steps_to_fill_cores(self) -> int:
        """Return how many analysis offloads, each on its own thread budget, use all cores."""
        return self._cpu_count() // self._aa_thread_budget()

    def _apply_analysis_step_cap(self, speed: AnalysisSpeed) -> None:
        """
        Set how many analysis offloads may run at once to what an analysis speed allows.

        :param speed: The analysis speed of the background scan.
        """
        semaphore = self.analysis_semaphore
        step_cap = self._get_analysis_step_cap(speed)
        if semaphore is not None and semaphore.capacity != step_cap:
            # an offload that is running or waiting stays with the semaphore it started on
            self.analysis_semaphore = InstrumentedSemaphore(step_cap)

    def _get_analysis_speed(self) -> AnalysisSpeed:
        """Return the analysis speed from the config, the default for an unknown value."""
        try:
            return AnalysisSpeed(
                self.mass.config.get_raw_core_config_value(
                    "streams", CONF_ANALYSIS_SPEED, AnalysisSpeed.BALANCED
                )
            )
        except ValueError:
            return AnalysisSpeed.BALANCED

    def _analysis_provider_key(self, provider_instance_id_or_domain: str) -> str | None:
        """Return the provider key analysis rows are stored under, or None when not loaded."""
        provider = self.mass.get_provider(provider_instance_id_or_domain)
        if not isinstance(provider, MusicProvider):
            return None
        return provider.domain if provider.is_streaming_provider else provider.instance_id

    def _available_aa_domains(self) -> set[str]:
        """Return available AA provider domains plus the virtual provider-loudness domain."""
        return {
            p.domain for p in self.mass.get_providers(ProviderType.AUDIO_ANALYSIS) if p.available
        } | {PROVIDER_LOUDNESS_DOMAIN}


def _float_or_none(value: Any) -> float | None:
    """Return a stored JSON number as float, keeping None."""
    return None if value is None else float(value)
