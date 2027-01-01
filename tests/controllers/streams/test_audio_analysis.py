"""
Tests for the AudioAnalysisController.

The chunk fan-out to providers, the background scan, the stored analysis and the radio
sessions; test_audio_analysis_controller.py holds the lifecycle of an analysis session.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import pathlib
import sqlite3
from collections.abc import AsyncGenerator, Coroutine, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError, ProviderUnavailableError
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track

import music_assistant.controllers.streams.audio_analysis as audio_analysis_mod
from music_assistant.constants import (
    AnalysisSpeed,
    _default_background_scan_concurrency,
)
from music_assistant.controllers.streams.audio_analysis import (
    BACKGROUND_SCAN_RUN_BUDGET_SECONDS,
    LOUDNESS_ANALYSIS_DOMAIN,
    LOUDNESS_PROVIDER_PRIORITY,
    PROVIDER_LOUDNESS_DOMAIN,
    REALTIME_ANALYSIS_MAX_SESSIONS,
    SMART_FADES_ANALYSIS_DOMAIN,
    SONIC_ANALYSIS_DOMAIN,
    AudioAnalysisController,
    _merged_from_rows,
    _parse_row,
)
from music_assistant.controllers.streams.audio_analysis_codec import decode, encode
from music_assistant.controllers.streams.audio_buffer import AudioBuffer, AudioBufferEOF
from music_assistant.controllers.streams.constants import AA_TABLE_ANALYSIS, BufferMode
from music_assistant.helpers.database import DatabaseConnection
from music_assistant.helpers.json import json_dumps
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import (
    AudioAnalysisProvider,
    InstrumentedSemaphore,
)
from music_assistant.models.music_provider import MusicProvider


@pytest.mark.asyncio
async def test_distribute_chunk_calls_all_providers() -> None:
    """_distribute_chunk must invoke process_pcm_chunk on every active provider."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"prov-1", "prov-2"}

    p1 = _make_aa_provider("prov-1")
    p2 = _make_aa_provider("prov-2")
    provider_map = {"prov-1": p1, "prov-2": p2}
    controller.mass.get_provider = MagicMock(side_effect=provider_map.get)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024)

    p1.process_pcm_chunk.assert_awaited_once_with(session_key, b"\x00" * 1024)
    p2.process_pcm_chunk.assert_awaited_once_with(session_key, b"\x00" * 1024)


def test_ensure_inference_runtime_configured_is_idempotent() -> None:
    """The inference runtime (torch thread caps) is configured once per controller."""
    controller = _make_controller()
    with (
        patch("torch.set_num_threads") as set_threads,
        patch("torch.set_num_interop_threads"),
        patch("torch.backends.nnpack.set_flags"),
    ):
        controller.ensure_inference_runtime_configured()
        controller.ensure_inference_runtime_configured()
    set_threads.assert_called_once()
    if controller.analysis_executor is not None:
        controller.analysis_executor.shutdown(wait=False)


def test_ensure_inference_runtime_creates_solo_lock_and_executor() -> None:
    """Runtime config creates the playback-priority solo lock and a dedicated worker pool."""
    controller = _make_controller()
    with (
        patch("torch.set_num_threads"),
        patch("torch.set_num_interop_threads"),
        patch("torch.backends.nnpack.set_flags"),
    ):
        controller.ensure_inference_runtime_configured()
    try:
        assert isinstance(controller.analysis_solo_lock, asyncio.Lock)
        assert isinstance(controller.analysis_executor, ThreadPoolExecutor)
    finally:
        if controller.analysis_executor is not None:
            controller.analysis_executor.shutdown(wait=False)


def test_playback_active_delegates_to_streams() -> None:
    """playback_active reflects the streams controller's active-output-stream gauge."""
    controller = _make_controller()
    controller.streams.output_stream_active = MagicMock(return_value=True)  # type: ignore[method-assign]
    assert controller.playback_active() is True
    controller.streams.output_stream_active = MagicMock(return_value=False)  # type: ignore[method-assign]
    assert controller.playback_active() is False


@pytest.mark.parametrize(
    ("cpu_count", "expected_permits"),
    [(1, 1), (2, 1), (4, 2), (8, 4), (16, 8)],
)
@pytest.mark.asyncio
async def test_analysis_concurrency_capped_at_half_cores(
    cpu_count: int, expected_permits: int
) -> None:
    """The analysis concurrency cap is half the cores (min 1) on every host."""
    controller = _make_controller()
    with (
        patch(
            "music_assistant.controllers.streams.audio_analysis.os.process_cpu_count",
            return_value=cpu_count,
        ),
        patch("torch.set_num_threads"),
        patch("torch.set_num_interop_threads"),
        patch("torch.backends.nnpack.set_flags"),
    ):
        controller.ensure_inference_runtime_configured()
    semaphore = controller.analysis_semaphore
    assert isinstance(semaphore, asyncio.Semaphore)
    # Exactly `expected_permits` acquires exhaust the cap.
    for _ in range(expected_permits):
        await semaphore.acquire()
    assert semaphore.locked()


@pytest.mark.asyncio
async def test_instrumented_semaphore_tracks_in_flight_and_waiters() -> None:
    """InstrumentedSemaphore exposes live permit-in-use and queued-acquirer counts."""
    sem = InstrumentedSemaphore(2)
    assert (sem.capacity, sem.in_flight, sem.waiters) == (2, 0, 0)

    await sem.acquire()
    await sem.acquire()
    assert sem.in_flight == 2
    assert sem.locked()

    # A third acquire blocks behind the cap and registers as a waiter.
    blocked = asyncio.ensure_future(sem.acquire())
    await asyncio.sleep(0)
    assert sem.waiters == 1
    assert sem.in_flight == 2

    # Freeing a permit lets the queued acquirer through; the queue drains.
    sem.release()
    await blocked
    assert sem.waiters == 0
    assert sem.in_flight == 2

    sem.release()
    sem.release()
    assert sem.in_flight == 0


@pytest.mark.asyncio
async def test_distribute_chunk_evicts_provider_on_timeout() -> None:
    """A provider whose process_pcm_chunk exceeds max_interval is evicted."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"slow", "fast"}

    async def _hang(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(10)

    slow = _make_aa_provider("slow", process_pcm_chunk=AsyncMock(side_effect=_hang))
    fast = _make_aa_provider("fast")
    provider_map = {"slow": slow, "fast": fast}
    controller.mass.get_provider = MagicMock(side_effect=provider_map.get)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024, max_interval=0.05)

    assert "slow" not in controller._active_sessions[session_key]
    assert "fast" in controller._active_sessions[session_key]


@pytest.mark.asyncio
async def test_distribute_chunk_evicts_provider_on_exception() -> None:
    """A provider that raises in process_pcm_chunk is evicted; others continue."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"raises", "ok"}

    raises = _make_aa_provider(
        "raises",
        process_pcm_chunk=AsyncMock(side_effect=RuntimeError("boom")),
    )
    ok = _make_aa_provider("ok")
    provider_map = {"raises": raises, "ok": ok}
    controller.mass.get_provider = MagicMock(side_effect=provider_map.get)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024)

    assert "raises" not in controller._active_sessions[session_key]
    assert "ok" in controller._active_sessions[session_key]


@pytest.mark.asyncio
async def test_distribute_chunk_records_failure_when_provider_raises() -> None:
    """A provider that raises is aborted so the track shows up in the failures overview."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"raises"}

    raises = _make_aa_provider(
        "raises",
        process_pcm_chunk=AsyncMock(side_effect=RuntimeError("boom")),
    )
    controller.mass.get_provider = MagicMock(return_value=raises)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024)

    raises.cancel.assert_not_called()
    raises.abort.assert_called_once()
    assert raises.abort.call_args.args[0] == session_key
    assert "boom" in raises.abort.call_args.args[1]
    # an unexpected error carries no retry window, so the row blocks until cleared
    assert raises.abort.call_args.args[2] is None


@pytest.mark.asyncio
async def test_distribute_chunk_keeps_the_provider_failure_reason() -> None:
    """A reason the provider states itself reaches the failure record unwrapped."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"raises"}

    raises = _make_aa_provider(
        "raises",
        process_pcm_chunk=AsyncMock(
            side_effect=AudioAnalysisError("audio decoding failed during loudness measurement")
        ),
    )
    controller.mass.get_provider = MagicMock(return_value=raises)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024)

    raises.abort.assert_called_once_with(
        session_key, "audio decoding failed during loudness measurement", None
    )


@pytest.mark.asyncio
async def test_distribute_chunk_forwards_the_provider_retry_time() -> None:
    """A retry window the provider attaches to its error reaches the failure record."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"raises"}
    retry_at = datetime(2026, 9, 2, tzinfo=UTC)

    raises = _make_aa_provider(
        "raises",
        process_pcm_chunk=AsyncMock(
            side_effect=AudioAnalysisError("models are not loaded", retry_at=retry_at)
        ),
    )
    controller.mass.get_provider = MagicMock(return_value=raises)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024)

    raises.abort.assert_called_once_with(session_key, "models are not loaded", retry_at)


@pytest.mark.asyncio
async def test_distribute_chunk_records_no_failure_on_timeout() -> None:
    """A timed out provider is cancelled rather than aborted, leaving the track pending."""
    controller = _make_controller()
    session_key = "track://provider/abc"
    controller._active_sessions[session_key] = {"slow"}

    async def _hang(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(10)

    slow = _make_aa_provider("slow", process_pcm_chunk=AsyncMock(side_effect=_hang))
    controller.mass.get_provider = MagicMock(return_value=slow)  # type: ignore[method-assign]

    await controller._distribute_chunk(session_key, b"\x00" * 1024, max_interval=0.05)

    slow.abort.assert_not_called()
    slow.cancel.assert_called_once_with(session_key)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("slow", AnalysisSpeed.SLOW),
        ("balanced", AnalysisSpeed.BALANCED),
        ("fast", AnalysisSpeed.FAST),
        (None, AnalysisSpeed.BALANCED),
        ("warp", AnalysisSpeed.BALANCED),
    ],
)
def test_get_analysis_speed(stored: str | None, expected: AnalysisSpeed) -> None:
    """The stored analysis speed is used, and Balanced where it is missing or unknown."""
    controller = _make_controller()
    controller.mass.config.get_raw_core_config_value = MagicMock(return_value=stored)  # type: ignore[method-assign]
    assert controller._get_analysis_speed() == expected


@pytest.mark.parametrize(
    ("speed", "cpu_count", "thread_budget", "expected_tracks", "expected_steps"),
    [
        (AnalysisSpeed.SLOW, 4, 1, 2, 2),
        (AnalysisSpeed.BALANCED, 4, 1, 2, 2),
        (AnalysisSpeed.FAST, 4, 1, 4, 4),
        # a step on more threads leaves room for fewer of them, never for fewer than at Balanced
        (AnalysisSpeed.FAST, 4, 4, 2, 2),
        (AnalysisSpeed.BALANCED, 16, 4, 2, 8),
        (AnalysisSpeed.FAST, 16, 4, 4, 8),
    ],
)
@pytest.mark.asyncio
async def test_scan_capacity_follows_the_analysis_speed(
    monkeypatch: pytest.MonkeyPatch,
    speed: AnalysisSpeed,
    cpu_count: int,
    thread_budget: int,
    expected_tracks: int,
    expected_steps: int,
) -> None:
    """Only at Fast a scan works on enough tracks and analysis steps at once to use all cores."""
    scan = _Scan(monkeypatch, speed, cpu_count, thread_budget)
    normal_steps = cpu_count // 2

    task = asyncio.create_task(scan.controller._run_background_scan())
    await _run_loop()

    assert len(scan.underway) == expected_tracks
    assert scan.step_cap == expected_steps
    await scan.finish_all(task)
    assert scan.step_cap == normal_steps


@pytest.mark.parametrize("ending", ["cancelled", "failed"])
async def test_step_cap_is_back_after_an_interrupted_scan(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """
    The analysis steps a Fast scan may take at once are given back however the scan ends.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param ending: What ends the scan.
    """
    scan = _Scan(monkeypatch, AnalysisSpeed.FAST)
    task = asyncio.create_task(scan.controller._run_background_scan())
    await _run_loop()
    assert scan.step_cap == 4

    if ending == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        scan.underway[0].set_exception(RuntimeError("scan broke"))
        with pytest.raises(RuntimeError, match="scan broke"):
            await task

    assert scan.step_cap == 2


async def test_fast_scan_works_on_the_default_track_count_during_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that streams holds the extra workers of a Fast scan back until it stops."""
    scan = _Scan(monkeypatch, AnalysisSpeed.FAST)
    task = asyncio.create_task(scan.controller._run_background_scan())
    await _run_loop()
    assert len(scan.underway) == 4

    scan.playing = True
    await _run_loop()
    # what is underway is not cut short
    assert len(scan.underway) == 4
    for _ in range(2):
        scan.finish_underway()
        await _run_loop()
        assert len(scan.underway) == 2

    scan.playing = False
    await _run_loop()
    assert len(scan.underway) == 4
    await scan.finish_all(task)
    assert scan.started == 12


async def test_fast_scan_started_during_playback_speeds_up_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Fast scan that starts while a player streams gets its extra workers when it stops."""
    scan = _Scan(monkeypatch, AnalysisSpeed.FAST)
    scan.playing = True
    task = asyncio.create_task(scan.controller._run_background_scan())
    await _run_loop()
    assert len(scan.underway) == 2

    scan.playing = False
    await _run_loop()
    assert len(scan.underway) == 4
    await scan.finish_all(task)


async def test_workers_held_back_by_playback_end_with_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scan during playback is over once its tracks are done, not when the player stops."""
    scan = _Scan(monkeypatch, AnalysisSpeed.FAST)
    scan.playing = True

    task = asyncio.create_task(scan.controller._run_background_scan())
    await scan.finish_all(task)

    assert scan.started == 12


async def test_workers_held_back_by_playback_stop_at_the_run_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extra workers of a Fast scan start nothing after the time of the scan is up."""
    scan = _Scan(monkeypatch, AnalysisSpeed.FAST)
    scan.playing = True
    task = asyncio.create_task(scan.controller._run_background_scan())
    await _run_loop()
    assert len(scan.underway) == 2

    scan.now += BACKGROUND_SCAN_RUN_BUDGET_SECONDS
    scan.playing = False
    await scan.finish_all(task)

    assert scan.started == 2


async def test_skipped_candidates_leave_room_for_other_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scan that skips every candidate lets the event loop go on in between."""
    scan = _Scan(monkeypatch, AnalysisSpeed.BALANCED)
    turns_of_other_work = 0
    turns_at_candidate: list[int] = []

    async def _other_work() -> None:
        nonlocal turns_of_other_work
        while True:
            turns_of_other_work += 1
            await asyncio.sleep(0)

    def _no_provider(*_args: object, **_kwargs: object) -> None:
        turns_at_candidate.append(turns_of_other_work)

    scan.controller.mass.get_provider = _no_provider  # type: ignore[method-assign]
    other_work = asyncio.create_task(_other_work())
    await scan.controller._run_background_scan()
    other_work.cancel()

    # two workers go through the 12 candidates, one candidate each per turn
    assert len(turns_at_candidate) == 12
    assert len(set(turns_at_candidate)) == 6


@pytest.mark.parametrize(
    ("cpu_count", "expected"),
    [(1, 1), (2, 1), (3, 1), (4, 2), (8, 2), (16, 2)],
)
def test_default_background_scan_concurrency(cpu_count: int, expected: int) -> None:
    """Background scan defaults to 1 below 4 cores, 2 at/above (never more than 2)."""
    with patch("music_assistant.constants.os.process_cpu_count", return_value=cpu_count):
        assert _default_background_scan_concurrency() == expected


class _Scan:
    """A background scan over 12 tracks that are underway until the test finishes them."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        speed: AnalysisSpeed,
        cpu_count: int = 4,
        thread_budget: int = 1,
    ) -> None:
        """
        Initialize the scan.

        :param monkeypatch: Pytest monkeypatch fixture.
        :param speed: The analysis speed in the config.
        :param cpu_count: The number of cores of the host.
        :param thread_budget: The number of threads an analysis step runs on.
        """
        self.now = 1000.0
        self.playing = False
        self.started = 0
        self.underway: list[asyncio.Future[None]] = []
        self.controller = controller = _make_controller()
        monkeypatch.setattr(audio_analysis_mod, "DEFAULT_BACKGROUND_SCAN_CONCURRENCY", 2)
        monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_SCAN_WORKER_RECHECK_SECONDS", 0)
        # the scan itself takes nothing else from the time module
        monkeypatch.setattr(audio_analysis_mod, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(controller, "playback_active", lambda: self.playing)
        monkeypatch.setattr(controller, "_cpu_count", lambda: cpu_count)
        monkeypatch.setattr(controller, "_aa_thread_budget", lambda: thread_budget)
        controller.mass.config.get_raw_core_config_value = MagicMock(return_value=speed)  # type: ignore[method-assign]
        controller.analysis_semaphore = InstrumentedSemaphore(cpu_count // 2)
        analyzer = _make_aa_provider("prov-1")
        analyzer.domain = "p1"
        monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [analyzer]))
        candidates = [
            {"item_id": f"{i}", "provider_instance": "fs", "missing_domains": ["p1"]}
            for i in range(12)
        ]
        monkeypatch.setattr(
            controller, "_find_candidates_missing_analysis", AsyncMock(return_value=candidates)
        )
        streamdetails = _make_streamdetails(path="/music/track.flac")
        streamdetails.stream_type = StreamType.LOCAL_FILE
        music_prov = MagicMock(available=True)
        music_prov.get_stream_details = AsyncMock(return_value=streamdetails)
        controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]
        monkeypatch.setattr(
            controller, "_run_background_streaming_for_track", self._stream_until_finished
        )

    @property
    def step_cap(self) -> int:
        """Return how many analysis steps may run at once."""
        assert self.controller.analysis_semaphore is not None
        return self.controller.analysis_semaphore.capacity

    def finish_underway(self) -> None:
        """Finish the tracks that are underway."""
        for track in self.underway:
            track.set_result(None)

    async def finish_all(self, task: asyncio.Task[None]) -> None:
        """
        Finish every track as it comes, until the scan is over.

        :param task: The task of the scan.
        """
        for _ in range(20):
            await _run_loop()
            if task.done():
                break
            self.finish_underway()
        assert task.done(), "the scan goes on without a track to analyze"
        await task

    async def _stream_until_finished(self, *_args: object) -> None:
        track: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.started += 1
        self.underway.append(track)
        try:
            await track
        finally:
            self.underway.remove(track)


async def _run_loop() -> None:
    """Let everything that can go on now go on."""
    for _ in range(20):
        await asyncio.sleep(0)


def _make_stream_mock(chunks: list[bytes]) -> object:
    """Return a get_media_stream mock that yields the given chunks."""

    async def _stream(
        _streamdetails: object, _pcm_format: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        for chunk in chunks:
            yield chunk

    return _stream


@pytest.mark.asyncio
async def test_background_streaming_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """PCM chunks reach providers; session is cleaned up on clean EOF."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.flac")
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    p.finalize = AsyncMock(return_value=None)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]

    fake_chunks = [b"\x00\x01" * 512 for _ in range(5)]
    controller.mass.streams.audio.get_media_stream = _make_stream_mock(fake_chunks)  # type: ignore[method-assign,assignment]
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR", 0.0)

    await controller._run_background_streaming_for_track(streamdetails, [p])

    assert p.start_analysis.await_count == 1
    assert p.process_pcm_chunk.await_count == len(fake_chunks)
    # _finalize_providers pops the session key before dispatching — key must be gone
    assert streamdetails.uri not in controller._active_sessions


@pytest.mark.asyncio
async def test_background_streaming_paces_chunk_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Background dispatch enforces the pacing floor between consecutive chunks."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.flac")
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    p.finalize = AsyncMock(return_value=None)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]

    fake_chunks = [b"\x00\x01" * 512 for _ in range(4)]
    controller.mass.streams.audio.get_media_stream = _make_stream_mock(fake_chunks)  # type: ignore[method-assign,assignment]
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR", 0.05)

    started = asyncio.get_running_loop().time()
    await controller._run_background_streaming_for_track(streamdetails, [p])
    elapsed = asyncio.get_running_loop().time() - started

    assert p.process_pcm_chunk.await_count == len(fake_chunks)
    # First chunk dispatches immediately; each of the remaining 3 waits out the floor.
    assert elapsed >= 3 * 0.05


@pytest.mark.asyncio
async def test_background_streaming_per_track_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-track timeout cancels providers and cleans up the session."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.flac")
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)

    async def _hang_chunk(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(10)

    p.process_pcm_chunk = AsyncMock(side_effect=_hang_chunk)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]

    controller.mass.streams.audio.get_media_stream = _make_stream_mock([b"\x00" * 1024] * 50)  # type: ignore[method-assign,assignment]
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_PER_TRACK_TIMEOUT_SECONDS", 0.2)

    await controller._run_background_streaming_for_track(streamdetails, [p])

    assert streamdetails.uri not in controller._active_sessions
    # Per-track timeout must be surfaced to the TasksController so the run ends
    # as PARTIAL_SUCCESS with a retryable status.
    controller.mass.tasks.add_task_failure.assert_called_once()  # type: ignore[attr-defined]
    failure_args = controller.mass.tasks.add_task_failure.call_args.args  # type: ignore[attr-defined]
    assert failure_args[0] == audio_analysis_mod.BACKGROUND_SCAN_TASK_ID
    assert "Timed out" in failure_args[1]
    assert streamdetails.uri in failure_args[1]


@pytest.mark.asyncio
async def test_background_streaming_timeout_scales_with_track_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-track timeout is derived from track duration when duration is known."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/long_mix.flac", duration=3600)
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    p.finalize = AsyncMock(return_value=None)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]
    controller.mass.streams.audio.get_media_stream = _make_stream_mock([])  # type: ignore[method-assign,assignment]

    captured_timeouts: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def _spy_wait_for(coro: Any, timeout: float | None) -> Any:
        captured_timeouts.append(timeout)
        return await real_wait_for(coro, timeout)

    monkeypatch.setattr("asyncio.wait_for", _spy_wait_for)

    await controller._run_background_streaming_for_track(streamdetails, [p])

    expected = int(3600 * audio_analysis_mod.BACKGROUND_PER_TRACK_TIMEOUT_DURATION_MULTIPLIER)
    assert captured_timeouts[0] == expected


@pytest.mark.asyncio
async def test_background_streaming_ffmpeg_startup_failure() -> None:
    """get_media_stream failure cancels providers cleanly without raising."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/nonexistent.flac")
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]

    def _failing_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        raise RuntimeError("ffmpeg startup failed")

    controller.mass.streams.audio.get_media_stream = _failing_stream  # type: ignore[method-assign]

    # Should not raise
    await controller._run_background_streaming_for_track(streamdetails, [p])
    assert streamdetails.uri not in controller._active_sessions
    # Per-track exception must be surfaced to the TasksController.
    controller.mass.tasks.add_task_failure.assert_called_once()  # type: ignore[attr-defined]
    failure_args = controller.mass.tasks.add_task_failure.call_args.args  # type: ignore[attr-defined]
    assert failure_args[0] == audio_analysis_mod.BACKGROUND_SCAN_TASK_ID
    assert "Failed" in failure_args[1]
    assert "ffmpeg startup failed" in failure_args[1]


@pytest.mark.asyncio
async def test_background_streaming_sizes_dsd_in_wavpack_as_32_bit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PCM format requested for an 8-bit probed source matches the S32 bytes ffmpeg emits."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.wv")
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.WAVPACK,
        codec_type=ContentType.WAVPACK,
        sample_rate=352800,
        bit_depth=8,
        channels=2,
    )
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    p.finalize = AsyncMock(return_value=None)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]
    captured: list[AudioFormat] = []

    async def _stream(
        _streamdetails: object, pcm_format: AudioFormat, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        captured.append(pcm_format)
        yield b"\x00" * 8

    controller.mass.streams.audio.get_media_stream = _stream  # type: ignore[method-assign,assignment]
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR", 0.0)

    await controller._run_background_streaming_for_track(streamdetails, [p])

    assert captured[0].content_type == ContentType.PCM_S32LE
    assert captured[0].bit_depth == 32
    assert captured[0].pcm_sample_size == 352800 * 4 * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_channels", "expected_channels"), [(6, 2), (2, 2), (1, 1)])
async def test_background_streaming_measures_a_multi_channel_file_in_stereo(
    monkeypatch: pytest.MonkeyPatch, source_channels: int, expected_channels: int
) -> None:
    """A multi-channel file is decoded to stereo for the providers; mono stays mono."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.flac")
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=24,
        channels=source_channels,
    )
    p = _make_aa_provider("p1")
    p.start_analysis = AsyncMock(return_value=True)
    p.finalize = AsyncMock(return_value=None)
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]
    decoded: list[AudioFormat] = []

    async def _stream(
        _streamdetails: object, pcm_format: AudioFormat, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        decoded.append(pcm_format)
        yield b"\x00" * 6

    controller.mass.streams.audio.get_media_stream = _stream  # type: ignore[method-assign,assignment]
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR", 0.0)

    await controller._run_background_streaming_for_track(streamdetails, [p])

    assert p.start_analysis.await_args.kwargs["audio_format"].channels == expected_channels
    assert decoded[0].channels == expected_channels


def _make_streamdetails(
    *, path: str, item_id: str = "test-item", duration: int | None = None
) -> MagicMock:
    sd = MagicMock()
    sd.path = path
    sd.uri = f"track://test/{path}"
    sd.audio_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
    )
    sd.item_id = item_id
    sd.provider = "test-provider"
    sd.media_type = MediaType.TRACK
    sd.duration = duration
    return sd


def _make_controller() -> AudioAnalysisController:
    streams = MagicMock()
    streams.mass = MagicMock()
    streams.mass.logger.getChild.return_value = MagicMock()
    controller = AudioAnalysisController(streams)
    controller._database = MagicMock(close=AsyncMock())
    controller._database_ready = True
    return controller


def _skip_track_key_load(controller: AudioAnalysisController) -> list[str]:
    """
    Replace the TEMP-table key load with a no-op so a test sees only the candidate query.

    :returns: The filesystem domains the key load was asked for, filled in when it runs.
    """
    loaded_domains: list[str] = []

    @contextlib.asynccontextmanager
    async def _no_load(domains: Any) -> AsyncGenerator[None]:
        loaded_domains.extend(domains)
        yield

    controller._filesystem_track_keys = _no_load  # type: ignore[method-assign,assignment]
    return loaded_domains


def _make_aa_provider(
    instance_id: str,
    *,
    process_pcm_chunk: AsyncMock | None = None,
) -> MagicMock:
    provider = MagicMock(spec=AudioAnalysisProvider)
    provider.instance_id = instance_id
    provider.available = True
    provider.unloading = False
    provider.media_types = frozenset(MediaType)
    provider.process_pcm_chunk = process_pcm_chunk or AsyncMock(return_value=None)
    provider.takes_analysis_audio = False
    provider.feed_pcm_chunk = partial(AudioAnalysisProvider.feed_pcm_chunk, provider)
    provider.cancel = AsyncMock(return_value=None)
    provider.abort = AsyncMock(return_value=None)
    return provider


@pytest.mark.asyncio
async def test_run_background_scan_streams_each_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The background scan streams each candidate it finds."""
    controller = _make_controller()
    p1 = _make_aa_provider("prov-1")
    p1.domain = "p1"
    p1.start_analysis = AsyncMock(return_value=True)
    monkeypatch.setattr(
        controller.__class__,
        "providers",
        property(lambda _self: [p1]),
    )

    candidates = [
        {"item_id": "track-1", "provider_instance": "filesystem_local", "missing_domains": ["p1"]},
        {"item_id": "track-2", "provider_instance": "filesystem_local", "missing_domains": ["p1"]},
    ]
    monkeypatch.setattr(
        controller, "_find_candidates_missing_analysis", AsyncMock(return_value=candidates)
    )

    streamdetails_list = [
        _make_streamdetails(path=f"/music/{c['item_id']}.flac", item_id=str(c["item_id"]))
        for c in candidates
    ]
    for sd in streamdetails_list:
        sd.stream_type = StreamType.LOCAL_FILE

    music_prov = MagicMock()
    music_prov.available = True
    music_prov.get_stream_details = AsyncMock(side_effect=streamdetails_list)
    music_prov.instance_id = "filesystem_local"
    controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]

    streaming_calls: list[str] = []

    async def _track_streaming(
        streamdetails: MagicMock, _providers: object, **_kwargs: object
    ) -> None:
        streaming_calls.append(streamdetails.item_id)

    monkeypatch.setattr(controller, "_run_background_streaming_for_track", _track_streaming)

    await controller._run_background_scan()

    assert sorted(streaming_calls) == ["track-1", "track-2"]


@pytest.mark.asyncio
async def test_find_candidates_handles_sqlite_row_without_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    _find_candidates_missing_analysis must use __getitem__ not .get() on rows.

    sqlite3.Row supports only __getitem__, not .get(), so the rows here lack .get() too.
    """
    controller = _make_controller()
    p1 = _make_aa_provider("prov-1")
    p1.domain = "loudness_analysis"
    p1.analysis_version = 1
    monkeypatch.setattr(
        controller.__class__,
        "providers",
        property(lambda _self: [p1]),
    )

    # Make the filesystem-providers gate succeed
    fs_prov = MagicMock()
    fs_prov.domain = "filesystem_local"
    fs_prov.available = True
    controller.mass.providers = [fs_prov]  # type: ignore[misc]

    class _RowNoGet:
        """Mimics sqlite3.Row: __getitem__ only, no .get()."""

        def __init__(self, data: dict[str, object]) -> None:
            self._d = data

        def __getitem__(self, key: str) -> object:
            return self._d[key]

    # SQL filters out fully-covered tracks via NOT EXISTS + GROUP BY, so the
    # rows we receive from the database only contain missing-domain pairs.
    rows = [
        _RowNoGet(
            {
                "item_id": "track-1",
                "provider_instance": "filesystem_local",
                "missing_domains": "loudness_analysis",
            }
        ),
    ]
    controller.database.get_rows_from_query = AsyncMock(return_value=rows)  # type: ignore[method-assign]
    _skip_track_key_load(controller)

    result = await controller._find_candidates_missing_analysis({"loudness_analysis": 1}, 100)

    assert len(result) == 1
    assert result[0]["item_id"] == "track-1"
    assert result[0]["missing_domains"] == ["loudness_analysis"]


def _scan_of_one_local_file(
    controller: AudioAnalysisController, monkeypatch: pytest.MonkeyPatch, *domains: str
) -> tuple[AsyncMock, AsyncMock]:
    """
    Let a scan find one local file that misses the analysis of the given providers.

    :returns: The lookup of the candidates and the analysis of a track, to assert on.
    """
    candidate = {
        "item_id": "track-1",
        "provider_instance": "filesystem_local",
        "missing_domains": list(domains),
    }
    find_candidates = AsyncMock(return_value=[candidate])
    monkeypatch.setattr(controller, "_find_candidates_missing_analysis", find_candidates)
    streamdetails = _make_streamdetails(path="/music/track-1.flac", item_id="track-1")
    streamdetails.stream_type = StreamType.LOCAL_FILE
    music_prov = MagicMock()
    music_prov.available = True
    music_prov.get_stream_details = AsyncMock(return_value=streamdetails)
    controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]
    analyse_track = AsyncMock()
    monkeypatch.setattr(controller, "_run_background_streaming_for_track", analyse_track)
    return find_candidates, analyse_track


@pytest.mark.asyncio
async def test_run_background_scan_scans_nothing_where_no_provider_analyses_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server whose provider leaves the analysis to a worker looks up no tracks to scan."""
    controller = _make_controller()
    provider = _make_aa_provider("prov-1")
    provider.domain = "p1"
    provider.analysis_version = 2
    provider.analyses_locally = False
    provider.start_analysis = AsyncMock(return_value=True)
    monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [provider]))
    find_candidates, analyse_track = _scan_of_one_local_file(controller, monkeypatch, "p1")

    await controller._run_background_scan()

    find_candidates.assert_not_awaited()
    analyse_track.assert_not_awaited()
    provider.start_analysis.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_background_scan_leaves_out_a_provider_that_does_not_analyse_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Next to a provider that analyses here, one that leaves it to a worker is not scanned for."""
    controller = _make_controller()
    local = _make_aa_provider("prov-local")
    local.domain = "local"
    local.analysis_version = 2
    local.analyses_locally = True
    remote = _make_aa_provider("prov-remote")
    remote.domain = "remote"
    remote.analysis_version = 5
    remote.analyses_locally = False
    monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [local, remote]))
    find_candidates, analyse_track = _scan_of_one_local_file(controller, monkeypatch, "local")

    await controller._run_background_scan()

    find_candidates.assert_awaited_once_with({"local": 2}, limit=0)
    assert [call.args[1] for call in analyse_track.await_args_list] == [[local]]


@pytest.mark.asyncio
async def test_run_background_scan_caps_in_flight_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At most DEFAULT_BACKGROUND_SCAN_CONCURRENCY tracks run concurrently."""
    controller = _make_controller()
    monkeypatch.setattr(audio_analysis_mod, "DEFAULT_BACKGROUND_SCAN_CONCURRENCY", 2)

    p1 = _make_aa_provider("prov-1")
    p1.domain = "p1"
    p1.start_analysis = AsyncMock(return_value=True)
    monkeypatch.setattr(
        controller.__class__,
        "providers",
        property(lambda _self: [p1]),
    )

    candidates = [
        {
            "item_id": f"track-{i}",
            "provider_instance": "filesystem_local",
            "missing_domains": ["p1"],
        }
        for i in range(4)
    ]
    monkeypatch.setattr(
        controller, "_find_candidates_missing_analysis", AsyncMock(return_value=candidates)
    )

    streamdetails_list = [
        _make_streamdetails(path=f"/music/{c['item_id']}.flac") for c in candidates
    ]
    for sd in streamdetails_list:
        sd.stream_type = StreamType.LOCAL_FILE
    music_prov = MagicMock()
    music_prov.available = True
    music_prov.get_stream_details = AsyncMock(side_effect=streamdetails_list)
    music_prov.instance_id = "filesystem_local"
    controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]

    in_flight = 0
    max_in_flight = 0
    barrier = asyncio.Barrier(2)

    async def _track_streaming(
        _streamdetails: MagicMock, _providers: object, **_kwargs: object
    ) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await barrier.wait()
        in_flight -= 1

    monkeypatch.setattr(controller, "_run_background_streaming_for_track", _track_streaming)

    await controller._run_background_scan()

    assert max_in_flight == 2


@pytest.mark.asyncio
async def test_run_background_scan_bounds_worker_task_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan fans out a fixed worker pool, so task count tracks concurrency not library size."""
    controller = _make_controller()
    concurrency = 3
    monkeypatch.setattr(audio_analysis_mod, "DEFAULT_BACKGROUND_SCAN_CONCURRENCY", concurrency)

    p1 = _make_aa_provider("prov-1")
    p1.domain = "p1"
    p1.start_analysis = AsyncMock(return_value=True)
    monkeypatch.setattr(
        controller.__class__,
        "providers",
        property(lambda _self: [p1]),
    )

    candidate_count = 50
    candidates = [
        {
            "item_id": f"track-{i}",
            "provider_instance": "filesystem_local",
            "missing_domains": ["p1"],
        }
        for i in range(candidate_count)
    ]
    monkeypatch.setattr(
        controller, "_find_candidates_missing_analysis", AsyncMock(return_value=candidates)
    )

    streamdetails_list = [
        _make_streamdetails(path=f"/music/{c['item_id']}.flac") for c in candidates
    ]
    for sd in streamdetails_list:
        sd.stream_type = StreamType.LOCAL_FILE
    music_prov = MagicMock()
    music_prov.available = True
    music_prov.get_stream_details = AsyncMock(side_effect=streamdetails_list)
    music_prov.instance_id = "filesystem_local"
    controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]

    peak_worker_tasks = 0
    outer_tasks = set(asyncio.all_tasks())

    async def _track_streaming(
        _streamdetails: MagicMock, _providers: object, **_kwargs: object
    ) -> None:
        nonlocal peak_worker_tasks
        peak_worker_tasks = max(peak_worker_tasks, len(asyncio.all_tasks() - outer_tasks))
        # yield so every worker reaches this point within the same run
        await asyncio.sleep(0)

    monkeypatch.setattr(controller, "_run_background_streaming_for_track", _track_streaming)

    await controller._run_background_scan()

    assert peak_worker_tasks == concurrency
    assert music_prov.get_stream_details.await_count == candidate_count


@pytest.mark.asyncio
async def test_background_streaming_cancellation_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CancelledError mid-track must trigger _cancel_providers and re-raise."""
    controller = _make_controller()
    streamdetails = _make_streamdetails(path="/music/test.flac")
    p = _make_aa_provider("p1")
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]

    session_key = streamdetails.uri

    async def _inner_cancelled(
        _session_key: str, _sd: object, _providers: object, **_kwargs: object
    ) -> None:
        # Simulate the inner having registered the session before being cancelled.
        controller._active_sessions[session_key] = {"p1"}
        raise asyncio.CancelledError

    monkeypatch.setattr(controller, "_run_background_streaming_inner", _inner_cancelled)

    with pytest.raises(asyncio.CancelledError):
        await controller._run_background_streaming_for_track(streamdetails, [p])

    # Session must be popped and provider.cancel scheduled.
    assert session_key not in controller._active_sessions
    p.cancel.assert_called_once_with(session_key)


@pytest.mark.asyncio
async def test_run_background_scan_defers_past_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tracks past the run-budget deadline are deferred to the next run."""
    controller = _make_controller()

    p1 = _make_aa_provider("prov-1")
    p1.domain = "p1"
    monkeypatch.setattr(
        controller.__class__,
        "providers",
        property(lambda _self: [p1]),
    )

    candidates = [
        {
            "item_id": f"track-{i}",
            "provider_instance": "filesystem_local",
            "missing_domains": ["p1"],
        }
        for i in range(3)
    ]
    monkeypatch.setattr(
        controller, "_find_candidates_missing_analysis", AsyncMock(return_value=candidates)
    )
    # tracks that are streamed for analysis when the budget allows it
    streamdetails = _make_streamdetails(path="/music/track.flac")
    streamdetails.stream_type = StreamType.LOCAL_FILE
    music_prov = MagicMock(available=True)
    music_prov.get_stream_details = AsyncMock(return_value=streamdetails)
    controller.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]

    # Force budget to negative so every candidate is past deadline.
    monkeypatch.setattr(audio_analysis_mod, "BACKGROUND_SCAN_RUN_BUDGET_SECONDS", -1)

    streaming_called = False

    async def _track_streaming(_sd: object, _providers: object, **_kwargs: object) -> None:
        nonlocal streaming_called
        streaming_called = True

    monkeypatch.setattr(controller, "_run_background_streaming_for_track", _track_streaming)

    await controller._run_background_scan()

    assert not streaming_called


@pytest.mark.asyncio
async def test_close_drains_sessions_and_workers() -> None:
    """close() cancels in-flight chunk workers and dispatches provider cancels."""
    controller = _make_controller()

    # Real asyncio task that swallows cancellation cleanly.
    async def _busy_worker() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            return

    worker_task = asyncio.create_task(_busy_worker())
    controller._workers["track://test/a"] = worker_task

    p = _make_aa_provider("p1")
    controller.mass.get_provider = MagicMock(return_value=p)  # type: ignore[method-assign]
    controller._active_sessions["track://test/a"] = {"p1"}

    await controller.close()

    # Worker awaited to completion; both dicts drained.
    assert worker_task.done()
    assert controller._workers == {}
    assert controller._active_sessions == {}
    # Provider cancel scheduled with the session key.
    p.cancel.assert_called_once_with("track://test/a")


async def _run_buffer_reader_worker(
    chunk_count: int, expected_duration: float | None, start_chunk: int = 0
) -> MagicMock:
    """Run the reader worker against a buffer yielding chunk_count 1s chunks, then EOF."""
    controller = _make_controller()
    session_key = "track://test/worker"
    controller._active_sessions[session_key] = {"prov-1"}
    controller._process_chunk = AsyncMock()  # type: ignore[method-assign]
    controller._end_provider = MagicMock()  # type: ignore[method-assign]
    audio_buffer = MagicMock()
    audio_buffer.pcm_format = AudioFormat()
    audio_buffer.first_buffered_chunk = start_chunk
    audio_buffer.read_chunk_for_analysis = AsyncMock(
        side_effect=[b"pcm"] * chunk_count + [AudioBufferEOF()]
    )
    await controller._buffer_reader_worker(session_key, audio_buffer, expected_duration)
    return controller._end_provider


@pytest.mark.asyncio
async def test_buffer_reader_worker_finalizes_when_near_expected_duration() -> None:
    """An EOF within the completeness tolerance finalizes the session."""
    end_provider = await _run_buffer_reader_worker(9, expected_duration=10)
    end_provider.assert_called_once_with("track://test/worker", "prov-1", finalize=True)


@pytest.mark.asyncio
async def test_buffer_reader_worker_discards_incomplete_stream() -> None:
    """A source that ends far short of the expected duration is cancelled, not finalized."""
    end_provider = await _run_buffer_reader_worker(8, expected_duration=10)
    end_provider.assert_called_once_with("track://test/worker", "prov-1", finalize=False)


@pytest.mark.asyncio
async def test_buffer_reader_worker_finalizes_when_duration_unknown() -> None:
    """Without an expected duration (e.g. radio), any clean EOF finalizes the session."""
    end_provider = await _run_buffer_reader_worker(1, expected_duration=None)
    end_provider.assert_called_once_with("track://test/worker", "prov-1", finalize=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_chunk", "chunk_count", "expected_duration"),
    [(1800, 30, None), (100, 1900, 2000)],
)
async def test_buffer_reader_worker_cancels_a_session_that_started_mid_item(
    start_chunk: int, chunk_count: int, expected_duration: float | None
) -> None:
    """A session that started past the item's start is never finalized at the end of the audio."""
    end_provider = await _run_buffer_reader_worker(
        chunk_count, expected_duration=expected_duration, start_chunk=start_chunk
    )
    end_provider.assert_called_once_with("track://test/worker", "prov-1", finalize=False)


def _stub_controller(
    count_result: int = 0,
    iter_rows: list[dict[str, Any]] | None = None,
) -> tuple[AudioAnalysisController, MagicMock]:
    """Build a bare AudioAnalysisController whose database is mocked."""
    c = AudioAnalysisController.__new__(AudioAnalysisController)
    c._database_ready = True
    c.logger = MagicMock()
    db = MagicMock()
    db.get_count_from_query = AsyncMock(return_value=count_result)
    db.delete = AsyncMock()
    rows_to_yield = list(iter_rows or [])

    async def _iter_stub(*_args: Any, **_kwargs: Any) -> AsyncGenerator[Mapping[str, Any]]:
        for row in rows_to_yield:
            yield row

    db.iter_rows_from_query = MagicMock(side_effect=_iter_stub)
    c._database = db
    c.mass = MagicMock()
    c.mass.get_providers = MagicMock(return_value=[])
    return c, db


# --- provider-scoped merge ---

_ALL_AA_DOMAINS = {LOUDNESS_ANALYSIS_DOMAIN, SMART_FADES_ANALYSIS_DOMAIN, SONIC_ANALYSIS_DOMAIN}


def _aa_row(domain: str, row_id: int, **fields: Any) -> dict[str, Any]:
    """Build one audio_analysis db row (rows are passed oldest-first / ascending row_id)."""
    header, payload = encode(AudioAnalysisData(**fields))
    return {
        "id": row_id,
        "item_id": "track-1",
        "provider": "test-provider",
        "media_type": MediaType.TRACK.value,
        "aa_provider_domain": domain,
        "header": header,
        "payload": payload,
    }


@pytest.mark.parametrize("header", ['"bad"', "null", "42", "false", "[]"])
def test_merged_from_rows_skips_non_object_headers(header: str) -> None:
    """A malformed packed header must not prevent reading other providers' valid analysis."""
    invalid = _aa_row(SONIC_ANALYSIS_DOMAIN, 1, bpm=60)
    invalid["header"] = header
    valid = _aa_row(SMART_FADES_ANALYSIS_DOMAIN, 2, bpm=120)

    merged = _merged_from_rows([invalid, valid], _ALL_AA_DOMAINS)

    assert merged is not None
    assert merged.bpm == 120


def test_merged_from_rows_priority_none_is_last_write_wins() -> None:
    """Without priority, the newest (last) row wins each non-None field."""
    rows = [
        _aa_row(LOUDNESS_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5),
        _aa_row(SONIC_ANALYSIS_DOMAIN, 2, loudness_integrated=-12.0),
    ]
    merged = _merged_from_rows(rows, _ALL_AA_DOMAINS)
    assert merged is not None
    assert merged.loudness_integrated == -12.0


def test_merged_from_rows_single_priority_uses_only_that_provider() -> None:
    """A single-domain priority returns only that provider's values; others are ignored."""
    rows = [
        _aa_row(LOUDNESS_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5),
        _aa_row(SONIC_ANALYSIS_DOMAIN, 2, loudness_integrated=-12.0, bpm=120),
    ]
    merged = _merged_from_rows(rows, _ALL_AA_DOMAINS, priority=(LOUDNESS_ANALYSIS_DOMAIN,))
    assert merged is not None
    assert merged.loudness_integrated == -7.5
    assert merged.bpm is None  # sonic_analysis excluded entirely


def test_merged_from_rows_multi_priority_first_listed_wins_and_merges() -> None:
    """Multi-domain priority merges all listed domains; the first-listed wins conflicts."""
    rows = [
        # sonic newer than loudness, but loudness is listed first -> wins loudness_integrated
        _aa_row(SONIC_ANALYSIS_DOMAIN, 1, loudness_integrated=-12.0, energy=0.5),
        _aa_row(LOUDNESS_ANALYSIS_DOMAIN, 2, loudness_integrated=-7.5),
        _aa_row(SMART_FADES_ANALYSIS_DOMAIN, 3, bpm=120),
    ]
    merged = _merged_from_rows(
        rows,
        _ALL_AA_DOMAINS,
        priority=(LOUDNESS_ANALYSIS_DOMAIN, SONIC_ANALYSIS_DOMAIN, SMART_FADES_ANALYSIS_DOMAIN),
    )
    assert merged is not None
    assert merged.loudness_integrated == -7.5  # first-listed wins the conflict
    assert merged.energy == 0.5  # non-conflicting field from sonic still merged in
    assert merged.bpm == 120  # and from smart_fades


def test_merged_from_rows_priority_domain_not_available_is_excluded() -> None:
    """A priority domain that is not currently available is dropped (can yield None)."""
    rows = [_aa_row(LOUDNESS_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5)]
    merged = _merged_from_rows(rows, {SONIC_ANALYSIS_DOMAIN}, priority=(LOUDNESS_ANALYSIS_DOMAIN,))
    assert merged is None


@pytest.mark.asyncio
async def test_get_audio_analysis_priority_threads_through_to_merge() -> None:
    """get_audio_analysis forwards priority so the loudness call gets the EBU R128 value."""
    c, db = _stub_controller()
    db.get_rows_from_query = AsyncMock(
        return_value=[
            _aa_row(LOUDNESS_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5),
            _aa_row(SONIC_ANALYSIS_DOMAIN, 2, loudness_integrated=-12.0),
        ]
    )
    music_prov = MagicMock(spec=MusicProvider)
    music_prov.is_streaming_provider = True
    music_prov.domain = "test-provider"
    c.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]
    aa_loud = MagicMock()
    aa_loud.domain = LOUDNESS_ANALYSIS_DOMAIN
    aa_loud.available = True
    aa_sonic = MagicMock()
    aa_sonic.domain = SONIC_ANALYSIS_DOMAIN
    aa_sonic.available = True
    c.mass.get_providers = MagicMock(return_value=[aa_loud, aa_sonic])  # type: ignore[method-assign]

    result = await c.get_audio_analysis(
        "track-1", "test-provider", priority=(LOUDNESS_ANALYSIS_DOMAIN,)
    )
    assert result is not None
    assert result.loudness_integrated == -7.5


@pytest.mark.asyncio
async def test_set_track_loudness_persists_under_provider_loudness_domain() -> None:
    """Provider-supplied loudness is stored under provider_loudness, not loudness_analysis."""
    c, db = _stub_controller()
    db.insert_or_replace = AsyncMock()
    music_prov = MagicMock(spec=MusicProvider)
    music_prov.is_streaming_provider = True
    music_prov.domain = "test-provider"
    c.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]

    await c.set_track_loudness("track-1", "test-provider", -9.0, loudness_album=-8.5)

    db.insert_or_replace.assert_awaited_once()
    _table, row = db.insert_or_replace.await_args.args
    assert row["aa_provider_domain"] == PROVIDER_LOUDNESS_DOMAIN
    assert row["analysis_version"] == 1
    stored = decode(row["header"], row["payload"])
    assert stored.loudness_integrated == -9.0
    assert stored.loudness_album == -8.5


@pytest.mark.asyncio
async def test_get_audio_analysis_merges_provider_loudness_without_aa_providers() -> None:
    """A provider_loudness row merges even when no AA providers are loaded."""
    c, db = _stub_controller()
    db.get_rows_from_query = AsyncMock(
        return_value=[_aa_row(PROVIDER_LOUDNESS_DOMAIN, 1, loudness_integrated=-9.0)]
    )
    music_prov = MagicMock(spec=MusicProvider)
    music_prov.is_streaming_provider = True
    music_prov.domain = "test-provider"
    c.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]
    c.mass.get_providers = MagicMock(return_value=[])  # type: ignore[method-assign]

    result = await c.get_audio_analysis("track-1", "test-provider")

    assert result is not None
    assert result.loudness_integrated == -9.0


def test_merged_from_rows_hydration_priority_prefers_provider_loudness() -> None:
    """LOUDNESS_PROVIDER_PRIORITY prefers provider_loudness; falls back per-field to the measurement."""
    rows = [
        _aa_row(LOUDNESS_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5, loudness_album=-8.0),
        _aa_row(PROVIDER_LOUDNESS_DOMAIN, 2, loudness_integrated=-9.0),
    ]
    merged = _merged_from_rows(
        rows,
        {PROVIDER_LOUDNESS_DOMAIN, LOUDNESS_ANALYSIS_DOMAIN},
        priority=LOUDNESS_PROVIDER_PRIORITY,
    )
    assert merged is not None
    assert merged.loudness_integrated == -9.0  # provider-supplied value wins
    assert merged.loudness_album == -8.0  # falls back to the builtin measurement


@pytest.mark.asyncio
async def test_get_audio_analysis_count_respects_media_type_override() -> None:
    """Caller can count rows for a non-track media type."""
    c, db = _stub_controller(count_result=7)
    result = await c.get_audio_analysis_count(
        "sonic_analysis", media_type=MediaType.PODCAST_EPISODE
    )
    assert result == 7
    params = db.get_count_from_query.await_args.args[1]
    assert params["media_type"] == MediaType.PODCAST_EPISODE.value


@pytest.mark.asyncio
async def test_iter_audio_analysis_rows_respects_media_type_override() -> None:
    """Caller can stream rows for a non-track media type."""
    c, db = _stub_controller(iter_rows=[])
    [
        r
        async for r in c.iter_audio_analysis_rows(
            "sonic_analysis", media_type=MediaType.PODCAST_EPISODE
        )
    ]
    params = db.iter_rows_from_query.call_args.args[1]
    assert params["media_type"] == MediaType.PODCAST_EPISODE.value


def _aa_provider_stub(domain: str, available: bool = True) -> MagicMock:
    """Build a provider stub that satisfies the get_providers().available filter."""
    p = MagicMock()
    p.domain = domain
    p.available = available
    return p


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_merges_within_group() -> None:
    """Two rows for the same (item_id, provider) merge in timestamp order."""
    rows: list[dict[str, Any]] = [
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": '{"bpm": 100.0, "energy": 0.5}',
            "payload": b"",
        },
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "smart_fades",
            "header": '{"bpm": 120.0, "key": "C"}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(  # type: ignore[method-assign]
        return_value=[
            _aa_provider_stub("sonic_analysis"),
            _aa_provider_stub("smart_fades"),
        ]
    )

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert len(result) == 1
    item_id, provider, merged = result[0]
    assert (item_id, provider) == ("t1", "filesystem_local")
    assert merged.bpm == 120.0  # smart_fades wins on bpm (later row)
    assert merged.energy == 0.5  # sonic_analysis still wins where smart_fades is None
    assert merged.key == "C"


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_skips_unavailable_providers() -> None:
    """Rows from unavailable AA providers are skipped during merge."""
    rows: list[dict[str, Any]] = [
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": '{"bpm": 100.0}',
            "payload": b"",
        },
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "disabled_provider",
            "header": '{"bpm": 999.0}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub("sonic_analysis")])  # type: ignore[method-assign]

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert len(result) == 1
    assert result[0][2].bpm == 100.0  # disabled_provider's row ignored


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_unpacks_only_the_requested_arrays() -> None:
    """The ``arrays`` selection reaches the row parser, so unrequested arrays stay None."""
    row = _aa_row(SONIC_ANALYSIS_DOMAIN, 1, bpm=100.0, beats=[0.5, 1.0], rms_energy=[0.25, 0.75])
    c, _ = _stub_controller(iter_rows=[row])
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub(SONIC_ANALYSIS_DOMAIN)])  # type: ignore[method-assign]

    result = [
        x
        async for x in c.iter_merged_audio_analysis_rows(
            SONIC_ANALYSIS_DOMAIN, arrays=("rms_energy",)
        )
    ]

    assert len(result) == 1
    merged = result[0][2]
    assert merged.bpm == 100.0
    assert merged.rms_energy == pytest.approx([0.25, 0.75], abs=1e-3)
    assert merged.beats is None


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_groups_by_item_provider() -> None:
    """Rows from different (item_id, provider) pairs are emitted as separate entries."""
    rows: list[dict[str, Any]] = [
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": '{"bpm": 100.0}',
            "payload": b"",
        },
        {
            "item_id": "t2",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": '{"bpm": 200.0}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub("sonic_analysis")])  # type: ignore[method-assign]

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert len(result) == 2
    assert {r[0] for r in result} == {"t1", "t2"}


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_skips_unparsable_rows() -> None:
    """A row with corrupt JSON is silently skipped without aborting the merge."""
    rows: list[dict[str, Any]] = [
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": "not-json",
            "payload": b"",
        },
        {
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "smart_fades",
            "header": '{"bpm": 120.0}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(  # type: ignore[method-assign]
        return_value=[
            _aa_provider_stub("sonic_analysis"),
            _aa_provider_stub("smart_fades"),
        ]
    )

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert len(result) == 1
    assert result[0][2].bpm == 120.0


@pytest.fixture
async def real_audio_analysis_db(tmp_path: pathlib.Path) -> AsyncGenerator[DatabaseConnection]:
    """Create a real on-disk sqlite analysis DB holding the audio_analysis table."""
    db = DatabaseConnection(str(tmp_path / "test.db"))
    await db.setup()
    await db.execute(
        f"CREATE TABLE {AA_TABLE_ANALYSIS}("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, media_type TEXT, item_id TEXT, provider TEXT, "
        "aa_provider_domain TEXT, analysis_version INTEGER, "
        "timestamp_created INTEGER DEFAULT (cast(strftime('%s','now') as int)), "
        "header TEXT NOT NULL, payload BLOB NOT NULL, "
        "UNIQUE(item_id,provider,aa_provider_domain,media_type))"
    )
    await db.commit()
    yield db
    await db.close()


async def _insert_packed_row(
    db: DatabaseConnection, item_id: str, header: str, payload: bytes
) -> None:
    """Insert one packed analysis row for the sonic_analysis domain."""
    await db.execute_write(
        f"INSERT INTO {AA_TABLE_ANALYSIS} "
        "(media_type, item_id, provider, aa_provider_domain, header, payload) VALUES "
        "(:media_type, :item_id, :provider, :aa_provider_domain, :header, :payload)",
        {
            "media_type": MediaType.TRACK.value,
            "item_id": item_id,
            "provider": "filesystem_local",
            "aa_provider_domain": SONIC_ANALYSIS_DOMAIN,
            "header": header,
            "payload": payload,
        },
    )


async def _insert_corrupt_header_row(db: DatabaseConnection, item_id: str) -> None:
    """Insert a row whose header column holds TEXT that is not valid UTF-8."""
    # invalid UTF-8 must go in via a raw CAST(x'..' AS TEXT) literal;
    # binding it as a parameter would store a BLOB instead of corrupt TEXT
    await db.execute_write(
        f"INSERT INTO {AA_TABLE_ANALYSIS} "
        "(media_type, item_id, provider, aa_provider_domain, header, payload) VALUES "
        "(:media_type, :item_id, :provider, :aa_provider_domain, "
        "CAST(x'7B226475726174696F6E223A31FFFE7D' AS TEXT), x'')",
        {
            "media_type": MediaType.TRACK.value,
            "item_id": item_id,
            "provider": "filesystem_local",
            "aa_provider_domain": SONIC_ANALYSIS_DOMAIN,
        },
    )


@pytest.mark.asyncio
async def test_get_audio_analysis_deletes_invalid_utf8_header(
    real_audio_analysis_db: DatabaseConnection,
) -> None:
    """Point reads decode corrupt TEXT as bytes and keep valid analysis from other providers."""
    await _insert_corrupt_header_row(real_audio_analysis_db, "t1")
    await real_audio_analysis_db.update(
        AA_TABLE_ANALYSIS,
        {"item_id": "t1"},
        {"aa_provider_domain": SMART_FADES_ANALYSIS_DOMAIN},
    )
    header, payload = encode(AudioAnalysisData(bpm=120.0))
    await _insert_packed_row(real_audio_analysis_db, "t1", header, payload)
    music_provider = MagicMock(spec=MusicProvider)
    music_provider.is_streaming_provider = False
    music_provider.instance_id = "filesystem_local"
    streams = MagicMock()
    streams.mass.get_provider.return_value = music_provider
    streams.mass.get_providers.return_value = [
        _aa_provider_stub(SONIC_ANALYSIS_DOMAIN),
        _aa_provider_stub(SMART_FADES_ANALYSIS_DOMAIN),
    ]
    controller = AudioAnalysisController(streams)
    controller._database = real_audio_analysis_db
    controller._database_ready = True

    result = await controller.get_audio_analysis("t1", "filesystem_local")

    assert result is not None
    assert result.bpm == 120.0
    remaining = await real_audio_analysis_db.get_rows(AA_TABLE_ANALYSIS)
    assert len(remaining) == 1
    assert remaining[0]["aa_provider_domain"] == SONIC_ANALYSIS_DOMAIN


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_skips_row_with_invalid_utf8_bytes(
    real_audio_analysis_db: DatabaseConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose header TEXT holds bytes that are not valid UTF-8 is skipped, not fatal."""
    for item_id, bpm in (("t2", 100.0), ("t3", 200.0)):
        header, payload = encode(AudioAnalysisData(bpm=bpm))
        await _insert_packed_row(real_audio_analysis_db, item_id, header, payload)
    await _insert_corrupt_header_row(real_audio_analysis_db, "t1")

    streams = MagicMock()
    streams.mass = MagicMock()
    streams.mass.get_providers = MagicMock(return_value=[_aa_provider_stub(SONIC_ANALYSIS_DOMAIN)])
    controller = AudioAnalysisController(streams)
    controller._database = real_audio_analysis_db
    controller._database_ready = True

    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        result = [
            x async for x in controller.iter_merged_audio_analysis_rows(SONIC_ANALYSIS_DOMAIN)
        ]

    assert {item_id for item_id, _provider, _merged in result} == {"t2", "t3"}
    assert any("Skipping unparsable audio_analysis row" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_iter_audio_analysis_rows_yields_corrupt_row_as_undecodable_bytes(
    real_audio_analysis_db: DatabaseConnection,
) -> None:
    """A corrupt non-UTF-8 row is yielded, not filtered; filtering is the consumer's job."""
    header, payload = encode(AudioAnalysisData(bpm=100.0))
    await _insert_packed_row(real_audio_analysis_db, "t1", header, payload)
    await _insert_corrupt_header_row(real_audio_analysis_db, "t2")

    streams = MagicMock()
    streams.mass = MagicMock()
    controller = AudioAnalysisController(streams)
    controller._database = real_audio_analysis_db
    controller._database_ready = True

    rows = [row async for row in controller.iter_audio_analysis_rows(SONIC_ANALYSIS_DOMAIN)]

    assert {row["item_id"] for row in rows} == {"t1", "t2"}
    corrupt_row = next(row for row in rows if row["item_id"] == "t2")
    assert isinstance(corrupt_row["header"], bytes)
    with pytest.raises(UnicodeDecodeError):
        corrupt_row["header"].decode("utf-8", errors="strict")
    assert _parse_row(corrupt_row) is None


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_skips_row_with_corrupt_header(
    real_audio_analysis_db: DatabaseConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose stored header is not valid JSON is skipped, the others still merge."""
    for item_id, bpm in (("t2", 100.0), ("t3", 200.0)):
        header, payload = encode(AudioAnalysisData(bpm=bpm))
        await _insert_packed_row(real_audio_analysis_db, item_id, header, payload)
    await _insert_packed_row(real_audio_analysis_db, "t1", "not-json", b"")

    streams = MagicMock()
    streams.mass = MagicMock()
    streams.mass.get_providers = MagicMock(return_value=[_aa_provider_stub(SONIC_ANALYSIS_DOMAIN)])
    controller = AudioAnalysisController(streams)
    controller._database = real_audio_analysis_db

    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        controller._database_ready = True
        result = [
            x async for x in controller.iter_merged_audio_analysis_rows(SONIC_ANALYSIS_DOMAIN)
        ]

    assert {item_id for item_id, _provider, _merged in result} == {"t2", "t3"}
    assert any("Skipping unparsable audio_analysis row" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_iter_audio_analysis_rows_yields_packed_columns(
    real_audio_analysis_db: DatabaseConnection,
) -> None:
    """Rows are yielded with their header/payload pair, ready for _parse_row."""
    header, payload = encode(AudioAnalysisData(bpm=100.0, rms_energy=[0.5] * 1800))
    await _insert_packed_row(real_audio_analysis_db, "t1", header, payload)

    streams = MagicMock()
    streams.mass = MagicMock()
    controller = AudioAnalysisController(streams)
    controller._database = real_audio_analysis_db

    controller._database_ready = True
    rows = [row async for row in controller.iter_audio_analysis_rows(SONIC_ANALYSIS_DOMAIN)]

    assert [row["item_id"] for row in rows] == ["t1"]
    parsed = _parse_row(rows[0])
    assert parsed is not None
    assert parsed.bpm == 100.0
    assert parsed.rms_energy is not None
    assert len(parsed.rms_energy) == 1800


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_empty_db_yields_nothing() -> None:
    """An empty DB result yields no entries without flushing a sentinel group."""
    c, _ = _stub_controller(iter_rows=[])
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub("sonic_analysis")])  # type: ignore[method-assign]

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert result == []


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_logs_warning_for_unparsable_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unparsable rows must surface a WARNING so storage corruption is observable."""
    rows: list[dict[str, Any]] = [
        {
            "id": 42,
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": "not-json",
            "payload": b"",
        },
        {
            "id": 43,
            "item_id": "t1",
            "provider": "filesystem_local",
            "aa_provider_domain": "smart_fades",
            "header": '{"bpm": 120.0}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(  # type: ignore[method-assign]
        return_value=[
            _aa_provider_stub("sonic_analysis"),
            _aa_provider_stub("smart_fades"),
        ]
    )

    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]

    assert any(
        "Skipping unparsable audio_analysis row" in r.message
        and "id=42" in r.message
        and "sonic_analysis" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_drops_groups_with_only_corrupt_rows() -> None:
    """A group whose only row has corrupt JSON is not emitted at all."""
    rows: list[dict[str, Any]] = [
        {
            "item_id": "broken",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": "not-json",
            "payload": b"",
        },
        {
            "item_id": "good",
            "provider": "filesystem_local",
            "aa_provider_domain": "sonic_analysis",
            "header": '{"bpm": 100.0}',
            "payload": b"",
        },
    ]
    c, _ = _stub_controller(iter_rows=rows)
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub("sonic_analysis")])  # type: ignore[method-assign]

    result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]
    assert len(result) == 1
    assert result[0][0] == "good"


@pytest.mark.asyncio
async def test_iter_merged_audio_analysis_rows_warns_when_primary_domain_offline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Offline primary AA domain yields nothing and surfaces a WARNING."""
    c, db = _stub_controller(iter_rows=[])
    # Only smart_fades is available; sonic_analysis (the queried domain) isn't.
    c.mass.get_providers = MagicMock(return_value=[_aa_provider_stub("smart_fades")])  # type: ignore[method-assign]

    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        result = [x async for x in c.iter_merged_audio_analysis_rows("sonic_analysis")]

    assert result == []
    # Early return must short-circuit before any DB work.
    assert not db.iter_rows_from_query.called
    assert any(
        "offline primary AA domain" in r.message and "sonic_analysis" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_coverage_raises_for_unknown_aa_domain() -> None:
    """Unloaded AA provider raises ProviderUnavailableError."""
    c, _ = _stub_controller()
    c.mass.get_provider = MagicMock(return_value=None)  # type: ignore[method-assign]

    with pytest.raises(ProviderUnavailableError):
        await c.get_coverage(aa_domain="nope")


@pytest.mark.asyncio
async def test_count_candidates_missing_analysis_zero_without_filesystem() -> None:
    """No available filesystem music providers -> 0 pending (no DB query)."""
    c, _ = _stub_controller()
    c.mass.providers = []  # type: ignore[misc]

    assert await c._count_candidates_missing_analysis("sonic_analysis", 1) == 0


def test_controller_has_no_provider_specific_extra_data_keys() -> None:
    """Generic controller must not reference any provider extra_data key names."""
    source = inspect.getsource(audio_analysis_mod)
    # Deliberately a raw source-substring guard: the generic controller must never
    # name provider specifics, even in a comment. The brittleness is intentional --
    # do not weaken this to an import/attribute check.
    assert "_EXPORT_STRIP_EXTRA_DATA_KEYS" not in source
    assert "clap_embedding" not in source


# --- track audio metadata & waveform export ---


def _track_with_mapping(item_id: str = "track-1", provider: str = "test-provider") -> Track:
    """Build a Track with a single provider mapping."""
    return Track(
        item_id=item_id,
        provider="library",
        name="Test Track",
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=provider,
                provider_instance=provider,
            )
        },
    )


def _analysis_controller_with_rows(
    rows: list[Mapping[str, Any]],
) -> AudioAnalysisController:
    """Build a stub controller whose DB returns the given analysis rows for any track."""
    c, db = _stub_controller()
    db.get_rows_from_query = AsyncMock(return_value=rows)
    music_prov = MagicMock(spec=MusicProvider)
    music_prov.is_streaming_provider = True
    music_prov.domain = "test-provider"
    c.mass.get_provider = MagicMock(return_value=music_prov)  # type: ignore[method-assign]
    c.mass.get_providers = MagicMock(  # type: ignore[method-assign]
        return_value=[
            _aa_provider_stub(SMART_FADES_ANALYSIS_DOMAIN),
            _aa_provider_stub(SONIC_ANALYSIS_DOMAIN),
        ]
    )
    return c


@pytest.mark.asyncio
async def test_get_track_audio_metadata_skips_corrupt_sqlite_row(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A corrupt sqlite3.Row is logged and skipped without hiding valid analysis."""
    corrupt_data = json_dumps({"spectral_centroid": [100.0, None]})
    valid_data = json_dumps(AudioAnalysisData(bpm=128.0).to_dict())
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        rows = cast(
            "list[Mapping[str, Any]]",
            db.execute(
                """
                SELECT 1 AS id, ? AS aa_provider_domain, ? AS header, x'' AS payload
                UNION ALL
                SELECT 2, ?, ?, x''
                """,
                (
                    SONIC_ANALYSIS_DOMAIN,
                    corrupt_data,
                    SMART_FADES_ANALYSIS_DOMAIN,
                    valid_data,
                ),
            ).fetchall(),
        )

    controller = _analysis_controller_with_rows(rows)
    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        result = await controller.get_track_audio_metadata(_track_with_mapping())

    assert result is not None
    assert result.bpm == 128.0
    warning = next(
        record for record in caplog.records if record.name == audio_analysis_mod.LOGGER.name
    )
    assert "id=1, domain=sonic_analysis" in warning.getMessage()
    assert corrupt_data not in warning.getMessage()
    assert warning.exc_info is None


@pytest.mark.asyncio
async def test_get_audio_analysis_deletes_unparsable_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Corrupt rows are deleted, so their stored version no longer blocks re-analysis."""
    rows: list[Mapping[str, Any]] = [
        {
            "id": 7,
            "aa_provider_domain": SMART_FADES_ANALYSIS_DOMAIN,
            "header": json_dumps({"spectral_centroid": [100.0, None]}),
            "payload": b"",
        },
        _aa_row(SONIC_ANALYSIS_DOMAIN, 8, bpm=101.0),
    ]
    controller = _analysis_controller_with_rows(rows)
    with caplog.at_level("WARNING", logger=audio_analysis_mod.LOGGER.name):
        result = await controller.get_audio_analysis("track-1", "test-provider")

    assert result is not None
    assert result.bpm == 101.0
    delete_mock = cast("AsyncMock", controller.database.delete)
    delete_mock.assert_awaited_once_with(AA_TABLE_ANALYSIS, {"id": 7})
    warning = next(r for r in caplog.records if r.name == audio_analysis_mod.LOGGER.name)
    assert "in field spectral_centroid" in warning.getMessage()


@pytest.mark.asyncio
async def test_set_audio_analysis_rejects_non_finite_values() -> None:
    """A payload holding non-finite floats is refused before anything reaches the database."""
    c, db = _stub_controller()
    # a loaded provider, so a valid payload would be stored
    c.mass.get_provider = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(
            spec=MusicProvider, is_streaming_provider=False, instance_id="test-provider"
        )
    )
    db.insert_or_replace = AsyncMock()
    list_case = AudioAnalysisData(spectral_centroid=[100.0, float("nan"), 200.0])
    with pytest.raises(ValueError, match="spectral_centroid"):
        await c.set_audio_analysis(
            "track-1", "test-provider", SMART_FADES_ANALYSIS_DOMAIN, list_case
        )
    scalar_case = AudioAnalysisData(bpm=float("inf"))
    with pytest.raises(ValueError, match="bpm"):
        await c.set_audio_analysis(
            "track-1", "test-provider", SMART_FADES_ANALYSIS_DOMAIN, scalar_case
        )
    db.insert_or_replace.assert_not_called()


@pytest.mark.asyncio
async def test_get_track_audio_metadata_prefers_smart_fades() -> None:
    """bpm/key come from smart_fades even when another AA provider wrote them later."""
    c = _analysis_controller_with_rows(
        [
            _aa_row(SMART_FADES_ANALYSIS_DOMAIN, 1, bpm=128.0, key="F#", mode="minor"),
            _aa_row(SONIC_ANALYSIS_DOMAIN, 2, bpm=100.0),
        ]
    )
    result = await c.get_track_audio_metadata(_track_with_mapping())
    assert result is not None
    assert result.bpm == 128.0
    assert result.musical_key == "F# minor"
    assert result.camelot_key == "11A"


@pytest.mark.asyncio
async def test_get_track_audio_metadata_key_without_mode() -> None:
    """musical_key falls back to the bare pitch class when no mode was detected."""
    c = _analysis_controller_with_rows([_aa_row(SMART_FADES_ANALYSIS_DOMAIN, 1, key="C")])
    result = await c.get_track_audio_metadata(_track_with_mapping())
    assert result is not None
    assert result.bpm is None
    assert result.musical_key == "C"
    assert result.camelot_key is None


@pytest.mark.asyncio
async def test_get_track_audio_metadata_none_without_relevant_analysis() -> None:
    """No AudioMetadata when stored analysis has neither bpm nor key."""
    c = _analysis_controller_with_rows(
        [_aa_row(SONIC_ANALYSIS_DOMAIN, 1, loudness_integrated=-7.5)]
    )
    assert await c.get_track_audio_metadata(_track_with_mapping()) is None


@pytest.mark.asyncio
async def test_get_track_audio_metadata_asks_the_copy_playback_would_pick_first() -> None:
    """The mappings are tried in playback order, so the best copy's analysis is returned."""
    c = _analysis_controller_with_rows([_aa_row(SMART_FADES_ANALYSIS_DOMAIN, 1, bpm=128.0)])
    track = _track_with_mapping(item_id="lofi")
    track.provider_mappings.add(
        ProviderMapping(
            item_id="hifi",
            provider_domain="test-provider",
            provider_instance="test-provider",
            audio_format=AudioFormat(content_type=ContentType.FLAC),
        )
    )

    result = await c.get_track_audio_metadata(track)

    assert result is not None
    query = cast("AsyncMock", c.database.get_rows_from_query)
    assert query.await_args_list[0].args[1]["item_id"] == "hifi"


@pytest.mark.asyncio
async def test_get_track_audio_metadata_energy_level_prefers_loudness_provider() -> None:
    """The energy level uses a loudness provider's value over Sonic Analysis' own loudness."""
    rows: list[Mapping[str, Any]] = [
        _aa_row(SONIC_ANALYSIS_DOMAIN, 1, brightness=0.2, arousal=0.6, loudness_integrated=-20.0),
        _aa_row(PROVIDER_LOUDNESS_DOMAIN, 2, loudness_integrated=-8.0),
    ]
    c = _analysis_controller_with_rows(rows)
    result = await c.get_track_audio_metadata(_track_with_mapping())
    assert result is not None
    assert result.energy_level == 9


@pytest.mark.asyncio
async def test_get_wave_form_returns_rms_bins() -> None:
    """wave_form returns the stored RMS energy bins as a plain list of floats."""
    rms = np.linspace(0.0, 1.0, 1800, dtype=np.float32).tolist()
    c = _analysis_controller_with_rows([_aa_row(SMART_FADES_ANALYSIS_DOMAIN, 1, rms_energy=rms)])
    result = await c.get_wave_form("track-1", "test-provider")
    assert result is not None
    assert len(result) == 1800
    assert result[0] == pytest.approx(0.0)
    assert result[-1] == pytest.approx(1.0)
    assert all(isinstance(v, float) for v in result)


@pytest.mark.asyncio
async def test_get_wave_form_none_without_rms() -> None:
    """wave_form returns None when no AA provider stored RMS energy."""
    c = _analysis_controller_with_rows([_aa_row(SMART_FADES_ANALYSIS_DOMAIN, 1, bpm=120.0)])
    assert await c.get_wave_form("track-1", "test-provider") is None


# --- radio sessions shared by every buffer that plays the station ---

_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
_PCM_CHUNK = b"\x00" * _PCM_FORMAT.pcm_sample_size
_STATION_URI = "test://radio/station"


@contextlib.asynccontextmanager
async def _realtime_controller(provider: MagicMock) -> AsyncGenerator[AudioAnalysisController]:
    """Yield a controller that offers every session to provider, ending its tasks afterwards."""
    controller = _make_controller()
    tasks: list[asyncio.Future[Any]] = []

    def _create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        # tasks start eagerly, as mass.create_task does
        task = asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True)
        tasks.append(task)
        return task

    mass = cast("MagicMock", controller.mass)
    mass.create_task = MagicMock(side_effect=_create_task)
    mass.get_providers = MagicMock(return_value=[provider])
    mass.get_provider = MagicMock(return_value=provider)
    try:
        yield controller
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _make_realtime_provider() -> MagicMock:
    provider = _make_aa_provider("prov-1")
    provider.name = "prov-1"
    provider.start_analysis = AsyncMock(return_value=True)
    provider.finalize = AsyncMock(return_value=None)
    return provider


def _make_stream(queue_id: str, media_type: MediaType = MediaType.RADIO) -> MagicMock:
    sd = MagicMock()
    sd.uri = _STATION_URI if media_type == MediaType.RADIO else f"test://track/{queue_id}"
    sd.media_type = media_type
    sd.queue_id = queue_id
    sd.duration = None
    return sd


def _rolling_buffer() -> AudioBuffer:
    return AudioBuffer(_PCM_FORMAT, mode=BufferMode.ROLLING)


async def _settle() -> None:
    """Let the analysis tasks run until they wait for audio again."""
    for _ in range(50):
        await asyncio.sleep(0)


def _session_keys(provider: MagicMock) -> list[str]:
    """Return the session keys the provider was started with, in order."""
    return [call.kwargs["session_id"] for call in provider.start_analysis.await_args_list]


@pytest.mark.asyncio
async def test_radio_second_queue_keeps_analysis_after_first_queue_stops() -> None:
    """A second buffer on the station joins the session, which goes on when the first stops."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        buffer_a, buffer_b = _rolling_buffer(), _rolling_buffer()
        await controller.start_analysis(buffer_a, _make_stream("queue-a"))
        await buffer_a._put(_PCM_CHUNK)
        await controller.start_analysis(buffer_b, _make_stream("queue-b"))
        await _settle()
        provider.start_analysis.assert_awaited_once()

        await buffer_a.clear()
        await buffer_b._put(_PCM_CHUNK)
        await _settle()

        assert provider.process_pcm_chunk.await_count == 2
        provider.cancel.assert_not_called()


@pytest.mark.asyncio
async def test_radio_session_hands_over_on_end_of_stream() -> None:
    """A buffer that reaches its end hands the session over to another buffer of the station."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        buffer_a, buffer_b = _rolling_buffer(), _rolling_buffer()
        await controller.start_analysis(buffer_a, _make_stream("queue-a"))
        await controller.start_analysis(buffer_b, _make_stream("queue-b"))
        await buffer_a._set_eof()
        await buffer_b._put(_PCM_CHUNK)
        await _settle()

        provider.process_pcm_chunk.assert_awaited_once()
        provider.finalize.assert_not_called()
        provider.cancel.assert_not_called()


@pytest.mark.asyncio
async def test_radio_session_hands_over_when_its_buffer_fails() -> None:
    """A buffer whose source fails hands the session over to another buffer of the station."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        buffer_a, buffer_b = _rolling_buffer(), _rolling_buffer()
        await controller.start_analysis(buffer_a, _make_stream("queue-a"))
        await controller.start_analysis(buffer_b, _make_stream("queue-b"))
        buffer_a._producer_error = AudioError("connection lost")
        await buffer_a._notify_on_producer_error()
        await buffer_b._put(_PCM_CHUNK)
        await _settle()

        provider.process_pcm_chunk.assert_awaited_once()
        provider.cancel.assert_not_called()


@pytest.mark.parametrize("ends_cleanly", [False, True])
@pytest.mark.asyncio
async def test_radio_session_ends_with_its_last_buffer(ends_cleanly: bool) -> None:
    """The session is cancelled when its last buffer goes, and finalized when it ends cleanly."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        buffer_a, buffer_b = _rolling_buffer(), _rolling_buffer()
        await controller.start_analysis(buffer_a, _make_stream("queue-a"))
        await controller.start_analysis(buffer_b, _make_stream("queue-b"))
        await buffer_a.clear()
        await _settle()
        provider.cancel.assert_not_called()

        if ends_cleanly:
            await buffer_b._set_eof()
        else:
            await buffer_b.clear()
        await _settle()

        (session_key,) = _session_keys(provider)
        if ends_cleanly:
            provider.finalize.assert_called_once_with(session_key)
            provider.cancel.assert_not_called()
        else:
            provider.cancel.assert_called_once_with(session_key)
            provider.finalize.assert_not_called()
        assert not controller._active_sessions
        assert not controller._workers


@pytest.mark.asyncio
async def test_radio_session_skips_ahead_when_falling_behind() -> None:
    """Audio played before the reader got to it is skipped, and the session goes on."""
    release = asyncio.Event()

    async def _busy(*_: Any) -> None:
        await release.wait()

    provider = _make_realtime_provider()
    provider.process_pcm_chunk = AsyncMock(side_effect=_busy)
    async with _realtime_controller(provider) as controller:
        audio_buffer = _rolling_buffer()
        await controller.start_analysis(audio_buffer, _make_stream("queue-a"))
        for _ in range(5):
            await audio_buffer._put(_PCM_CHUNK)
        await _settle()
        # playback takes the chunks the busy reader has not read yet
        for _ in range(4):
            await audio_buffer._get()
        release.set()
        await _settle()

        # chunk 0, then chunk 4: the first chunk the buffer still holds
        assert provider.process_pcm_chunk.await_count == 2
        provider.cancel.assert_not_called()
        assert _session_keys(provider)[0] in controller._active_sessions


@pytest.mark.asyncio
async def test_radio_restart_gets_a_session_of_its_own() -> None:
    """A stop and play on the same stream details never shares a key with the stopped session."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        streamdetails = _make_stream("queue-a")
        first_buffer = _rolling_buffer()
        await controller.start_analysis(first_buffer, streamdetails)
        await first_buffer.clear()
        # the stopped session's cancel has not run yet when the play starts
        await controller.start_analysis(_rolling_buffer(), streamdetails)
        await _settle()

        first_key, second_key = _session_keys(provider)
        assert first_key != second_key
        provider.cancel.assert_called_once_with(first_key)
        assert second_key in controller._active_sessions


@pytest.mark.asyncio
async def test_radio_stopped_while_its_providers_start_leaves_nothing_behind() -> None:
    """A station whose only buffer goes while the providers start ends its session cleanly."""
    starting = asyncio.Event()
    release = asyncio.Event()

    async def _slow_start(**_: Any) -> bool:
        starting.set()
        await release.wait()
        return True

    provider = _make_realtime_provider()
    provider.start_analysis = AsyncMock(side_effect=_slow_start)
    async with _realtime_controller(provider) as controller:
        audio_buffer = _rolling_buffer()
        start = asyncio.create_task(
            controller.start_analysis(audio_buffer, _make_stream("queue-a"))
        )
        await starting.wait()
        await audio_buffer.clear()
        release.set()
        await start
        await _settle()

        (session_key,) = _session_keys(provider)
        assert not controller._workers
        assert not controller._active_sessions
        assert not controller._radio_analyses
        provider.cancel.assert_called_once_with(session_key)


@pytest.mark.asyncio
async def test_radio_session_is_not_evicted_by_a_queue_moving_on_to_tracks() -> None:
    """The per-queue session cap of tracks never ends a radio session another queue plays."""
    provider = _make_realtime_provider()
    async with _realtime_controller(provider) as controller:
        buffer_a, buffer_b = _rolling_buffer(), _rolling_buffer()
        await controller.start_analysis(buffer_a, _make_stream("queue-a"))
        await controller.start_analysis(buffer_b, _make_stream("queue-b"))
        await buffer_a.clear()
        for i in range(REALTIME_ANALYSIS_MAX_SESSIONS):
            track = _make_stream("queue-a", MediaType.TRACK)
            track.uri = f"test://track/{i}"
            await controller.start_analysis(AudioBuffer(_PCM_FORMAT), track)
        await buffer_b._put(_PCM_CHUNK)
        await _settle()

        radio_key = _session_keys(provider)[0]
        assert radio_key in controller._active_sessions
        assert call(radio_key) not in provider.cancel.call_args_list
        provider.process_pcm_chunk.assert_any_await(radio_key, _PCM_CHUNK)


@pytest.mark.asyncio
async def test_track_session_is_dropped_when_falling_behind() -> None:
    """A track session still ends when the reader falls behind the buffer."""
    release = asyncio.Event()

    async def _busy(*_: Any) -> None:
        await release.wait()

    provider = _make_realtime_provider()
    provider.process_pcm_chunk = AsyncMock(side_effect=_busy)
    async with _realtime_controller(provider) as controller:
        audio_buffer = _rolling_buffer()
        streamdetails = _make_stream("queue-a", MediaType.TRACK)
        await controller.start_analysis(audio_buffer, streamdetails)
        for _ in range(5):
            await audio_buffer._put(_PCM_CHUNK)
        await _settle()
        for _ in range(4):
            await audio_buffer._get()
        release.set()
        await _settle()

        provider.process_pcm_chunk.assert_awaited_once()
        provider.cancel.assert_called_once_with(streamdetails.uri)
        assert not controller._active_sessions
