"""Tests for the AudioAnalysisController."""

from __future__ import annotations

import asyncio
import unittest.mock
from functools import partial
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_analysis import (
    REALTIME_ANALYSIS_MAX_SESSIONS,
    AudioAnalysisController,
)
from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioBufferDiscarded,
    AudioBufferEOF,
)
from music_assistant.controllers.streams.smart_fades.vocal import (
    VOCAL_ACTIVITY_BINS,
    first_vocal_onset,
)
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import (
    AnalysisSessionData,
    AudioAnalysisProvider,
)

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails

TEST_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=44100,
    bit_depth=16,
    channels=2,
)
ONE_SECOND_CHUNK = b"\x00" * TEST_PCM_FORMAT.pcm_sample_size


def _create_mock_provider(
    instance_id: str = "prov_1",
    name: str = "TestProvider",
    domain: str = "test_domain",
) -> MagicMock:
    prov = MagicMock(spec=AudioAnalysisProvider)
    prov.instance_id = instance_id
    prov.name = name
    prov.domain = domain
    prov.available = True
    prov.unloading = False
    prov.media_types = frozenset(MediaType)
    prov.start_analysis = AsyncMock(return_value=True)
    prov.process_pcm_chunk = AsyncMock()
    prov.takes_analysis_audio = False
    prov.feed_pcm_chunk = partial(AudioAnalysisProvider.feed_pcm_chunk, prov)
    prov.finalize = AsyncMock()
    prov.cancel = AsyncMock()
    prov.abort = AsyncMock()
    return prov


async def _send_chunks(audio_buffer: AudioBuffer, num_chunks: int) -> None:
    """Fill the buffer with PCM chunks then signal EOF; the analysis worker reads from it."""
    for _ in range(num_chunks):
        await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer._set_eof()


@pytest.fixture
def mock_provider() -> MagicMock:
    """Return a single mock AudioAnalysisProvider."""
    return _create_mock_provider()


@pytest.fixture
def mock_mass(mock_provider: MagicMock) -> MagicMock:
    """Return a mock MusicAssistant instance wired to mock_provider."""
    mass = MagicMock()
    mass._created_tasks = []

    def _track_create_task(coro):  # type: ignore[no-untyped-def]
        task = asyncio.ensure_future(coro)
        mass._created_tasks.append(task)
        return task

    mass.create_task = MagicMock(side_effect=_track_create_task)
    mass.get_providers = MagicMock(return_value=[mock_provider])
    mass.get_provider = MagicMock(return_value=mock_provider)
    return mass


async def _await_tasks(mock_mass: MagicMock) -> None:
    """Await all tasks created via mock_mass.create_task, including nested ones."""
    awaited = 0
    while awaited < len(mock_mass._created_tasks):
        pending = mock_mass._created_tasks[awaited:]
        awaited = len(mock_mass._created_tasks)
        for task in pending:
            # The idle-model monitor is a long-lived loop, not a one-shot; cancel it rather
            # than block here waiting for it to finish.
            coro = task.get_coro()
            if coro is not None and "_monitor_idle_models" in getattr(coro, "__qualname__", ""):
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture
def mock_streams(mock_mass: MagicMock) -> MagicMock:
    """Return a mock StreamsController with mass attached."""
    streams = MagicMock()
    streams.mass = mock_mass
    return streams


@pytest.fixture
def mock_stream_details() -> MagicMock:
    """Return mock StreamDetails for a test track."""
    sd = MagicMock()
    sd.seek_position = 0
    sd.provider = "test_prov"
    sd.media_type = "track"
    sd.item_id = "test_123"
    sd.uri = "test_prov://track/test_123"
    # unknown duration: the completeness guard only applies when a duration is known
    sd.duration = None
    return sd


@pytest.fixture
def controller(mock_streams: MagicMock) -> AudioAnalysisController:
    """Return an AudioAnalysisController wired to mock_streams."""
    controller = AudioAnalysisController(mock_streams)
    controller._database_ready = True
    return controller


@pytest.fixture
def audio_buffer() -> AudioBuffer:
    """Return a fresh AudioBuffer with test PCM format."""
    return AudioBuffer(TEST_PCM_FORMAT)


# -- Early returns --


@pytest.mark.asyncio
async def test_start_analysis_no_providers(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """No providers available means no callbacks registered and no sessions."""
    mock_mass.get_providers.return_value = []
    await controller.start_analysis(audio_buffer, mock_stream_details)
    assert len(audio_buffer._cancel_callbacks) == 0
    assert len(controller._active_sessions) == 0


@pytest.mark.asyncio
async def test_start_analysis_duplicate_session(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
) -> None:
    """Second call with the same stream details is a no-op."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    assert len(controller._active_sessions) == 1

    buf2 = AudioBuffer(TEST_PCM_FORMAT)
    await controller.start_analysis(buf2, mock_stream_details)
    # No callbacks registered on the second buffer
    assert len(buf2._cancel_callbacks) == 0
    # Still only one session
    assert len(controller._active_sessions) == 1


@pytest.mark.asyncio
async def test_start_analysis_all_providers_fail(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
) -> None:
    """All providers raising on start_analysis means no session is created."""
    mock_provider.start_analysis.side_effect = RuntimeError("init failed")
    await controller.start_analysis(audio_buffer, mock_stream_details)
    assert len(controller._active_sessions) == 0
    assert len(audio_buffer._cancel_callbacks) == 0


# -- Happy path --


@pytest.mark.asyncio
async def test_chunks_delivered_to_provider(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Provider receives all PCM chunks via the worker."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 3)
    await _await_tasks(mock_mass)
    assert mock_provider.process_pcm_chunk.call_count == 3


@pytest.mark.asyncio
async def test_finalize_called_on_eof(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """After EOF, provider.finalize is called with the session key."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 2)
    await _await_tasks(mock_mass)
    session_key = "test_prov://track/test_123"
    mock_provider.finalize.assert_called_once_with(session_key)


@pytest.mark.asyncio
async def test_multiple_providers_receive_chunks(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Two providers both get all chunks and finalize."""
    prov_a = _create_mock_provider(instance_id="prov_a", name="ProvA")
    prov_b = _create_mock_provider(instance_id="prov_b", name="ProvB")
    mock_mass.get_providers.return_value = [prov_a, prov_b]

    def _get_prov(pid: str) -> MagicMock:
        return {"prov_a": prov_a, "prov_b": prov_b}.get(pid, prov_a)

    mock_mass.get_provider = MagicMock(side_effect=_get_prov)

    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 3)
    await _await_tasks(mock_mass)

    assert prov_a.process_pcm_chunk.call_count == 3
    assert prov_b.process_pcm_chunk.call_count == 3
    prov_a.finalize.assert_called_once()
    prov_b.finalize.assert_called_once()


@pytest.mark.asyncio
async def test_session_cleaned_up_after_finalize(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Internal dicts are empty after finalize completes."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 1)
    await _await_tasks(mock_mass)
    assert len(controller._active_sessions) == 0
    assert len(controller._workers) == 0


# -- Cancel path --


@pytest.mark.asyncio
async def test_cancel_on_buffer_clear(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Clearing the buffer triggers provider.cancel."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer.clear()
    await _await_tasks(mock_mass)
    session_key = "test_prov://track/test_123"
    mock_provider.cancel.assert_called_once_with(session_key)


@pytest.mark.asyncio
async def test_session_cleaned_up_after_cancel(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Internal dicts are empty after cancel."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer.clear()
    await _await_tasks(mock_mass)
    assert len(controller._active_sessions) == 0
    assert len(controller._workers) == 0


@pytest.mark.asyncio
async def test_worker_cancelled_on_buffer_clear(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Worker task is cancelled when buffer is cleared."""
    await controller.start_analysis(audio_buffer, mock_stream_details)
    session_key = "test_prov://track/test_123"
    worker = controller._workers.get(session_key)
    assert worker is not None
    await audio_buffer.clear()
    await _await_tasks(mock_mass)
    assert worker.cancelled() or worker.done()


@pytest.mark.asyncio
async def test_realtime_sessions_capped_evicting_oldest(
    controller: AudioAnalysisController,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Starting past the cap evicts the oldest realtime session and cancels its providers."""
    keys: list[str] = []
    for i in range(REALTIME_ANALYSIS_MAX_SESSIONS + 1):
        sd = MagicMock()
        sd.uri = f"test://track/{i}"
        sd.provider = "test"
        sd.item_id = f"t{i}"
        sd.media_type = MediaType.TRACK
        sd.queue_id = "queue-1"  # same queue, so the per-queue cap applies
        keys.append(sd.uri)
        await controller.start_analysis(AudioBuffer(TEST_PCM_FORMAT), sd)

    # Only the cap's worth survive; the oldest was evicted, the newest kept.
    assert len(controller._workers) == REALTIME_ANALYSIS_MAX_SESSIONS
    assert keys[0] not in controller._workers
    assert keys[0] not in controller._active_sessions
    assert keys[-1] in controller._workers
    mock_provider.cancel.assert_any_call(keys[0])

    # Drain the pending reader/cancel tasks so nothing leaks past the test.
    for task in mock_mass._created_tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*mock_mass._created_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_realtime_session_cap_is_per_queue(
    controller: AudioAnalysisController,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Concurrent queues are capped independently; one queue's burst can't evict another's."""

    async def _start(uri: str, queue_id: str) -> None:
        sd = MagicMock()
        sd.uri = uri
        sd.provider = "test"
        sd.item_id = uri
        sd.media_type = MediaType.TRACK
        sd.queue_id = queue_id
        await controller.start_analysis(AudioBuffer(TEST_PCM_FORMAT), sd)

    # Fill two queues to the cap each (interleaved).
    for i in range(REALTIME_ANALYSIS_MAX_SESSIONS):
        await _start(f"a://{i}", "queueA")
        await _start(f"b://{i}", "queueB")

    # Both queues are fully populated and nothing was evicted across queues.
    assert len(controller._workers) == 2 * REALTIME_ANALYSIS_MAX_SESSIONS
    mock_provider.cancel.assert_not_called()

    # One more in queueA evicts queueA's oldest only; queueB is untouched.
    await _start("a://new", "queueA")
    assert "a://0" not in controller._workers
    assert "b://0" in controller._workers
    mock_provider.cancel.assert_called_once_with("a://0")

    for task in mock_mass._created_tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*mock_mass._created_tasks, return_exceptions=True)


def _unloadable_provider() -> MagicMock:
    prov = MagicMock(spec=AudioAnalysisProvider)
    prov.has_unloadable_models = True
    prov.available = True
    prov.unload_idle_models = AsyncMock()
    return prov


@pytest.mark.asyncio
async def test_idle_monitor_unloads_models_when_idle(
    controller: AudioAnalysisController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no active sessions past the idle timeout, unloadable providers are unloaded."""
    prov = _unloadable_provider()
    monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [prov]))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_CHECK_INTERVAL_SECONDS", 0.01
    )
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_UNLOAD_SECONDS", 0.0
    )

    controller._mark_analysis_activity()  # starts the monitor
    assert controller._idle_unload_task is not None
    await asyncio.wait_for(controller._idle_unload_task, timeout=2.0)

    prov.unload_idle_models.assert_awaited_once()


@pytest.mark.asyncio
async def test_idle_monitor_keeps_models_while_sessions_active(
    controller: AudioAnalysisController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Models are not unloaded while an analysis session is still active."""
    prov = _unloadable_provider()
    monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [prov]))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_CHECK_INTERVAL_SECONDS", 0.01
    )
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_UNLOAD_SECONDS", 0.0
    )

    controller._active_sessions["sess"] = {"prov"}
    controller._mark_analysis_activity()
    await asyncio.sleep(0.05)  # several monitor ticks

    prov.unload_idle_models.assert_not_called()

    assert controller._idle_unload_task is not None
    controller._idle_unload_task.cancel()
    await asyncio.gather(controller._idle_unload_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_monitor_keeps_models_while_finalize_in_flight(
    controller: AudioAnalysisController,
    mock_mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight finalize keeps the models loaded, and releases them once it completes."""
    prov = _unloadable_provider()
    prov.instance_id = "prov_1"
    release = asyncio.Event()

    async def _blocking_finalize(_session_id: str) -> None:
        await release.wait()

    prov.finalize = AsyncMock(side_effect=_blocking_finalize)
    mock_mass.get_provider = MagicMock(return_value=prov)
    monkeypatch.setattr(controller.__class__, "providers", property(lambda _self: [prov]))
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_CHECK_INTERVAL_SECONDS", 0.01
    )
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio_analysis.MODEL_IDLE_UNLOAD_SECONDS", 0.0
    )

    controller._active_sessions["sess"] = {"prov_1"}
    controller._mark_analysis_activity()
    controller._finalize_providers("sess")
    assert "sess" not in controller._active_sessions

    await asyncio.sleep(0.05)  # several monitor ticks while the finalize is still running
    prov.unload_idle_models.assert_not_called()

    release.set()
    assert controller._idle_unload_task is not None
    await asyncio.wait_for(controller._idle_unload_task, timeout=2.0)
    prov.unload_idle_models.assert_awaited_once()


# -- Edge cases --


class _ReloadableProvider(AudioAnalysisProvider):
    """Concrete provider, so its real unload() runs against the controller."""

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        return True

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        return None

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        return None


@pytest.mark.asyncio
async def test_reloaded_provider_does_not_inherit_running_sessions(
    controller: AudioAnalysisController,
    mock_mass: MagicMock,
) -> None:
    """A provider loaded under the id of an unloaded one gets none of its running sessions."""
    mock_mass.streams.audio_analysis = controller
    config = MagicMock(instance_id="reloaded", get_value=MagicMock(return_value="GLOBAL"))
    old = _ReloadableProvider(mock_mass, MagicMock(domain="reloaded"), config, set())
    new = _create_mock_provider(instance_id="reloaded", domain="reloaded")
    other = _create_mock_provider(instance_id="other", domain="other")
    controller._active_sessions["shared"] = {"reloaded", "other"}
    controller._active_sessions["alone"] = {"reloaded"}

    await old.unload()
    mock_mass.get_provider = MagicMock(side_effect={"reloaded": new, "other": other}.get)
    await controller._distribute_chunk("shared", ONE_SECOND_CHUNK)
    controller._finalize_providers("shared")
    await _await_tasks(mock_mass)

    # a session left without providers ends, the other provider keeps its session
    assert "alone" not in controller._active_sessions
    other.process_pcm_chunk.assert_awaited_once()
    other.finalize.assert_awaited_once()
    new.start_analysis.assert_not_awaited()
    new.process_pcm_chunk.assert_not_awaited()
    new.finalize.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_drops_session_when_falling_behind(
    controller: AudioAnalysisController,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """If a chunk has been evicted before analysis reads it, the session is dropped, not finalized."""
    # A buffer that yields one chunk, then reports the next as already evicted.
    fake_buffer = MagicMock()
    fake_buffer.pcm_format = TEST_PCM_FORMAT
    fake_buffer.first_buffered_chunk = 0
    fake_buffer.read_chunk_for_analysis = AsyncMock(
        side_effect=[ONE_SECOND_CHUNK, AudioBufferDiscarded]
    )

    await controller.start_analysis(fake_buffer, mock_stream_details)
    await _await_tasks(mock_mass)

    session_key = "test_prov://track/test_123"
    # The one available chunk was processed; falling behind drops the session (cancel, no finalize).
    mock_provider.process_pcm_chunk.assert_called_once()
    mock_provider.cancel.assert_called_once_with(session_key)
    mock_provider.finalize.assert_not_called()
    assert session_key not in controller._active_sessions
    assert session_key not in controller._workers


@pytest.mark.asyncio
async def test_provider_error_during_chunk_processing_evicts_provider(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """
    Provider that raises in process_pcm_chunk is evicted from the session.

    The first chunk processes successfully. The second chunk's exception
    triggers eviction. The third chunk is not delivered. The provider's
    abort hook is dispatched (replaces finalize for evicted providers) so
    the track is recorded as failed rather than silently left pending.
    """
    call_count = 0

    async def _flaky_process(_session_id: str, _chunk: bytes) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("transient error")

    mock_provider.process_pcm_chunk = AsyncMock(side_effect=_flaky_process)
    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 3)
    await _await_tasks(mock_mass)

    # Provider was called twice: chunk 1 (success), chunk 2 (raised → evicted)
    assert call_count == 2
    # Evicted provider gets abort (which records the failure), not finalize or cancel
    mock_provider.finalize.assert_not_called()
    mock_provider.cancel.assert_not_called()
    mock_provider.abort.assert_called_once()


@pytest.mark.asyncio
async def test_provider_error_during_start(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """One provider fails start_analysis, another succeeds. Successful one works."""
    prov_fail = _create_mock_provider(instance_id="prov_fail", name="FailProv")
    prov_fail.start_analysis.side_effect = RuntimeError("init failed")
    prov_ok = _create_mock_provider(instance_id="prov_ok", name="OkProv")
    mock_mass.get_providers.return_value = [prov_fail, prov_ok]
    mock_mass.get_provider = MagicMock(return_value=prov_ok)

    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 2)
    await _await_tasks(mock_mass)

    assert prov_ok.process_pcm_chunk.call_count == 2
    prov_ok.finalize.assert_called_once()
    prov_fail.process_pcm_chunk.assert_not_called()
    prov_fail.finalize.assert_not_called()


@pytest.mark.asyncio
async def test_slow_provider_removed_after_timeout(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """A provider that exceeds the chunk timeout is removed from the session."""
    prov_slow = _create_mock_provider(instance_id="prov_slow", name="SlowProv")
    never_done = asyncio.Event()

    async def _hang(_session_id: str, _chunk: bytes) -> None:
        await never_done.wait()

    prov_slow.process_pcm_chunk = AsyncMock(side_effect=_hang)

    prov_fast = _create_mock_provider(instance_id="prov_fast", name="FastProv")
    mock_mass.get_providers.return_value = [prov_slow, prov_fast]

    def _get_prov(pid: str) -> MagicMock:
        return {"prov_slow": prov_slow, "prov_fast": prov_fast}[pid]

    mock_mass.get_provider = MagicMock(side_effect=_get_prov)

    with unittest.mock.patch(
        "music_assistant.controllers.streams.audio_analysis.CHUNK_HANG_GUARD_SECONDS",
        0.1,
    ):
        await controller.start_analysis(audio_buffer, mock_stream_details)
        await _send_chunks(audio_buffer, 3)
        await _await_tasks(mock_mass)

    assert prov_fast.process_pcm_chunk.call_count == 3
    prov_fast.finalize.assert_called_once()
    assert prov_slow.process_pcm_chunk.call_count == 1


@pytest.mark.asyncio
async def test_fast_provider_finalizes_without_waiting_for_a_slow_one(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """A provider that has read the whole buffer is finalized while a slower one still works."""
    prov_slow = _create_mock_provider(instance_id="prov_slow", name="SlowProv")
    release = asyncio.Event()

    async def _slow(_session_id: str, _chunk: bytes) -> None:
        await release.wait()

    prov_slow.process_pcm_chunk = AsyncMock(side_effect=_slow)
    prov_fast = _create_mock_provider(instance_id="prov_fast", name="FastProv")
    mock_mass.get_providers.return_value = [prov_slow, prov_fast]
    mock_mass.get_provider = MagicMock(
        side_effect=lambda pid: {"prov_slow": prov_slow, "prov_fast": prov_fast}[pid]
    )

    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 3)
    for _ in range(100):
        if prov_fast.finalize.call_count:
            break
        await asyncio.sleep(0.01)

    assert prov_fast.process_pcm_chunk.call_count == 3
    prov_fast.finalize.assert_called_once()
    assert prov_slow.process_pcm_chunk.call_count == 1
    prov_slow.finalize.assert_not_called()

    release.set()
    await _await_tasks(mock_mass)
    assert prov_slow.process_pcm_chunk.call_count == 3
    prov_slow.finalize.assert_called_once()


class _WindowBuffer:
    """Buffer stand-in whose retained window the test moves, so one reader can fall behind."""

    def __init__(self, chunk_count: int) -> None:
        self.chunk_count = chunk_count
        self.first_buffered_chunk = 0
        self.pcm_format = TEST_PCM_FORMAT

    def register_cancel_callback(self, _callback: object) -> None:
        return

    async def read_chunk_for_analysis(self, chunk_number: int) -> bytes:
        if chunk_number < self.first_buffered_chunk:
            raise AudioBufferDiscarded
        if chunk_number < self.chunk_count:
            return ONE_SECOND_CHUNK
        raise AudioBufferEOF


@pytest.mark.asyncio
async def test_provider_that_falls_behind_is_dropped_alone(
    controller: AudioAnalysisController,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """A provider whose next chunk left the buffer is cancelled; the others still finalize."""
    prov_slow = _create_mock_provider(instance_id="prov_slow", name="SlowProv")
    release = asyncio.Event()

    async def _slow(_session_id: str, _chunk: bytes) -> None:
        await release.wait()

    prov_slow.process_pcm_chunk = AsyncMock(side_effect=_slow)
    prov_fast = _create_mock_provider(instance_id="prov_fast", name="FastProv")
    mock_mass.get_providers.return_value = [prov_slow, prov_fast]
    mock_mass.get_provider = MagicMock(
        side_effect=lambda pid: {"prov_slow": prov_slow, "prov_fast": prov_fast}[pid]
    )
    window = _WindowBuffer(chunk_count=5)

    await controller.start_analysis(window, mock_stream_details)  # type: ignore[arg-type]
    for _ in range(100):
        if prov_fast.finalize.call_count:
            break
        await asyncio.sleep(0.01)
    # playback moved on: the chunk the slow provider needs next is gone
    window.first_buffered_chunk = 3
    release.set()
    await _await_tasks(mock_mass)

    prov_fast.finalize.assert_called_once()
    prov_slow.finalize.assert_not_called()
    prov_slow.cancel.assert_called_once_with(mock_stream_details.uri)
    assert prov_slow.process_pcm_chunk.call_count == 1
    assert controller._active_sessions == {}


@pytest.mark.asyncio
async def test_a_failing_provider_keeps_the_others_tracked(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """A reader that raises leaves the session's worker tracked until every reader is done."""
    prov_bad = _create_mock_provider(instance_id="prov_bad", name="BadProv")
    prov_bad.process_pcm_chunk = AsyncMock(side_effect=RuntimeError("boom"))
    prov_bad.abort = AsyncMock(side_effect=RuntimeError("abort failed"))
    prov_slow = _create_mock_provider(instance_id="prov_slow", name="SlowProv")
    release = asyncio.Event()

    async def _slow(_session_id: str, _chunk: bytes) -> None:
        await release.wait()

    prov_slow.process_pcm_chunk = AsyncMock(side_effect=_slow)
    mock_mass.get_providers.return_value = [prov_bad, prov_slow]
    mock_mass.get_provider = MagicMock(
        side_effect=lambda pid: {"prov_bad": prov_bad, "prov_slow": prov_slow}[pid]
    )
    session_key = mock_stream_details.uri

    await controller.start_analysis(audio_buffer, mock_stream_details)
    await _send_chunks(audio_buffer, 3)
    for _ in range(20):
        await asyncio.sleep(0.01)

    prov_bad.abort.assert_awaited_once()
    assert session_key in controller._workers
    assert not controller._workers[session_key].done()

    release.set()
    await _await_tasks(mock_mass)
    prov_slow.finalize.assert_called_once()
    assert controller._workers == {}


@pytest.mark.asyncio
async def test_teardown_ends_every_reader(
    controller: AudioAnalysisController,
    audio_buffer: AudioBuffer,
    mock_stream_details: MagicMock,
    mock_mass: MagicMock,
) -> None:
    """Tearing the buffer down ends the readers wherever they are, leaving no task running."""
    prov_slow = _create_mock_provider(instance_id="prov_slow", name="SlowProv")
    never = asyncio.Event()

    async def _stuck(_session_id: str, _chunk: bytes) -> None:
        await never.wait()

    prov_slow.process_pcm_chunk = AsyncMock(side_effect=_stuck)
    prov_fast = _create_mock_provider(instance_id="prov_fast", name="FastProv")
    mock_mass.get_providers.return_value = [prov_slow, prov_fast]
    mock_mass.get_provider = MagicMock(
        side_effect=lambda pid: {"prov_slow": prov_slow, "prov_fast": prov_fast}[pid]
    )

    await controller.start_analysis(audio_buffer, mock_stream_details)
    for _ in range(3):
        await audio_buffer._put(ONE_SECOND_CHUNK)
    for _ in range(100):
        if prov_fast.process_pcm_chunk.call_count == 3:
            break
        await asyncio.sleep(0.01)
    # the fast reader waits for chunk 3, the slow one still works on chunk 0
    assert prov_slow.process_pcm_chunk.call_count == 1
    prov_slow.abort.assert_not_called()

    await audio_buffer.clear()
    await _await_tasks(mock_mass)

    assert all(task.done() for task in mock_mass._created_tasks)
    readers = [
        task
        for task in asyncio.all_tasks()
        if "_provider_reader" in getattr(task.get_coro(), "__qualname__", "")
    ]
    assert readers == []
    assert controller._workers == {}
    assert controller._active_sessions == {}
    prov_slow.cancel.assert_called_once()
    prov_fast.cancel.assert_called_once()
    prov_slow.finalize.assert_not_called()
    prov_fast.finalize.assert_not_called()


@pytest.mark.asyncio
async def test_provider_rejects_analysis(
    controller: AudioAnalysisController,
    mock_mass: MagicMock,
    mock_stream_details: MagicMock,
    mock_provider: MagicMock,
) -> None:
    """Controller skips provider when start_analysis returns False."""
    mock_provider.start_analysis = AsyncMock(return_value=False)
    mock_mass.get_providers.return_value = [mock_provider]

    audio_buffer = AudioBuffer(TEST_PCM_FORMAT)
    await controller.start_analysis(audio_buffer, mock_stream_details)

    assert not controller._active_sessions


@pytest.mark.asyncio
async def test_finalize_cleans_up_provider_sessions() -> None:
    """Verify provider._sessions is cleaned up after finalize."""
    provider = MagicMock(spec=AudioAnalysisProvider)
    provider.logger = MagicMock()
    provider._sessions = {"test_session": MagicMock(spec=AnalysisSessionData, worker=None)}
    provider._finalize_tasks = set()
    provider.unloading = False
    provider._finalize = AsyncMock(return_value=None)

    await AudioAnalysisProvider.finalize(provider, "test_session")

    provider._finalize.assert_called_once_with("test_session")
    assert "test_session" not in provider._sessions


@pytest.mark.asyncio
async def test_provider_start_analysis_uses_media_type_for_version_gating() -> None:
    """Version gating must include media_type so analyses do not collide across item types."""
    provider = MagicMock(spec=AudioAnalysisProvider)
    provider.mass = MagicMock()
    provider.mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    provider.mass.streams.audio_analysis.worker_pool.take.return_value = None
    provider._sessions = {}
    provider._start_analysis = AsyncMock(return_value=True)
    provider.domain = "test_domain"
    provider.analysis_version = 1
    provider.max_analysis_duration = None
    provider.unloading = False

    streamdetails = MagicMock()
    streamdetails.item_id = "shared_id"
    streamdetails.provider = "test_prov"
    streamdetails.media_type = MediaType.PODCAST_EPISODE

    accepted = await AudioAnalysisProvider.start_analysis(
        provider,
        session_id="session_1",
        streamdetails=streamdetails,
        audio_format=TEST_PCM_FORMAT,
    )

    assert accepted is True
    provider.mass.streams.audio_analysis.get_audio_analysis_version.assert_awaited_once_with(
        "shared_id",
        "test_prov",
        "test_domain",
        media_type=MediaType.PODCAST_EPISODE,
    )


@pytest.mark.asyncio
async def test_finalize_swallows_finalize_exception_and_cleans_up() -> None:
    """
    Verify provider._sessions is cleaned up even when _finalize raises.

    The finalize wrapper catches _finalize exceptions and logs ERROR; it must
    not propagate them to the controller, and must still pop the session.
    """
    provider = MagicMock(spec=AudioAnalysisProvider)
    provider.logger = MagicMock()
    provider._sessions = {"test_session": MagicMock(spec=AnalysisSessionData, worker=None)}
    provider._finalize_tasks = set()
    provider.unloading = False
    provider._finalize = AsyncMock(side_effect=RuntimeError("analysis failed"))

    # MUST NOT raise — exception is swallowed and logged
    await AudioAnalysisProvider.finalize(provider, "test_session")

    assert "test_session" not in provider._sessions
    provider.logger.error.assert_called_once()


async def test_get_vocal_onset_is_none_without_analysis(
    controller: AudioAnalysisController,
) -> None:
    """A track without stored analysis has no known vocal onset."""
    controller.get_audio_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]

    assert await controller.get_vocal_onset("test_123", "test_prov") is None
    controller.get_audio_analysis.assert_awaited_once_with("test_123", "test_prov", MediaType.TRACK)


async def test_get_vocal_onset_reads_the_stored_vocal_timeline(
    controller: AudioAnalysisController,
) -> None:
    """The onset comes from the vocal-activity timeline of the stored analysis."""
    vocal_activity = [0.0] * VOCAL_ACTIVITY_BINS
    vocal_activity[300:400] = [0.9] * 100
    analysis = AudioAnalysisData(duration=180.0, vocal_activity=vocal_activity)
    controller.get_audio_analysis = AsyncMock(return_value=analysis)  # type: ignore[method-assign]

    onset = await controller.get_vocal_onset("test_123", "test_prov")

    assert onset is not None
    assert onset == first_vocal_onset(analysis)
