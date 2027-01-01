"""Tests for the AudioAnalysisProvider base class lifecycle."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType
from music_assistant_models.errors import UnsupportedSystemError
from music_assistant_models.media_items import AudioFormat

from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import (
    AnalysisSessionData,
    AudioAnalysisProvider,
    InstrumentedSemaphore,
    RemoteOnlyAnalysisProvider,
    host_can_analyse,
)
from tests.common import collect_loop_errors

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from music_assistant_models.streamdetails import StreamDetails


class _StubProvider(AudioAnalysisProvider):
    """Minimal concrete provider for base-class tests."""

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        return True

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        return None

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        return None


def _provider_arguments() -> tuple[MagicMock, MagicMock, MagicMock]:
    """Return a mocked server, manifest and config for a provider."""
    mass = MagicMock()
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    mass.streams.audio_analysis.set_audio_analysis = AsyncMock()
    mass.streams.audio_analysis.record_analysis_failure = AsyncMock()
    mass.streams.audio_analysis.clear_analysis_failure = AsyncMock()
    mass.streams.audio_analysis.worker_pool.take.return_value = None
    manifest = MagicMock()
    manifest.domain = "test_stub_provider"
    config = MagicMock()
    config.get_value = MagicMock(return_value="GLOBAL")
    return mass, manifest, config


def _make_provider() -> _StubProvider:
    return _StubProvider(*_provider_arguments(), supported_features=set())


@pytest.mark.asyncio
async def test_abort_records_a_blocking_failure_and_drops_the_session() -> None:
    """abort() records the failure with no retry time so the track stays skipped."""
    provider = _make_provider()
    session = MagicMock(worker=None)
    provider._sessions["sess"] = session
    provider._record_failure = AsyncMock()  # type: ignore[method-assign]

    await provider.abort("sess", "audio processing failed (boom)")

    assert "sess" not in provider._sessions
    provider._record_failure.assert_awaited_once_with(
        session, "audio processing failed (boom)", None
    )


@pytest.mark.asyncio
async def test_abort_forwards_the_retry_time() -> None:
    """A retry time given to abort() reaches the failure record unchanged."""
    provider = _make_provider()
    session = MagicMock(worker=None)
    provider._sessions["sess"] = session
    provider._record_failure = AsyncMock()  # type: ignore[method-assign]
    retry_at = datetime(2026, 9, 2, tzinfo=UTC)

    await provider.abort("sess", "models are not loaded", retry_at)

    provider._record_failure.assert_awaited_once_with(session, "models are not loaded", retry_at)


@pytest.mark.asyncio
async def test_abort_runs_cancel_for_subclass_cleanup() -> None:
    """abort() delegates teardown to cancel() so subclass resource cleanup runs."""
    provider = _make_provider()
    provider._sessions["sess"] = MagicMock()
    provider._record_failure = AsyncMock()  # type: ignore[method-assign]
    provider.cancel = AsyncMock()  # type: ignore[method-assign]

    await provider.abort("sess", "audio processing failed (boom)")

    provider.cancel.assert_awaited_once_with("sess")
    provider._record_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_abort_on_unknown_session_records_nothing() -> None:
    """Aborting a session that already ended must not record a failure."""
    provider = _make_provider()
    provider._record_failure = AsyncMock()  # type: ignore[method-assign]

    await provider.abort("missing", "audio processing failed (boom)")

    provider._record_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_analysis_default_is_noop() -> None:
    """Default post_analysis must be a no-op that returns None."""
    provider = _make_provider()
    streamdetails = MagicMock()
    analysis = AudioAnalysisData()
    await provider.post_analysis(streamdetails, analysis)


@pytest.mark.asyncio
async def test_finalize_calls_post_analysis_when_finalize_returns_analysis() -> None:
    """When _finalize returns analysis, finalize must call post_analysis with it."""
    provider = _make_provider()
    streamdetails = MagicMock()
    audio_format = MagicMock()
    analysis = AudioAnalysisData(loudness_integrated=-14.0)

    provider._finalize = AsyncMock(return_value=analysis)  # type: ignore[method-assign]
    provider.post_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await provider.start_analysis("session-1", streamdetails, audio_format)
    await provider.finalize("session-1")

    provider.post_analysis.assert_awaited_once_with(streamdetails, analysis)
    assert "session-1" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_skips_post_analysis_when_finalize_returns_none() -> None:
    """When _finalize returns None, post_analysis must NOT be called."""
    provider = _make_provider()
    streamdetails = MagicMock()
    audio_format = MagicMock()

    provider._finalize = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider.post_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await provider.start_analysis("session-2", streamdetails, audio_format)
    await provider.finalize("session-2")

    provider.post_analysis.assert_not_awaited()
    assert "session-2" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_swallows_finalize_exception_and_skips_post_analysis() -> None:
    """If _finalize raises, post_analysis must not be called and the exception must not propagate."""
    provider = _make_provider()
    streamdetails = MagicMock()
    audio_format = MagicMock()

    provider._finalize = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    provider.post_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await provider.start_analysis("session-3", streamdetails, audio_format)
    await provider.finalize("session-3")

    provider.post_analysis.assert_not_awaited()
    assert "session-3" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_swallows_post_analysis_exception() -> None:
    """post_analysis raising must be caught; the analysis row stays valid."""
    provider = _make_provider()
    streamdetails = MagicMock()
    audio_format = MagicMock()
    analysis = AudioAnalysisData()

    provider._finalize = AsyncMock(return_value=analysis)  # type: ignore[method-assign]
    provider.post_analysis = AsyncMock(side_effect=RuntimeError("tag write failed"))  # type: ignore[method-assign]

    await provider.start_analysis("session-4", streamdetails, audio_format)
    # Must not raise
    await provider.finalize("session-4")

    provider.post_analysis.assert_awaited_once()
    assert "session-4" not in provider._sessions


@pytest.mark.asyncio
async def test_start_analysis_skips_tracks_over_max_duration() -> None:
    """A provider with max_analysis_duration set rejects longer tracks before any DB/work."""
    provider = _make_provider()
    provider.max_analysis_duration = 1800.0
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.duration = 7200  # 2 hours

    accepted = await provider.start_analysis("s", streamdetails, MagicMock())

    assert accepted is False
    provider._start_analysis.assert_not_awaited()
    # The duration gate comes first, so the version lookup is skipped too.
    version_lookup = provider.mass.streams.audio_analysis.get_audio_analysis_version
    version_lookup.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_start_analysis_allows_tracks_under_max_duration() -> None:
    """Tracks within the cap proceed to the provider's own _start_analysis."""
    provider = _make_provider()
    provider.max_analysis_duration = 1800.0
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.duration = 240

    assert await provider.start_analysis("s", streamdetails, MagicMock()) is True
    provider._start_analysis.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_analysis_no_duration_cap_by_default() -> None:
    """With max_analysis_duration unset, even a very long track is accepted."""
    provider = _make_provider()
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.duration = 99999

    assert await provider.start_analysis("s", streamdetails, MagicMock()) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "accepted"),
    [
        pytest.param(MediaType.RADIO, True, id="station"),
        pytest.param(MediaType.TRACK, False, id="track"),
    ],
)
async def test_start_analysis_analyses_a_station_again_despite_a_stored_analysis(
    media_type: MediaType, accepted: bool
) -> None:
    """A station is analysed on every play; another item with an up-to-date analysis is not."""
    provider = _make_provider()
    cast(
        "AsyncMock", provider.mass.streams.audio_analysis.get_audio_analysis_version
    ).return_value = provider.analysis_version
    start = AsyncMock(return_value=True)
    provider._start_analysis = start  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.media_type = media_type
    streamdetails.duration = None

    assert await provider.start_analysis("s", streamdetails, MagicMock()) is accepted
    assert start.await_count == int(accepted)


@pytest.mark.asyncio
async def test_run_offloaded_acquires_semaphore_when_present() -> None:
    """_run_offloaded holds the controller's analysis semaphore while the work runs."""
    provider = _make_provider()
    semaphore = InstrumentedSemaphore(1)
    provider.mass.streams.audio_analysis.analysis_semaphore = semaphore

    def _work() -> bool:
        # Runs in the worker thread; the cap must already be held here.
        return semaphore.locked()

    held_during = await provider._run_offloaded(_work)
    assert held_during is True
    assert not semaphore.locked()


@pytest.mark.asyncio
async def test_run_offloaded_without_cap_runs_plainly() -> None:
    """With no real semaphore configured, _run_offloaded still runs the work and forwards args."""
    provider = _make_provider()
    # The MagicMock attribute is not an asyncio.Semaphore, so this falls back to a plain thread.
    result = await provider._run_offloaded(lambda value: value * 2, 21)
    assert result == 42


@pytest.mark.asyncio
async def test_run_offloaded_timed_returns_result_and_execution_seconds() -> None:
    """_run_offloaded_timed forwards args and reports the callable's own execution time."""
    provider = _make_provider()

    def _work(value: int) -> int:
        time.sleep(0.05)
        return value * 2

    result, seconds = await provider._run_offloaded_timed(_work, 21)
    assert result == 42
    assert seconds >= 0.05


@pytest.mark.asyncio
async def test_run_offloaded_holds_permit_until_thread_finishes_on_cancel() -> None:
    """Cancelling the awaiter must not free the permit while the worker thread is still running."""
    provider = _make_provider()
    semaphore = InstrumentedSemaphore(1)
    provider.mass.streams.audio_analysis.analysis_semaphore = semaphore

    started = threading.Event()
    may_finish = threading.Event()

    def _blocking() -> str:
        started.set()
        may_finish.wait(timeout=5)
        return "done"

    task = asyncio.create_task(provider._run_offloaded(_blocking))
    assert await asyncio.to_thread(started.wait, 5)  # thread is running, permit acquired
    assert semaphore.locked()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Awaiter cancelled, but the thread is still running — the permit must NOT be freed yet.
    assert semaphore.locked()

    may_finish.set()  # let the thread complete; the done-callback then releases the permit
    for _ in range(100):
        if not semaphore.locked():
            break
        await asyncio.sleep(0.02)
    assert not semaphore.locked()


@pytest.mark.asyncio
async def test_run_offloaded_worker_failure_after_cancel_logs_no_loop_error() -> None:
    """A worker failing after the awaiter was cancelled must not be reported to the loop."""
    provider = _make_provider()
    semaphore = InstrumentedSemaphore(1)
    provider.mass.streams.audio_analysis.analysis_semaphore = semaphore

    started = threading.Event()
    may_finish = threading.Event()

    def _failing() -> str:
        started.set()
        may_finish.wait(timeout=5)
        raise RuntimeError("boom")

    with collect_loop_errors() as reported:
        task = asyncio.create_task(provider._run_offloaded(_failing))
        assert await asyncio.to_thread(started.wait, 5)  # thread is running, permit acquired
        assert semaphore.locked()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # release the worker only once the cancellation is fully processed, so the failure
        # reliably lands after the awaiter has already given up -- releasing earlier would
        # let the failure race the cancellation and pass even on the buggy shield-based code
        may_finish.set()

        # the done-callback releases the permit once the worker (and its failure) is
        # observed, so waiting for that also gives any (buggy) loop report time to land
        for _ in range(100):
            if not semaphore.locked():
                break
            await asyncio.sleep(0.02)
        assert not semaphore.locked()  # permit still released despite the failure

    assert reported == []


@pytest.mark.asyncio
async def test_run_offloaded_serializes_to_one_while_streaming() -> None:
    """While a player is streaming, offloads run one at a time even if the semaphore allows more."""
    provider = _make_provider()
    ctrl = provider.mass.streams.audio_analysis
    ctrl.analysis_semaphore = InstrumentedSemaphore(4)  # plenty of permits
    ctrl.analysis_solo_lock = asyncio.Lock()
    ctrl.analysis_executor = None  # fall back to asyncio.to_thread
    ctrl.playback_active = MagicMock(return_value=True)  # type: ignore[method-assign]

    first_started = threading.Event()
    first_may_finish = threading.Event()
    second_started = threading.Event()

    def _first() -> str:
        first_started.set()
        first_may_finish.wait(timeout=5)
        return "first"

    def _second() -> str:
        second_started.set()
        return "second"

    t1 = asyncio.create_task(provider._run_offloaded(_first))
    assert await asyncio.to_thread(first_started.wait, 5)

    # The second offload must block on the solo lock while the first holds it.
    t2 = asyncio.create_task(provider._run_offloaded(_second))
    await asyncio.sleep(0.1)
    assert not second_started.is_set()

    first_may_finish.set()
    assert await t1 == "first"
    assert await t2 == "second"
    assert second_started.is_set()


@pytest.mark.asyncio
async def test_run_offloaded_runs_concurrently_when_idle() -> None:
    """With no player streaming, the solo lock is not taken and offloads overlap up to the cap."""
    provider = _make_provider()
    ctrl = provider.mass.streams.audio_analysis
    ctrl.analysis_semaphore = InstrumentedSemaphore(4)
    ctrl.analysis_solo_lock = asyncio.Lock()
    ctrl.analysis_executor = None
    ctrl.playback_active = MagicMock(return_value=False)  # type: ignore[method-assign]

    first_started = threading.Event()
    first_may_finish = threading.Event()
    second_started = threading.Event()

    def _first() -> str:
        first_started.set()
        first_may_finish.wait(timeout=5)
        return "first"

    def _second() -> str:
        second_started.set()
        return "second"

    t1 = asyncio.create_task(provider._run_offloaded(_first))
    assert await asyncio.to_thread(first_started.wait, 5)
    t2 = asyncio.create_task(provider._run_offloaded(_second))
    # Idle: the second offload runs without waiting for the first to finish.
    assert await asyncio.to_thread(second_started.wait, 5)

    first_may_finish.set()
    await asyncio.gather(t1, t2)


@pytest.mark.asyncio
async def test_run_offloaded_uses_dedicated_executor_when_present() -> None:
    """Offloads run on the controller's dedicated (niced) analysis pool when configured."""
    provider = _make_provider()
    ctrl = provider.mass.streams.audio_analysis
    ctrl.analysis_semaphore = InstrumentedSemaphore(1)
    ctrl.analysis_solo_lock = None  # not an asyncio.Lock -> solo step skipped
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis")
    ctrl.analysis_executor = executor
    try:
        thread_name = await provider._run_offloaded(lambda: threading.current_thread().name)
    finally:
        executor.shutdown(wait=False)
    assert thread_name.startswith("analysis")


@pytest.mark.asyncio
async def test_run_offloaded_releases_permit_if_scheduling_fails() -> None:
    """A failure to schedule the worker must release the permit, not leak it."""
    provider = _make_provider()
    semaphore = InstrumentedSemaphore(1)
    provider.mass.streams.audio_analysis.analysis_semaphore = semaphore

    with (
        patch(
            "music_assistant.models.audio_analysis_provider.asyncio.to_thread",
            side_effect=RuntimeError("cannot schedule"),
        ),
        pytest.raises(RuntimeError, match="cannot schedule"),
    ):
        await provider._run_offloaded(lambda: "x")

    assert not semaphore.locked()  # permit released despite the failure


def test_audio_analysis_error_carries_reason_and_retry() -> None:
    """AudioAnalysisError exposes reason and retry_at; retry_at defaults to None."""
    err = AudioAnalysisError("bad file")
    assert err.reason == "bad file"
    assert err.retry_at is None

    when = datetime(2030, 1, 1, tzinfo=UTC)
    err2 = AudioAnalysisError("offline", retry_at=when)
    assert err2.retry_at == when
    assert str(err2) == "offline"


def test_audio_analysis_error_rejects_naive_retry_at() -> None:
    """A naive (tz-unaware) retry_at is rejected to avoid silent epoch skew."""
    with pytest.raises(ValueError, match="timezone-aware"):
        AudioAnalysisError("x", retry_at=datetime(2030, 1, 1))  # noqa: DTZ001


@pytest.mark.asyncio
async def test_finalize_records_classified_failure_on_audio_analysis_error() -> None:
    """A raised AudioAnalysisError in _finalize records reason + retry_at and skips persist."""
    provider = _make_provider()
    streamdetails = MagicMock()
    streamdetails.item_id = "track-1"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = "track"
    when = datetime(2030, 1, 1, tzinfo=UTC)

    provider._finalize = AsyncMock(  # type: ignore[method-assign]
        side_effect=AudioAnalysisError("no usable audio frames extracted", retry_at=when)
    )

    await provider.start_analysis("s1", streamdetails, MagicMock())
    await provider.finalize("s1")

    rec = cast("AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure)
    rec.assert_awaited_once()
    kwargs = rec.call_args.kwargs
    assert kwargs["reason"] == "no usable audio frames extracted"
    assert kwargs["retry_at"] == when
    assert kwargs["aa_provider_domain"] == "test_stub_provider"
    cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis).assert_not_awaited()
    assert "s1" not in provider._sessions


@pytest.mark.asyncio
async def test_record_failure_passes_provider_analysis_version() -> None:
    """Failures are recorded at the provider's analysis_version so a version bump unblocks them."""
    provider = _make_provider()
    provider.analysis_version = 7
    streamdetails = MagicMock()
    streamdetails.item_id = "track-3"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = "track"

    provider._finalize = AsyncMock(side_effect=AudioAnalysisError("boom"))  # type: ignore[method-assign]

    await provider.start_analysis("s5", streamdetails, MagicMock())
    await provider.finalize("s5")

    rec = cast("AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure)
    rec.assert_awaited_once()
    assert rec.call_args.kwargs["analysis_version"] == 7


@pytest.mark.asyncio
async def test_finalize_records_never_retry_on_generic_exception() -> None:
    """A generic exception in _finalize records str(err) with retry_at None."""
    provider = _make_provider()
    streamdetails = MagicMock()
    streamdetails.item_id = "track-2"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = "track"

    provider._finalize = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await provider.start_analysis("s2", streamdetails, MagicMock())
    await provider.finalize("s2")

    rec = cast("AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure)
    rec.assert_awaited_once()
    assert rec.call_args.kwargs["reason"] == "boom"
    assert rec.call_args.kwargs["retry_at"] is None
    assert "s2" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_no_record_on_none_return() -> None:
    """A plain None return from _finalize records nothing (deliberate skip)."""
    provider = _make_provider()
    streamdetails = MagicMock()
    provider._finalize = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await provider.start_analysis("s3", streamdetails, MagicMock())
    await provider.finalize("s3")

    cast(
        "AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure
    ).assert_not_awaited()


@pytest.mark.asyncio
async def test_start_analysis_records_on_audio_analysis_error() -> None:
    """A raised AudioAnalysisError in _start_analysis records the failure and rejects."""
    provider = _make_provider()
    streamdetails = MagicMock()
    streamdetails.item_id = "track-4"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = "track"

    provider._start_analysis = AsyncMock(  # type: ignore[method-assign]
        side_effect=AudioAnalysisError("unsupported codec")
    )

    accepted = await provider.start_analysis("s4", streamdetails, MagicMock())

    assert accepted is False
    rec = cast("AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure)
    rec.assert_awaited_once()
    assert rec.call_args.kwargs["reason"] == "unsupported codec"
    assert "s4" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_swallows_recorder_error() -> None:
    """If record_analysis_failure raises, finalize must not propagate and must still clean up."""
    provider = _make_provider()
    provider.logger = MagicMock()
    streamdetails = MagicMock()
    streamdetails.item_id = "track-x"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = "track"
    provider._finalize = AsyncMock(  # type: ignore[method-assign]
        side_effect=AudioAnalysisError("boom")
    )
    aa = cast("MagicMock", provider.mass.streams.audio_analysis)
    aa.record_analysis_failure = AsyncMock(side_effect=sqlite3.OperationalError("db down"))

    await provider.start_analysis("sx", streamdetails, MagicMock())
    # Must not raise despite the recorder failing.
    await provider.finalize("sx")

    provider.logger.warning.assert_called()
    assert "sx" not in provider._sessions


@pytest.mark.asyncio
async def test_ensure_models_loaded_loads_once() -> None:
    """Concurrent ensure_models_loaded calls load the heavy models a single time."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    calls = 0

    async def _load() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)

    provider._load_models = _load  # type: ignore[method-assign]

    results = await asyncio.gather(*(provider.ensure_models_loaded() for _ in range(5)))

    assert all(results)
    assert calls == 1
    assert provider._models_loaded is True


@pytest.mark.asyncio
async def test_unload_idle_models_frees_then_reloads() -> None:
    """unload_idle_models frees the models; the next ensure reloads them."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    load_calls = 0
    free_calls = 0

    async def _load() -> None:
        nonlocal load_calls
        load_calls += 1

    def _free() -> None:
        nonlocal free_calls
        free_calls += 1

    provider._load_models = _load  # type: ignore[method-assign]
    provider._free_models = _free  # type: ignore[method-assign]

    await provider.ensure_models_loaded()
    await provider.unload_idle_models()
    assert free_calls == 1
    assert provider._models_loaded is False

    await provider.ensure_models_loaded()
    assert load_calls == 2  # reloaded on demand
    assert provider._models_loaded is True


@pytest.mark.asyncio
async def test_start_analysis_rejects_when_model_load_fails() -> None:
    """A provider whose model load fails declines the session instead of starting it."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def _load() -> None:
        raise RuntimeError("model load boom")

    provider._load_models = _load  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.duration = 120

    assert await provider.start_analysis("s", streamdetails, MagicMock()) is False
    provider._start_analysis.assert_not_awaited()
    assert provider._models_loaded is False


@pytest.mark.asyncio
async def test_unload_cancels_in_flight_finalize_before_freeing_models() -> None:
    """unload() cancels a running finalize and frees the models only once it has unwound."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    started = asyncio.Event()
    running = False
    cancelled = False
    freed_while_running = False

    async def _finalize(session_id: str) -> AudioAnalysisData | None:  # noqa: ARG001
        nonlocal running, cancelled
        running = True
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            running = False
        return None

    def _free() -> None:
        nonlocal freed_while_running
        if running:
            freed_while_running = True

    provider._load_models = AsyncMock()  # type: ignore[method-assign]
    provider._free_models = _free  # type: ignore[method-assign]
    provider._finalize = _finalize  # type: ignore[method-assign]

    await provider.ensure_models_loaded()
    task = asyncio.create_task(provider.finalize("s-inflight"))
    await started.wait()
    assert provider._finalize_tasks == {task}

    await asyncio.wait_for(provider.unload(), timeout=5)

    assert cancelled is True
    assert freed_while_running is False
    assert task.cancelled()
    assert not provider._finalize_tasks
    assert provider._models_loaded is False
    recorder = cast("AsyncMock", provider.mass.streams.audio_analysis.record_analysis_failure)
    recorder.assert_not_awaited()


@pytest.mark.asyncio
async def test_unload_frees_models_when_no_finalize_in_flight() -> None:
    """unload() with nothing in flight frees the models as before."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    free_calls = 0

    def _free() -> None:
        nonlocal free_calls
        free_calls += 1

    provider._load_models = AsyncMock()  # type: ignore[method-assign]
    provider._free_models = _free  # type: ignore[method-assign]

    await provider.ensure_models_loaded()
    assert provider._models_loaded is True

    await asyncio.wait_for(provider.unload(), timeout=5)

    assert free_calls == 1
    assert provider._models_loaded is False


@pytest.mark.asyncio
async def test_unload_from_within_finalize_does_not_cancel_itself() -> None:
    """A finalize that reaches unload() must not cancel the task it is running on."""
    provider = _make_provider()
    provider.has_unloadable_models = True

    async def _finalize(session_id: str) -> AudioAnalysisData | None:  # noqa: ARG001
        await provider.unload()
        return None

    provider._load_models = AsyncMock()  # type: ignore[method-assign]
    provider._free_models = MagicMock()  # type: ignore[method-assign]
    provider._finalize = _finalize  # type: ignore[method-assign]

    await provider.ensure_models_loaded()
    await asyncio.wait_for(provider.finalize("s-self"), timeout=5)

    assert provider._models_loaded is False
    assert not provider._finalize_tasks


@pytest.mark.asyncio
async def test_finalize_is_skipped_while_unloading() -> None:
    """A finalize issued while unloading runs no inference, registers nothing, clears its session."""
    provider = _make_provider()
    provider._finalize = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider._sessions["s-gate"] = MagicMock(worker=None)
    provider.unloading = True

    await provider.finalize("s-gate")

    provider._finalize.assert_not_awaited()
    assert not provider._finalize_tasks
    assert "s-gate" not in provider._sessions


@pytest.mark.asyncio
async def test_finalize_started_during_unload_does_not_run_inference() -> None:
    """A finalize registered while unload() unwinds must not infer against models being freed."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    finalized: list[str] = []
    late_task: asyncio.Task[None] | None = None
    started = asyncio.Event()

    async def _finalize(session_id: str) -> AudioAnalysisData | None:
        nonlocal late_task
        finalized.append(session_id)
        if session_id != "s-first":
            return None
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # mirrors the controller resolving the provider and finalizing another session
            # while unload() is suspended awaiting this cancellation
            late_task = asyncio.create_task(provider.finalize("s-late"))
            raise
        return None

    provider._load_models = AsyncMock()  # type: ignore[method-assign]
    provider._free_models = MagicMock()  # type: ignore[method-assign]
    provider._finalize = _finalize  # type: ignore[method-assign]

    await provider.ensure_models_loaded()
    first = asyncio.create_task(provider.finalize("s-first"))
    await started.wait()

    # mass.unload_provider sets this before it awaits provider.unload()
    provider.unloading = True
    await asyncio.wait_for(provider.unload(), timeout=5)

    assert late_task is not None
    await asyncio.wait_for(late_task, timeout=5)
    assert finalized == ["s-first"]
    assert first.cancelled()
    assert not provider._finalize_tasks


@pytest.mark.asyncio
async def test_start_analysis_declines_while_unloading() -> None:
    """A session arriving from a stale provider snapshot must not start on a dying provider."""
    provider = _make_provider()
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]
    provider.unloading = True

    accepted = await provider.start_analysis("s", MagicMock(), MagicMock())

    assert accepted is False
    provider._start_analysis.assert_not_awaited()
    # The gate comes first, so nothing downstream of it runs either.
    version_lookup = provider.mass.streams.audio_analysis.get_audio_analysis_version
    version_lookup.assert_not_awaited()  # type: ignore[attr-defined]
    assert "s" not in provider._sessions


@pytest.mark.asyncio
async def test_start_analysis_declines_without_a_worker_on_a_host_that_can_not_analyse(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A provider that does not analyse here declines quietly: no models, failure or warning."""
    provider = _make_provider()
    provider.takes_analysis_audio = True
    provider.analyses_locally = False
    provider.has_unloadable_models = True
    provider.ensure_models_loaded = AsyncMock(return_value=True)  # type: ignore[method-assign]
    provider._start_analysis = AsyncMock(return_value=True)  # type: ignore[method-assign]
    streamdetails = MagicMock()
    streamdetails.duration = 120

    audio_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=2)

    with caplog.at_level(logging.DEBUG):
        accepted = await provider.start_analysis("s", streamdetails, audio_format)

    assert accepted is False
    provider.mass.streams.audio_analysis.worker_pool.take.assert_called_once_with(  # type: ignore[attr-defined]
        "s", "test_stub_provider", 1
    )
    provider.ensure_models_loaded.assert_not_awaited()
    provider._start_analysis.assert_not_awaited()
    record_failure = provider.mass.streams.audio_analysis.record_analysis_failure
    record_failure.assert_not_awaited()  # type: ignore[attr-defined]
    assert "s" not in provider._sessions
    assert [record for record in caplog.records if record.levelno > logging.DEBUG] == []


@pytest.mark.parametrize("workers", [[], [MagicMock()]], ids=["no-worker", "worker-paired"])
@pytest.mark.asyncio
async def test_host_that_passes_the_hardware_check_analyses_itself(workers: list[Any]) -> None:
    """A host that passes the check analyses itself, whether a worker is paired or not."""
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = workers

    with patch(
        "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements",
        new=AsyncMock(),
    ) as check:
        can_analyse = await host_can_analyse(
            mass, feature_name="Stub", min_memory_gb=4.0, min_cpu_cores=2
        )

    assert can_analyse is True
    check.assert_awaited_once_with(
        feature_name="Stub", min_memory_gb=4.0, min_cpu_cores=2, require_ml_inference=True
    )


@pytest.mark.asyncio
async def test_host_that_fails_the_hardware_check_leaves_analysis_to_a_paired_worker() -> None:
    """A failed check is no error while a worker is paired: the host just does not analyse."""
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = [MagicMock()]

    with patch(
        "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements",
        new=AsyncMock(side_effect=UnsupportedSystemError("Stub needs more memory")),
    ):
        can_analyse = await host_can_analyse(
            mass, feature_name="Stub", min_memory_gb=4.0, min_cpu_cores=2
        )

    assert can_analyse is False


@pytest.mark.asyncio
async def test_host_that_fails_the_hardware_check_fails_without_a_paired_worker() -> None:
    """Without a paired worker a failed check stays the error of the check."""
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = []

    with (
        patch(
            "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements",
            new=AsyncMock(side_effect=UnsupportedSystemError("Stub needs more memory")),
        ),
        pytest.raises(UnsupportedSystemError, match="Stub needs more memory"),
    ):
        await host_can_analyse(mass, feature_name="Stub", min_memory_gb=4.0, min_cpu_cores=2)


@pytest.mark.asyncio
async def test_provider_for_a_host_that_can_not_analyse_tells_so_in_its_settings() -> None:
    """The settings of the remote-only provider hold one note, with the provider's name in it."""
    mass, manifest, config = _provider_arguments()
    manifest.name = "Stub Analysis"
    provider = RemoteOnlyAnalysisProvider(mass, manifest, config, supported_features=set())

    entries = await provider.get_config_entries()

    assert [(entry.key, entry.type) for entry in entries] == [
        ("analysis_on_worker_only", ConfigEntryType.ALERT)
    ]
    assert (entries[0].translation_owner, entries[0].translation_params) == (
        "core.streams",
        ["Stub Analysis"],
    )
    assert provider.analyses_locally is False


@pytest.mark.asyncio
async def test_ensure_models_loaded_declines_while_unloading() -> None:
    """Models must never be reloaded onto a provider that is on its way out."""
    provider = _make_provider()
    provider._load_models = AsyncMock()  # type: ignore[method-assign]
    provider.unloading = True

    assert await provider.ensure_models_loaded() is False
    provider._load_models.assert_not_awaited()
    assert provider._models_loaded is False


@pytest.mark.asyncio
async def test_ensure_models_loaded_declines_when_queued_behind_unload() -> None:
    """A loader already waiting on the models lock must decline once unload() has run."""
    provider = _make_provider()
    provider.has_unloadable_models = True
    loaded = False

    async def _load() -> None:
        nonlocal loaded
        loaded = True

    provider._load_models = _load  # type: ignore[method-assign]
    provider._free_models = MagicMock()  # type: ignore[method-assign]

    # Hold the lock so the loader is queued behind the unload that follows.
    await provider._models_lock.acquire()
    loader = asyncio.create_task(provider.ensure_models_loaded())
    await asyncio.sleep(0)
    # mass.unload_provider sets this before it awaits provider.unload()
    provider.unloading = True
    provider._models_lock.release()
    await provider.unload()

    assert await loader is False
    assert loaded is False
    assert provider._models_loaded is False


class _RecordingProvider(_StubProvider):
    """Provider that takes the analysis audio and keeps what its hooks are handed."""

    takes_analysis_audio = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.audio_format: AudioFormat | None = None
        self.chunks: list[bytes] = []
        self.chunks_at_finalize: list[int] = []
        self.on_chunk: Callable[[str], Awaitable[None]] | None = None

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        self.audio_format = audio_format
        return True

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        self.chunks.append(pcm_chunk)
        if self.on_chunk is not None:
            await self.on_chunk(session_id)

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        self.chunks_at_finalize.append(len(self.chunks))
        return AudioAnalysisData(duration=1.0) if session_id in self._sessions else None


def _encode(samples: np.ndarray, content_type: ContentType) -> bytes:
    """Return integer samples at 16-bit scale as PCM in a sample format."""
    if content_type == ContentType.PCM_S16LE:
        return samples.astype("<i2").tobytes()
    if content_type == ContentType.PCM_S32LE:
        return (samples.astype(np.int64) << 16).astype("<i4").tobytes()
    if content_type == ContentType.PCM_F32LE:
        return (samples / 32768).astype("<f4").tobytes()
    wide = (samples.astype(np.int32) << 8).astype("<i4").reshape(-1, 1)
    return wide.view(np.uint8)[:, :3].tobytes()


def _stream_format(
    sample_rate: int, content_type: ContentType = ContentType.PCM_S16LE, channels: int = 2
) -> AudioFormat:
    bit_depth = {ContentType.PCM_S16LE: 16, ContentType.PCM_S24LE: 24}.get(content_type, 32)
    return AudioFormat(
        content_type=content_type, sample_rate=sample_rate, bit_depth=bit_depth, channels=channels
    )


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize(
    "content_type",
    [ContentType.PCM_S16LE, ContentType.PCM_S24LE, ContentType.PCM_S32LE, ContentType.PCM_F32LE],
)
async def test_analysis_audio_is_the_mean_of_the_channels(
    content_type: ContentType, channels: int
) -> None:
    """A stream up to 48 kHz arrives chunk for chunk as mono float, sample for sample."""
    provider = _RecordingProvider(*_provider_arguments())
    samples = np.random.default_rng(1).integers(-32768, 32768, size=(4410, channels))
    pcm = _encode(samples, content_type)

    await provider.start_analysis("s", MagicMock(), _stream_format(44100, content_type, channels))
    await provider.feed_pcm_chunk("s", pcm)
    await provider.feed_pcm_chunk("s", pcm)

    assert provider.audio_format == _stream_format(44100, ContentType.PCM_F32LE, 1)
    expected = (samples.sum(axis=1) / (32768 * channels)).astype("<f4").tobytes()
    assert provider.chunks == [expected, expected]


@pytest.mark.parametrize("stray", [1, 2, 3, 4, 5])
async def test_a_partial_frame_at_the_end_of_a_chunk_is_dropped(stray: int) -> None:
    """A 24-bit stereo chunk with stray bytes gives the same analysis audio as without them."""
    provider = _RecordingProvider(*_provider_arguments())
    samples = np.random.default_rng(1).integers(-32768, 32768, size=(4410, 2))
    pcm = _encode(samples, ContentType.PCM_S24LE)

    await provider.start_analysis("s", MagicMock(), _stream_format(44100, ContentType.PCM_S24LE))
    await provider.feed_pcm_chunk("s", pcm)
    await provider.feed_pcm_chunk("s", pcm + bytes(range(1, stray + 1)))
    await provider.feed_pcm_chunk("s", pcm)

    assert len(provider.chunks) == 3
    assert set(provider.chunks) == {provider.chunks[0]}


@pytest.mark.parametrize(
    ("stream_rate", "analysis_rate"),
    [
        (22050, 22050),
        (44100, 44100),
        (48000, 48000),
        (88200, 44100),
        (96000, 48000),
        (176400, 44100),
        (192000, 48000),
    ],
)
async def test_analysis_audio_is_halved_to_at_most_48_khz(
    stream_rate: int, analysis_rate: int
) -> None:
    """The provider starts at the halved rate and gets whole seconds, the rest at the end."""
    provider = _RecordingProvider(*_provider_arguments())
    time_axis = np.arange(int(stream_rate * 3.5)) / stream_rate
    tone = np.sin(2 * np.pi * 1000 * time_axis) * 16384
    pcm = _encode(np.column_stack([tone, tone]), ContentType.PCM_S16LE)
    second = stream_rate * 4

    await provider.start_analysis("s", MagicMock(), _stream_format(stream_rate))
    for start in range(0, len(pcm), second):
        await provider.feed_pcm_chunk("s", pcm[start : start + second])
    await provider.finalize("s")

    assert provider.audio_format == _stream_format(analysis_rate, ContentType.PCM_F32LE, 1)
    assert [len(chunk) // 4 for chunk in provider.chunks] == [
        *[analysis_rate] * 3,
        analysis_rate // 2,
    ]
    # _finalize came once, after the last of the audio
    assert provider.chunks_at_finalize == [4]
    audio = np.frombuffer(b"".join(provider.chunks), dtype="<f4")
    expected = np.sin(2 * np.pi * 1000 * np.arange(len(audio)) / analysis_rate) * 0.5
    edge = analysis_rate // 100
    assert np.abs(audio - expected)[edge:-edge].max() < 1e-3


async def test_a_provider_that_finalizes_itself_gets_the_held_back_audio_first() -> None:
    """Audio still held back reaches a provider that finalizes from process_pcm_chunk."""
    provider = _RecordingProvider(*_provider_arguments())

    # as a provider at its cap does: on every chunk, so on the held back ones too
    provider.on_chunk = provider.finalize
    second = b"\x00" * 96000 * 4
    await provider.start_analysis("s", MagicMock(), _stream_format(96000))
    for _ in range(4):
        await provider.feed_pcm_chunk("s", second)

    # finalized during the second chunk of the stream: all of its two seconds arrived
    assert sum(len(chunk) for chunk in provider.chunks) == 2 * 48000 * 4
    assert provider.chunks_at_finalize == [2]
    audio_analysis = provider.mass.streams.audio_analysis
    cast("AsyncMock", audio_analysis.set_audio_analysis).assert_awaited_once()
    cast("AsyncMock", audio_analysis.record_analysis_failure).assert_not_awaited()


async def _start_with_a_held_back_second(provider: _RecordingProvider) -> None:
    """Start a session of 1.001 s at 96 kHz: a whole second and a short tail are held back."""
    await provider.start_analysis("s", MagicMock(), _stream_format(96000))
    await provider.feed_pcm_chunk("s", b"\x00" * 96000 * 4)
    await provider.feed_pcm_chunk("s", b"\x00" * 96 * 4)
    assert provider.chunks == []


async def test_a_provider_that_finalizes_itself_on_held_back_audio_finalizes_once() -> None:
    """The end of the stream does not finalize again what the provider finalized itself."""
    provider = _RecordingProvider(*_provider_arguments())
    provider.on_chunk = provider.finalize
    await _start_with_a_held_back_second(provider)

    await provider.finalize("s")

    assert [len(chunk) for chunk in provider.chunks] == [48000 * 4]
    assert provider.chunks_at_finalize == [1]
    audio_analysis = provider.mass.streams.audio_analysis
    cast("AsyncMock", audio_analysis.set_audio_analysis).assert_awaited_once()
    cast("AsyncMock", audio_analysis.record_analysis_failure).assert_not_awaited()


@pytest.mark.parametrize("fails", [False, True])
async def test_an_ending_session_leaves_a_new_one_under_its_id_alone(fails: bool) -> None:
    """A session started under the id of an ending one gets none of its audio or failures."""
    provider = _RecordingProvider(*_provider_arguments())

    async def _replace_session(session_id: str) -> None:
        await provider.cancel(session_id)
        await provider.start_analysis(session_id, MagicMock(), _stream_format(96000))
        if fails:
            raise RuntimeError("boom")

    provider.on_chunk = _replace_session
    await _start_with_a_held_back_second(provider)

    await provider.finalize("s")

    assert [len(chunk) for chunk in provider.chunks] == [48000 * 4]
    assert provider.chunks_at_finalize == []
    assert "s" in provider._sessions
    record_failure = provider.mass.streams.audio_analysis.record_analysis_failure
    cast("AsyncMock", record_failure).assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "reason", "retry_at"),
    [
        (
            AudioAnalysisError("no beat", retry_at=datetime(2030, 1, 1, tzinfo=UTC)),
            "no beat",
            datetime(2030, 1, 1, tzinfo=UTC),
        ),
        (RuntimeError("boom"), "audio processing failed (boom)", None),
    ],
)
async def test_a_failure_on_held_back_audio_aborts_the_session(
    error: Exception, reason: str, retry_at: datetime | None
) -> None:
    """The provider cleans up its own state and the failure is recorded once."""
    own_state = {"s"}

    class _StatefulProvider(_RecordingProvider):
        async def cancel(self, session_id: str) -> None:
            own_state.discard(session_id)
            await super().cancel(session_id)

    provider = _StatefulProvider(*_provider_arguments())
    provider.on_chunk = AsyncMock(side_effect=error)
    await _start_with_a_held_back_second(provider)

    await provider.finalize("s")

    assert own_state == set()
    assert provider._sessions == {}
    assert len(provider.chunks) == 1
    assert provider.chunks_at_finalize == []
    audio_analysis = provider.mass.streams.audio_analysis
    record_failure = cast("AsyncMock", audio_analysis.record_analysis_failure)
    record_failure.assert_awaited_once()
    assert record_failure.await_args is not None
    assert record_failure.await_args.kwargs["reason"] == reason
    assert record_failure.await_args.kwargs["retry_at"] == retry_at
    cast("AsyncMock", audio_analysis.set_audio_analysis).assert_not_awaited()


async def test_analysis_audio_is_made_off_the_event_loop() -> None:
    """Both the conversion of a chunk and the flush at the end run in a thread."""
    provider = _RecordingProvider(*_provider_arguments())
    threads: list[int] = []

    def _record(func: Callable[..., Any]) -> Callable[..., Any]:
        def _wrapped(*args: Any) -> Any:
            threads.append(threading.get_ident())
            return func(*args)

        return _wrapped

    await provider.start_analysis("s", MagicMock(), _stream_format(96000))
    analysis_audio = provider._sessions["s"].analysis_audio
    assert analysis_audio is not None
    with (
        patch.object(analysis_audio, "convert", _record(analysis_audio.convert)),
        patch.object(analysis_audio, "flush", _record(analysis_audio.flush)),
    ):
        await provider.feed_pcm_chunk("s", b"\x00" * 96000 * 4)
        await provider.finalize("s")

    assert len(threads) == 2
    assert threading.get_ident() not in threads


async def test_a_cancelled_session_gets_no_more_analysis_audio() -> None:
    """A chunk that arrives after the session ended is not handed to the provider."""
    provider = _RecordingProvider(*_provider_arguments())
    await provider.start_analysis("s", MagicMock(), _stream_format(44100))
    await provider.cancel("s")

    await provider.feed_pcm_chunk("s", b"\x00" * 44100 * 4)

    assert provider.chunks == []


async def test_a_provider_without_analysis_audio_gets_the_stream_as_it_is() -> None:
    """By default the format and the chunks of the stream reach the provider untouched."""
    provider = _RecordingProvider(*_provider_arguments())
    provider.takes_analysis_audio = False
    stream_format = _stream_format(96000, ContentType.PCM_S24LE)
    chunk = b"\x01\x02\x03" * 2 * 96000

    await provider.start_analysis("s", MagicMock(), stream_format)
    with patch.object(provider, "_run_offloaded") as run_offloaded:
        await provider.feed_pcm_chunk("s", chunk)
        await provider.finalize("s")

    assert provider.audio_format is stream_format
    assert provider._sessions == {}
    assert len(provider.chunks) == 1
    assert provider.chunks[0] is chunk
    run_offloaded.assert_not_called()


class _AnalysingProvider(_StubProvider):
    """Provider for the tests of analyse(): it keeps what it is handed and ends as it is told."""

    analysis_settings = ("preset",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.accepts = True
        self.result: AudioAnalysisData | None = AudioAnalysisData(duration=3.0)
        self.start_error: Exception | None = None
        self.finalize_error: Exception | None = None
        self.on_chunk: Callable[[str], Awaitable[None]] | None = None
        self.started: list[tuple[str, StreamDetails, AudioFormat]] = []
        self.chunks: list[bytes] = []
        self.presets: list[Any] = []
        self.finalized = 0
        self.cancelled: list[str] = []

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        if self.start_error is not None:
            raise self.start_error
        self.started.append((session_id, streamdetails, audio_format))
        self.presets.append(self._analysis_setting(session_id, "preset", "DEFAULT"))
        return self.accepts

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        self.chunks.append(pcm_chunk)
        if self.on_chunk is not None:
            await self.on_chunk(session_id)

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        self.finalized += 1
        if self.finalize_error is not None:
            raise self.finalize_error
        return self.result

    async def cancel(self, session_id: str) -> None:
        self.cancelled.append(session_id)
        await super().cancel(session_id)


class _OwnSessionProvider(_AnalysingProvider):
    """Provider that puts session data of its own in place of that of the base class."""

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        self._sessions[session_id] = AnalysisSessionData(streamdetails, audio_format)
        return True

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        self.presets.append(self._analysis_setting(session_id, "preset", "DEFAULT"))


_ANALYSIS_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=1
)


async def _audio(*chunks: bytes) -> AsyncGenerator[bytes]:
    """Yield the chunks of a track."""
    for chunk in chunks:
        yield chunk


async def _endless_audio() -> AsyncGenerator[bytes]:
    """Yield chunks of a track that never ends."""
    while True:
        yield b"chunk"
        await asyncio.sleep(0)


def _assert_nothing_is_kept(provider: _AnalysingProvider) -> None:
    """Assert that a call of analyse() left no session, no stored result and no failure."""
    analysis_store = cast("MagicMock", provider.mass.streams.audio_analysis)
    assert provider._sessions == {}
    analysis_store.set_audio_analysis.assert_not_awaited()
    analysis_store.record_analysis_failure.assert_not_awaited()
    analysis_store.get_audio_analysis_version.assert_not_awaited()
    analysis_store.worker_pool.take.assert_not_called()


async def test_analyse_returns_the_result_and_stores_nothing() -> None:
    """The result comes back to the caller; the server's own store never sees it."""
    provider = _AnalysingProvider(*_provider_arguments())
    post_analysis = AsyncMock()

    with patch.object(provider, "post_analysis", post_analysis):
        result = await provider.analyse(_audio(b"a", b"b", b"c"), _ANALYSIS_FORMAT, 180.0)

    assert result is provider.result
    assert provider.chunks == [b"a", b"b", b"c"]
    assert provider.finalized == 1
    post_analysis.assert_not_awaited()
    _assert_nothing_is_kept(provider)
    # the provider is told the format and the duration, and nothing that names an item
    session_id, streamdetails, audio_format = provider.started[0]
    assert audio_format is _ANALYSIS_FORMAT
    assert streamdetails.duration == 180.0
    assert (streamdetails.item_id, streamdetails.provider) == (session_id, provider.domain)
    assert streamdetails.path is None


@pytest.mark.parametrize("declined", [False, True], ids=["no result", "declined"])
async def test_analyse_returns_none_without_a_result(declined: bool) -> None:
    """A provider that has no result or declines the audio gives None, and no failure."""
    provider = _AnalysingProvider(*_provider_arguments())
    provider.result = None
    provider.accepts = not declined

    assert await provider.analyse(_audio(b"a"), _ANALYSIS_FORMAT) is None

    assert provider.chunks == ([] if declined else [b"a"])
    assert provider.finalized == (0 if declined else 1)
    _assert_nothing_is_kept(provider)


_RETRY_AT = datetime(2027, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    ("stage", "error", "reason", "retry_at"),
    [
        ("start", AudioAnalysisError("no models", _RETRY_AT), "no models", _RETRY_AT),
        ("start", RuntimeError("boom"), "audio processing failed (boom)", None),
        ("chunk", AudioAnalysisError("bad audio", _RETRY_AT), "bad audio", _RETRY_AT),
        ("chunk", RuntimeError(), "audio processing failed (RuntimeError)", None),
        ("abort", None, "gave up", _RETRY_AT),
        ("finalize", AudioAnalysisError("no frames", _RETRY_AT), "no frames", _RETRY_AT),
        ("finalize", RuntimeError("boom"), "boom", None),
    ],
)
async def test_analyse_raises_the_failure_and_records_none(
    stage: str, error: Exception | None, reason: str, retry_at: datetime | None
) -> None:
    """A failure at any stage reaches the caller with its reason and retry time, unrecorded."""
    provider = _AnalysingProvider(*_provider_arguments())

    async def _fail_on_chunk(session_id: str) -> None:
        if error is None:
            await provider.abort(session_id, reason, retry_at)
        else:
            raise error

    if stage == "start":
        provider.start_error = error
    elif stage == "finalize":
        provider.finalize_error = error
    else:
        provider.on_chunk = _fail_on_chunk

    with pytest.raises(AudioAnalysisError) as raised:
        await provider.analyse(_audio(b"a", b"b"), _ANALYSIS_FORMAT)

    assert (raised.value.reason, raised.value.retry_at) == (reason, retry_at)
    assert len(provider.chunks) == (0 if stage == "start" else 2 if stage == "finalize" else 1)
    # a session that did not finalize is cancelled, which frees what the provider holds for it
    assert len(provider.cancelled) == (0 if stage == "finalize" else 1)
    _assert_nothing_is_kept(provider)


async def test_analyse_returns_a_result_the_provider_has_before_the_audio_ends() -> None:
    """A provider that finalizes itself ends the call; the rest of the audio is not read."""
    provider = _AnalysingProvider(*_provider_arguments())

    async def _finalize_at_the_second_chunk(session_id: str) -> None:
        if len(provider.chunks) == 2:
            await provider.finalize(session_id)

    provider.on_chunk = _finalize_at_the_second_chunk

    async with asyncio.timeout(5):
        result = await provider.analyse(_endless_audio(), _ANALYSIS_FORMAT)

    assert result is provider.result
    assert len(provider.chunks) == 2
    assert provider.finalized == 1
    _assert_nothing_is_kept(provider)


async def test_cancelling_analyse_cancels_its_session() -> None:
    """A cancelled call cancels the session of the provider and stores nothing."""
    provider = _AnalysingProvider(*_provider_arguments())
    call = asyncio.create_task(provider.analyse(_endless_audio(), _ANALYSIS_FORMAT))
    while not provider.chunks:
        await asyncio.sleep(0)
    session_id = provider.started[0][0]

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert provider.cancelled == [session_id]
    assert provider.finalized == 0
    _assert_nothing_is_kept(provider)


@pytest.mark.parametrize(
    ("settings", "used"),
    [({"preset": "thorough"}, "thorough"), ({"preset": None}, "GLOBAL"), (None, "GLOBAL")],
    ids=["given", "given without a value", "not given"],
)
@pytest.mark.parametrize("provider_class", [_AnalysingProvider, _OwnSessionProvider])
async def test_analyse_uses_the_settings_it_is_given_in_place_of_the_config(
    provider_class: type[_AnalysingProvider], settings: dict[str, Any] | None, used: str
) -> None:
    """A setting given with the audio wins over the config, also with session data of its own."""
    provider = provider_class(*_provider_arguments())

    result = await provider.analyse(_audio(b"a"), _ANALYSIS_FORMAT, settings=settings)

    assert provider.presets == [used]
    # the result of a provider with session data of its own reaches the caller as well
    assert result is provider.result
    _assert_nothing_is_kept(provider)
    # outside a session of analyse() the config is what counts
    assert provider._analysis_setting("no such session", "preset") == "GLOBAL"


@pytest.mark.parametrize("unloading", [False, True], ids=["models fail to load", "unloading"])
async def test_analyse_returns_none_when_the_provider_can_not_start(unloading: bool) -> None:
    """Without its models, or on its way out, a provider has no result and starts nothing."""
    provider = _AnalysingProvider(*_provider_arguments())
    provider.has_unloadable_models = True
    provider.unloading = unloading
    load_models = AsyncMock(side_effect=RuntimeError("no disk space"))

    with patch.object(provider, "_load_models", load_models):
        assert await provider.analyse(_audio(b"a"), _ANALYSIS_FORMAT) is None

    assert load_models.await_count == (0 if unloading else 1)
    assert provider.started == []
    _assert_nothing_is_kept(provider)


async def test_analyse_loads_the_models_of_the_provider_first() -> None:
    """The models are resident before the provider starts on the audio."""
    provider = _AnalysingProvider(*_provider_arguments())
    provider.has_unloadable_models = True
    loaded_at_start: list[bool] = []

    async def _note_the_models(_session_id: str) -> None:
        loaded_at_start.append(provider._models_loaded)

    provider.on_chunk = _note_the_models

    assert await provider.analyse(_audio(b"a"), _ANALYSIS_FORMAT) is provider.result

    assert loaded_at_start == [True]
