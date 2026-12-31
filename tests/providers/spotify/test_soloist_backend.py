"""
Unit tests for the Spotify Soloist playback backend.

The backend plays every queue item as its own single-track engine run. These
tests lock down the logic around that: the capture's pacing, lead-silence
trimming, the cushion and the sink backpressure, the padding a loading or
paused engine leaves in the capture, the end of an item against its exact
length, seeking a live engine, startup and event handling, delivery
validation, run acquisition (busy/held/superseded), the release of the account
after the last run, paired-session adoption and setup. No PulseAudio is involved, and a real child process stands in for
the engine only where the run's teardown is under test.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncGenerator, Callable
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import AudioError, LoginFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers import process as process_module
from music_assistant.helpers.process import AsyncProcess
from music_assistant.models.music_provider import ProviderStreamLimitError
from music_assistant.providers.spotify.backends import StreamSupersededError
from music_assistant.providers.spotify.backends import soloist as soloist_backend
from music_assistant.providers.spotify.backends.soloist import (
    _BYTES_PER_SECOND,
    _FRAME_BYTES,
    _MAX_LEAD_TRIM_S,
    _PACE_BURST_S,
    _PACE_RATE,
    _READ_CHUNK_SIZE,
    SoloistBackend,
    _Delivery,
    _SingleTrackRun,
    _trim_lead_silence,
)
from music_assistant.providers.spotify.constants import (
    CONF_SOLOIST_API_KEY,
    CONF_SOLOIST_CONSENT,
)
from music_assistant.providers.spotify.helpers import soloist_session_present
from music_assistant.providers.spotify.provider import SpotifyProvider
from music_assistant.providers.spotify_connect.soloist.runtime import (
    WS_ADDR_FILE,
    WS_PORT_FILE,
    SoloistAuthState,
    SoloistDeviceChanged,
    SoloistEntity,
    SoloistError,
    SoloistEvent,
    SoloistPlaybackState,
    SoloistPosition,
    SoloistTrackChanged,
    SoloistVolumeChanged,
)
from tests.common import hold_loop_clock, virtual_loop_clock

TRACK_A = "spotify:track:aaa"
TRACK_B = "spotify:track:bbb"
# an audiobook is one item whose chapters are separate Spotify URIs
CHAPTER_A = "spotify:episode:ch1"
CHAPTER_B = "spotify:episode:ch2"
CHAPTER_C = "spotify:episode:ch3"
EPISODE = "spotify:episode:pod1"

# Stands in for an engine that honours SIGINT but takes a moment to exit on it,
# so it is still running when close() starts to wait for its exit. Left alone it
# ends with an error, which tells its own end apart from an exit on the signal.
_SLOW_EXIT_ENGINE = (
    "import signal, sys, time; "
    "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.5), sys.exit(0))); "
    "sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(30); sys.exit(1)"
)


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[None]:
    """Run a test on time that moves only when the event loop has nothing to do."""
    with virtual_loop_clock():
        yield


def test_trim_drops_an_all_zero_chunk_within_the_bound() -> None:
    """A pure-silence chunk inside the trim budget is dropped entirely."""
    chunk = b"\x00" * 1024
    trimmed, skipped = _trim_lead_silence(chunk, 0)
    assert trimmed == b""
    assert skipped == 1024


def test_trim_keeps_frame_alignment_when_audio_starts_mid_chunk() -> None:
    """Audio starting mid-chunk is cut on a sample-frame boundary."""
    # audio starts one byte into the third frame: the trim must keep that frame whole
    chunk = b"\x00" * (_FRAME_BYTES * 2 + 1) + b"\x01" * 64
    trimmed, skipped = _trim_lead_silence(chunk, 0)
    assert skipped == _FRAME_BYTES * 2
    assert len(trimmed) % _FRAME_BYTES == 1  # the partial frame's remainder is preserved
    assert trimmed.endswith(b"\x01" * 64)


def test_trim_passes_silence_through_once_the_bound_is_exceeded() -> None:
    """Beyond the trim budget, silence is genuine content and is delivered."""
    chunk = b"\x00" * 1024
    trimmed, skipped = _trim_lead_silence(chunk, int(_MAX_LEAD_TRIM_S * _BYTES_PER_SECOND))
    assert trimmed == chunk
    assert skipped == 0


def test_the_lead_trim_never_exceeds_its_budget() -> None:
    """Silence beyond the budget is content, including where audio starts mid-chunk."""
    budget = int(_MAX_LEAD_TRIM_S * _BYTES_PER_SECOND)
    # already at the budget, with a chunk whose silence runs well past it
    chunk = b"\x00" * 4096 + b"\x01" * 64
    trimmed, skipped = _trim_lead_silence(chunk, budget - _FRAME_BYTES)
    assert skipped == _FRAME_BYTES
    assert len(trimmed) == len(chunk) - _FRAME_BYTES


async def test_a_superseded_audiobook_stream_stops_instead_of_stitching_on(
    tmp_path: Path,
) -> None:
    """The chapters after a seek belong to the stream that took over, not to this one."""
    provider = _make_provider(tmp_path)
    calls: list[str] = []

    async def _cut(uri: str, *_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        calls.append(uri)
        yield b"audio"
        raise StreamSupersededError("replaced")

    provider.backend = MagicMock(stream_spotify_uri=_cut)
    streamdetails = MagicMock(
        media_type=MediaType.AUDIOBOOK,
        data={"chapters": [CHAPTER_A, CHAPTER_B], "chapters_data": []},
    )
    chunks = [chunk async for chunk in provider.get_audio_stream(streamdetails)]
    assert chunks == [b"audio"]
    assert calls == [CHAPTER_A]


async def test_only_the_chapter_a_stream_starts_on_may_take_the_session(
    tmp_path: Path,
) -> None:
    """The chapter a seek lands on starts the stream; the ones after it continue it."""
    provider = _make_provider(tmp_path)
    calls: list[tuple[str, bool]] = []

    async def _stream(
        uri: str, _seek: int = 0, *, continuation: bool = False, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        calls.append((uri, continuation))
        yield b"audio"

    provider.backend = MagicMock(stream_spotify_uri=_stream)
    streamdetails = MagicMock(
        media_type=MediaType.AUDIOBOOK,
        data={
            "chapters": [CHAPTER_A, CHAPTER_B, CHAPTER_C],
            "chapters_data": [{"duration_ms": 60_000}] * 3,
        },
    )
    async for _ in provider.get_audio_stream(streamdetails, seek_position=70):
        pass
    assert calls == [(CHAPTER_B, False), (CHAPTER_C, True)]


async def test_a_superseded_track_stream_ends_without_an_error(tmp_path: Path) -> None:
    """A replaced stream is no failure: the item plays on the stream that took over."""
    provider = _make_provider(tmp_path)

    async def _cut(_uri: str, *_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"audio"
        raise StreamSupersededError("replaced")

    provider.backend = MagicMock(stream_spotify_uri=_cut)
    streamdetails = MagicMock(media_type=MediaType.TRACK, item_id="aaa", data=None)
    chunks = [chunk async for chunk in provider.get_audio_stream(streamdetails)]
    assert chunks == [b"audio"]


async def test_an_audiobook_gives_up_on_capacity_instead_of_burning_chapters(
    tmp_path: Path,
) -> None:
    """Skipping ahead would cost the audiobook its availability and the caller its retry."""
    provider = _make_provider(tmp_path)
    calls: list[str] = []

    async def _refuse(uri: str, *_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        calls.append(uri)
        for _ in ():  # never yields; only makes this an async generator
            yield b""
        raise soloist_backend.SoloistSessionBusyError(provider)

    provider.backend = MagicMock(stream_spotify_uri=_refuse)
    streamdetails = MagicMock(
        media_type=MediaType.AUDIOBOOK,
        data={"chapters": [TRACK_A, TRACK_B, "spotify:track:ccc"], "chapters_data": []},
    )

    with pytest.raises(ProviderStreamLimitError):
        async for _ in provider.get_audio_stream(streamdetails):
            pass
    # the first chapter's refusal ends it: no chapter is skipped over
    assert calls == [TRACK_A]


def test_the_shaper_only_emits_whole_frames() -> None:
    """A read that ends mid-frame must never split a frame across two items."""
    shaper = soloist_backend._CaptureShaper()
    # the session's first bytes are infrastructure silence, and are dropped
    assert shaper.shape(b"\x00" * 4096) == b""
    # a mis-aligned read emits whole frames and carries the remainder
    first = shaper.shape(b"\x01" * (_FRAME_BYTES + 3))
    assert len(first) == _FRAME_BYTES
    # which is then completed by the next read, losing nothing
    second = shaper.shape(b"\x02" * (_FRAME_BYTES - 3))
    assert len(second) == _FRAME_BYTES
    assert second[:3] == b"\x01" * 3
    # an aligned read passes straight through
    assert shaper.shape(b"\x03" * _FRAME_BYTES) == b"\x03" * _FRAME_BYTES


def test_the_shaper_trims_lead_silence_only_once() -> None:
    """Silence after the audio has started is content, not pre-roll."""
    shaper = soloist_backend._CaptureShaper()
    assert shaper.shape(b"\x01" * _FRAME_BYTES) == b"\x01" * _FRAME_BYTES
    silence = b"\x00" * _FRAME_BYTES
    assert shaper.shape(silence) == silence


def test_the_engine_is_told_not_to_normalize(tmp_path: Path) -> None:
    """MA normalizes this audio itself, so the engine's own normalization is switched off."""
    backend = _make_backend(tmp_path)
    prefs = backend._data_dir / "settings" / "Users" / "alice-user" / "prefs"
    prefs.parent.mkdir(parents=True)
    prefs.write_text("some.engine.key=1\n", encoding="utf-8")
    backend._prepare_data_dir(normalize=False)
    content = prefs.read_text(encoding="utf-8").splitlines()
    assert "some.engine.key=1" in content
    assert "audio.normalize_v2=false" in content
    # MA mixes the queue's crossfade itself, so the engine's own is always off
    assert "audio.crossfade_v2=false" in content
    # the ceiling is stated rather than left to the engine's own default
    assert "audio.play_bitrate_enumeration=5" in content
    assert "audio.play_bitrate_non_metered_enumeration=5" in content
    assert "audio.play_bitrate_non_metered_migrated=true" in content


def test_disabling_crossfade_writes_the_boolean(tmp_path: Path) -> None:
    """Crossfade off is written explicitly, so a stale 'on' cannot survive."""
    backend = _make_backend(tmp_path)
    prefs = backend._data_dir / "settings" / "prefs"
    prefs.parent.mkdir(parents=True)
    prefs.write_text("audio.crossfade_v2=true\naudio.crossfade.time_v2=8000\n", encoding="utf-8")
    backend._prepare_data_dir(normalize=False)
    content = prefs.read_text(encoding="utf-8").splitlines()
    assert "audio.crossfade_v2=false" in content
    assert not any(line.startswith("audio.crossfade.time_v2") for line in content)


async def test_setup_requires_an_api_key(tmp_path: Path) -> None:
    """Without a stored API key the user must be sent back through the setup flow."""
    backend = _make_backend(tmp_path)
    with pytest.raises(LoginFailed) as err:
        await backend.setup()
    assert err.value.translation_key == "soloist_pairing_required"


async def test_setup_requires_a_paired_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An API key without a paired session also routes back to the setup flow."""
    backend = _make_backend(tmp_path, {CONF_SOLOIST_API_KEY: "k" * 20, CONF_SOLOIST_CONSENT: True})
    _install_fake_binary_manager(monkeypatch)
    with pytest.raises(LoginFailed) as err:
        await backend.setup()
    assert err.value.translation_key == "soloist_pairing_required"


async def test_streaming_without_setup_is_refused(tmp_path: Path) -> None:
    """A backend whose setup never ran refuses to stream instead of half-starting."""
    backend = _make_backend(tmp_path)
    with pytest.raises(AudioError, match="not started"):
        async for _ in backend.stream_spotify_uri(TRACK_A):
            pass


def test_session_present_detection(tmp_path: Path) -> None:
    """Only the engine's per-account state counts as paired."""
    data_dir = tmp_path / "soloist-data"
    assert soloist_session_present(data_dir) is False
    data_dir.mkdir()
    (data_dir / WS_ADDR_FILE).write_text("127.0.0.1", encoding="utf-8")
    (data_dir / WS_PORT_FILE).write_text("1234", encoding="utf-8")
    assert soloist_session_present(data_dir) is False
    # everything a spawn leaves behind outlives the pairing it ran on: the engine
    # keeps its identity, lock, cache and crash handler in the data dir even
    # though it is given a cache dir of its own, and Music Assistant writes the
    # prefs there before every spawn
    (data_dir / "settings").mkdir()
    (data_dir / "settings" / "prefs").write_text("audio.normalize_v2=false\n", encoding="utf-8")
    (data_dir / ".device_id").write_text("6b6c2a07", encoding="utf-8")
    (data_dir / ".lock").write_bytes(b"")
    (data_dir / "cache" / "Users" / "spotify-user-user").mkdir(parents=True)
    (data_dir / "crashpad").mkdir()
    assert soloist_session_present(data_dir) is False
    (data_dir / "settings" / "Users" / "spotify-user-user").mkdir(parents=True)
    assert soloist_session_present(data_dir) is True


# what one FIFO read typically holds: whole frames, 50 ms of capture
_CHUNK = _BYTES_PER_SECOND // 20


def _make_provider(tmp_path: Path, setup_data: dict[str, Any] | None = None) -> SpotifyProvider:
    """Return a SpotifyProvider (bypassing __init__) with the given setup_data."""
    prov = object.__new__(SpotifyProvider)
    config = MagicMock(instance_id="spotify--test")
    config.get_value = MagicMock(return_value=None)
    config.values = {}
    prov.config = config
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov.available = True
    mass = MagicMock()
    mass.storage_path = str(tmp_path / "storage")
    mass.cache_path = str(tmp_path / "cache")
    # get_setup_value reads the live setup_data blob from the store
    mass.config.get = MagicMock(return_value=setup_data or {})
    mass.config.get_raw_provider_config_value = MagicMock(return_value=None)
    # the store keeps values encrypted; decrypt is an identity map for the test
    mass.config.decrypt_string = MagicMock(side_effect=lambda value: value)
    prov.mass = mass
    return prov


def _make_backend(tmp_path: Path, setup_data: dict[str, Any] | None = None) -> SoloistBackend:
    """Return a SoloistBackend on a mocked provider."""
    return SoloistBackend(_make_provider(tmp_path, setup_data))


def _streamable_backend(tmp_path: Path) -> SoloistBackend:
    """Return a backend that passes the started check, with no binary download."""
    backend = _make_backend(tmp_path, {CONF_SOLOIST_API_KEY: "k" * 20})
    backend._server = MagicMock()
    backend._binary = tmp_path / "soloist-bin"
    return backend


def _streamdetails_for(
    *,
    queue_id: str | None = "player1",
    uri: str = TRACK_A,
    media_type: MediaType = MediaType.TRACK,
) -> StreamDetails:
    """Return stream details for a Spotify item served by the test instance."""
    return StreamDetails(
        provider="spotify--test",
        item_id=uri.rsplit(":", 1)[1],
        audio_format=AudioFormat(content_type=ContentType.PCM_S16LE),
        media_type=media_type,
        queue_id=queue_id,
    )


def _install_fake_binary_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the shared binary manager so no download or exec is attempted."""
    manager = MagicMock()
    manager.ensure_fresh = AsyncMock(return_value=Path("/nonexistent/soloist"))
    monkeypatch.setattr(soloist_backend, "SoloistBinaryManager", MagicMock(return_value=manager))


def _make_run(
    tmp_path: Path,
    uri: str = TRACK_A,
    seek_ms: int = 0,
    duration: float | None = 180,
    *,
    streamdetails: StreamDetails | None = None,
    backend: SoloistBackend | None = None,
) -> _SingleTrackRun:
    """Return a run for the given item, with its process/sink/client replaced by mocks."""
    if streamdetails is None:
        streamdetails = _streamdetails_for(uri=uri)
    if duration is not None:
        streamdetails.duration = duration
    run = _SingleTrackRun(backend or _make_backend(tmp_path), uri, seek_ms, streamdetails)
    run._sink = AsyncMock()
    client = AsyncMock()
    client.connected = True
    run._client = client
    run._proc = MagicMock(returncode=None)
    run._logged_in = True
    run._sink_running = True
    # a capture idling on the FIFO, as the running reader does between reads
    run._read_waiting = True
    return run


def _live_run(
    tmp_path: Path, duration: float | None = 180, *, backend: SoloistBackend | None = None
) -> _SingleTrackRun:
    """Return a run whose item is playing and whose audio is flowing."""
    run = _make_run(tmp_path, duration=duration, backend=backend)
    _swallow_tasks(run)
    run._started.set()
    run._started_at = 0.0
    return run


def _swallow_tasks(run: _SingleTrackRun) -> MagicMock:
    """Replace the run's task scheduling with a mock that discards the coroutines."""
    create_task = MagicMock(side_effect=lambda coro: coro.close())
    run.mass.create_task = create_task  # type: ignore[method-assign]
    return create_task


def _run_tasks(run: _SingleTrackRun) -> list[asyncio.Task[Any]]:
    """Have the run's scheduled tasks actually run, and return them for joining."""
    tasks: list[asyncio.Task[Any]] = []

    def _create_task(coro: Any) -> asyncio.Task[Any]:
        tasks.append(task := asyncio.get_running_loop().create_task(coro))
        return task

    run.mass.create_task = MagicMock(side_effect=_create_task)  # type: ignore[method-assign]
    return tasks


def _cancel_run_tasks(run: _SingleTrackRun) -> None:
    """Cancel the watches a run started on its own."""
    for task in run._tasks:
        task.cancel()


def _client(run: _SingleTrackRun) -> AsyncMock:
    """Return the run's mocked engine client."""
    return cast("AsyncMock", run._client)


def _sink(run: _SingleTrackRun) -> AsyncMock:
    """Return the run's mocked capture sink."""
    return cast("AsyncMock", run._sink)


def _current_run(backend: SoloistBackend) -> _SingleTrackRun | None:
    """Return the backend's run, read afresh."""
    return backend._run


def _holds_account(backend: SoloistBackend) -> bool:
    """Return whether the backend counts the account as Music Assistant's, read afresh."""
    return backend.holds_account


def _is_stopped(run: _SingleTrackRun) -> bool:
    """Return whether the run's teardown has begun, read afresh."""
    return run.stopped


def _delivery(run: _SingleTrackRun) -> _Delivery:
    """Return the run's current delivery, read afresh."""
    return run._delivery


async def _capture(run: _SingleTrackRun, data: bytes) -> None:
    """Hand capture bytes to the run the way the FIFO reader does."""
    for offset in range(0, len(data), _CHUNK):
        assert await run._deliver(data[offset : offset + _CHUNK])


def _cushioned(run: _SingleTrackRun) -> bytes:
    """Return the audio waiting in the run's cushion, without the end sentinel."""
    chunks = run._delivery.chunks
    collected = bytearray()
    while not chunks.empty():
        if (chunk := chunks.get_nowait()) is not None:
            collected.extend(chunk)
    return bytes(collected)


async def _collect(run: _SingleTrackRun) -> bytes:
    """Return everything the run streams, up to where its delivery ended."""
    collected = bytearray()
    async for chunk in run.stream():
        collected.extend(chunk)
    return bytes(collected)


def _audio(seconds: float, value: int = 1) -> bytes:
    """Return the given length of non-silent capture."""
    return bytes([value]) * (round(seconds * _BYTES_PER_SECOND) // _FRAME_BYTES * _FRAME_BYTES)


def _silence(seconds: float) -> bytes:
    """Return the given length of digital silence."""
    return _audio(seconds, 0)


def _daemon_saying(*lines: str) -> MagicMock:
    """Return a process whose captured output is the given lines."""

    async def _iter_stdout() -> AsyncGenerator[str]:
        for line in lines:
            yield line

    return MagicMock(iter_stdout=_iter_stdout)


def _playback_event(
    status: str,
    *,
    uri: str | None = None,
    position_ms: int | None = None,
    duration_ms: int | None = None,
) -> SoloistEvent:
    """Return a playback_changed event, optionally with the item and its length."""
    item = None
    if uri is not None:
        decorations = {"playback": {"duration_ms": duration_ms}} if duration_ms else {}
        item = SoloistEntity(uri=uri, entity_type="track", decorations=decorations)
    position = (
        SoloistPosition(position_ms=position_ms, timestamp_ms=0)
        if position_ms is not None
        else None
    )
    return SoloistEvent(
        type="playback_changed",
        data=SoloistPlaybackState(status=status, item=item, position=position),
        raw={},
    )


def _track_event(uri: str) -> SoloistEvent:
    """Return a track_changed event to the given item."""
    return SoloistEvent(
        type="track_changed",
        data=SoloistTrackChanged(item=SoloistEntity(uri=uri, entity_type="track")),
        raw={},
    )


def _device_event(*, active: bool) -> SoloistEvent:
    """Return a device_changed event."""
    return SoloistEvent(type="device_changed", data=SoloistDeviceChanged(is_active=active), raw={})


def _confirm_seeks(run: _SingleTrackRun) -> None:
    """Have the mocked engine report every seek as landed."""
    _client(run).seek.side_effect = lambda position_ms, **_: run._observe_position(position_ms)


async def test_a_full_cushion_pauses_the_engine(tmp_path: Path) -> None:
    """When the consumer stops taking audio, the sink is suspended, not overflowed."""
    run = _make_run(tmp_path)
    delivery = _delivery(run)
    sink = _sink(run)
    while not delivery.chunks.full():
        delivery.chunks.put_nowait(b"\x01")

    blocked = asyncio.ensure_future(run._hand_over(delivery, b"\x02"))
    await asyncio.sleep(0.01)
    assert not blocked.done()
    sink.suspend.assert_awaited_once()

    # the consumer takes a chunk: the write lands and the engine gets the sink back
    assert delivery.chunks.get_nowait() == b"\x01"
    assert await blocked is True
    sink.resume.assert_awaited_once()


async def test_a_full_cushion_still_ends_the_stream(tmp_path: Path) -> None:
    """The end of delivery survives a cushion with no room left for the sentinel."""
    # no duration: this covers the cushion, not how much audio arrived
    run = _make_run(tmp_path, duration=None)
    delivery = _delivery(run)
    while not delivery.chunks.full():
        delivery.chunks.put_nowait(b"\x01" * 64)
    run._mark_done(delivery)
    # nothing may re-signal the end once the consumer drains: the flag carries it
    assert len(await _collect(run)) == delivery.chunks.maxsize * 64


@pytest.mark.usefixtures("virtual_clock")
async def test_a_stream_letting_go_frees_a_capture_waiting_on_its_cushion(tmp_path: Path) -> None:
    """The capture must not stay blocked on audio nobody takes anymore."""
    run = _live_run(tmp_path)
    delivery = _delivery(run)
    while not delivery.chunks.full():
        delivery.chunks.put_nowait(b"\x01")
    blocked = asyncio.ensure_future(run._hand_over(delivery, b"\x02"))
    await asyncio.sleep(0.01)
    assert run.release() is True
    assert await asyncio.wait_for(blocked, 2) is True
    _cancel_run_tasks(run)


async def test_an_engine_that_owed_audio_is_not_kept_for_a_seek(tmp_path: Path) -> None:
    """A seek after a stall gets a fresh run instead of the engine that stalled."""
    run = _live_run(tmp_path)
    run._stalled_for = soloist_backend._STUCK_ENGINE_S
    assert run.release() is False


async def test_a_failed_run_surfaces_its_error_to_the_stream(tmp_path: Path) -> None:
    """The consumer sees the run's real failure, not a clean end."""
    run = _make_run(tmp_path)
    _swallow_tasks(run)
    _delivery(run).chunks.put_nowait(b"\x01" * 64)
    run._fail("the engine broke")
    with pytest.raises(AudioError, match="the engine broke"):
        await _collect(run)


def _end_with(run: _SingleTrackRun, audio: bytes, *, returncode: int | None = 0) -> None:
    """Have the run's delivery end after the given audio, on the given engine exit."""
    if audio:
        _delivery(run).chunks.put_nowait(audio)
    if returncode is not None:
        run._engine_exited = True
        cast("MagicMock", run._proc).returncode = returncode
    run._mark_done(_delivery(run))


async def test_a_run_that_delivered_nothing_is_rejected(tmp_path: Path) -> None:
    """A run still going that rendered nothing must not read as a completed stream."""
    run = _make_run(tmp_path, duration=152)
    _end_with(run, b"\x01" * _FRAME_BYTES, returncode=None)
    with pytest.raises(AudioError, match="stopped before it played"):
        await _collect(run)


async def test_a_refused_item_is_reported_as_a_refusal(tmp_path: Path) -> None:
    """A clean exit with no audio is Spotify refusing the track, not a broken engine."""
    run = _make_run(tmp_path, duration=152)
    _end_with(run, b"")
    with pytest.raises(AudioError, match="would not play this track"):
        await _collect(run)


@pytest.mark.parametrize("returncode", [1, -9])
@pytest.mark.parametrize("audio_s", [0.0, 30.0])
async def test_a_crashed_run_is_reported_whatever_it_played(
    tmp_path: Path, returncode: int, audio_s: float
) -> None:
    """An engine that died on its item did not end it, however much audio arrived first."""
    run = _make_run(tmp_path, duration=152)
    _end_with(run, _audio(audio_s), returncode=returncode)
    with pytest.raises(AudioError, match=f"engine exit code {returncode}"):
        await _collect(run)


async def test_an_item_the_spotify_app_skips_ends_early_without_an_error(tmp_path: Path) -> None:
    """Next pressed in the Spotify app ends the run cleanly, part-way through its item."""
    run = _make_run(tmp_path, duration=152)
    _end_with(run, _audio(30.0))
    assert await _collect(run) == _audio(30.0)


@pytest.mark.parametrize(
    ("duration", "seek_ms", "audio_s"),
    [
        # what a seek skipped is not audio the engine failed to deliver
        (60, 55_000, 4.9),
        # a seek can leave an item with almost nothing left to play
        (60, 59_500, 0.0),
        # a complete delivery arrives short by what the lead trim took off it
        (0.9, 0, 0.9),
    ],
)
async def test_an_item_with_little_left_to_play_is_accepted(
    tmp_path: Path, duration: float, seek_ms: int, audio_s: float
) -> None:
    """Little audio is all there was to deliver."""
    run = _make_run(tmp_path, duration=duration, seek_ms=seek_ms)
    _end_with(run, _audio(audio_s))
    assert await _collect(run) == _audio(audio_s)


async def test_a_short_item_that_played_nothing_is_still_reported(tmp_path: Path) -> None:
    """An item of a few seconds that rendered nothing was refused like any other."""
    run = _make_run(tmp_path, duration=5)
    _end_with(run, b"")
    with pytest.raises(AudioError, match="would not play this track"):
        await _collect(run)


async def test_a_stopped_run_is_not_judged_incomplete(tmp_path: Path) -> None:
    """A consumer that left early is the normal end of an aborted stream."""
    run = _make_run(tmp_path, duration=152)
    run._stopped = True
    _end_with(run, b"\x01" * _FRAME_BYTES, returncode=None)
    assert await _collect(run) == b"\x01" * _FRAME_BYTES


async def test_stop_does_not_report_an_engine_that_exits_on_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An engine that takes its time to exit on SIGINT is not reported as unstoppable.

    The run's log reader stays on the engine's stdout across the close, so the
    close has to reap the engine without reading that pipe itself; the warning
    is reserved for an engine that survived the SIGKILL escalation.
    """
    # close() leaves the pipe to the log reader at once
    monkeypatch.setattr(process_module, "STREAM_RELEASE_TIMEOUT", 0)
    run = _make_run(tmp_path)
    ready = asyncio.Event()
    run.logger = MagicMock()
    run.logger.debug.side_effect = lambda _fmt, line: ready.set() if line == "ready" else None
    proc = AsyncProcess(
        [sys.executable, "-c", _SLOW_EXIT_ENGINE], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    # the loop's clock stands still while the engine lives, so close() never gets
    # to its SIGKILL of an engine that is exiting, however slow the machine is
    hold_loop_clock(monkeypatch, until=lambda: proc.returncode is not None)
    await proc.start()
    run._proc = proc
    run._log_task = asyncio.create_task(run._log_output(proc))
    await asyncio.wait_for(ready.wait(), 5)

    async with asyncio.timeout(5):
        await run.stop()

    run.logger.warning.assert_not_called()
    assert proc.returncode == 0


@pytest.mark.parametrize(
    "report",
    [
        _track_event(TRACK_A),
        # the engine loads its item before it plays it
        _playback_event("buffering", uri=TRACK_A),
        _playback_event("playing", uri=TRACK_A),
    ],
)
async def test_the_engines_report_of_its_item_starts_the_run(
    tmp_path: Path, report: SoloistEvent
) -> None:
    """The engine reaching the item is what playback start means, whatever it reports first."""
    run = _make_run(tmp_path)
    assert not run.played
    await run._handle_event(report)
    assert run.played


async def test_a_report_of_another_item_before_the_start_is_left_alone(tmp_path: Path) -> None:
    """Only the device report tells that another player took the account."""
    run = _make_run(tmp_path)
    create_task = _swallow_tasks(run)
    await run._handle_event(_playback_event("playing", uri=TRACK_B, duration_ms=200_000))
    assert not run.played
    assert run._error is None
    assert run._length_ms == 180_000
    create_task.assert_not_called()


async def test_the_exact_length_replaces_the_rounded_one(tmp_path: Path) -> None:
    """Only a playing report carries the length to the millisecond."""
    run = _make_run(tmp_path, duration=180)
    await run._handle_event(_playback_event("buffering", uri=TRACK_A, duration_ms=179_000))
    assert run._length_ms == 179_000
    assert run._bytes_owed(_delivery(run)) is None
    await run._handle_event(_playback_event("playing", uri=TRACK_A, duration_ms=179_456))
    assert run._length_ms == 179_456
    assert run._bytes_owed(_delivery(run)) is not None
    # a later report that rounds it again changes nothing
    await run._handle_event(_playback_event("buffering", uri=TRACK_A, duration_ms=179_000))
    assert run._length_ms == 179_456


def _length_report(run: _SingleTrackRun) -> MagicMock:
    """Return the mock the run reports the exact length of its stream to."""
    return cast("MagicMock", run.mass.streams.report_source_length)


async def test_the_exact_length_is_reported_for_the_stream_of_its_item(tmp_path: Path) -> None:
    """The streams core learns the exact length of the audio, not the catalog's."""
    streamdetails = _streamdetails_for()
    run = _make_run(tmp_path, streamdetails=streamdetails)
    await run._handle_event(_playback_event("buffering", uri=TRACK_A, duration_ms=179_000))
    _length_report(run).assert_not_called()
    await run._handle_event(_playback_event("playing", uri=TRACK_A, duration_ms=179_456))
    _length_report(run).assert_called_once_with(streamdetails, 179.456)
    # a length the engine corrects is reported again
    await run._handle_event(_playback_event("playing", uri=TRACK_A, duration_ms=179_460))
    _length_report(run).assert_called_with(streamdetails, 179.46)


async def test_the_length_of_a_chapter_is_not_reported_for_its_audiobook(tmp_path: Path) -> None:
    """A chapter is only a part of the audio of its audiobook."""
    book = _streamdetails_for(uri="spotify:show:book", media_type=MediaType.AUDIOBOOK)
    run = _make_run(tmp_path, uri=CHAPTER_A, streamdetails=book)
    await run._handle_event(_playback_event("playing", uri=CHAPTER_A, duration_ms=179_456))
    _length_report(run).assert_not_called()


def test_a_seek_is_confirmed_only_near_its_target(tmp_path: Path) -> None:
    """A pre-seek position report cannot confirm the seek."""
    run = _make_run(tmp_path)
    run._seek_target_ms = 60_000
    run._observe_position(0)
    assert not run._seek_landed.is_set()
    run._observe_position(58_000)
    assert run._seek_landed.is_set()


def test_the_args_run_the_single_track_mode_on_the_item(tmp_path: Path) -> None:
    """Every run is spawned on the one URI it plays."""
    backend = _make_backend(tmp_path, {CONF_SOLOIST_API_KEY: "k" * 20})
    backend._binary = tmp_path / "soloist-bin"
    args = backend._session_args(TRACK_A)
    assert args[args.index("--single-track") + 1] == TRACK_A
    assert "--device-name" in args
    assert args[args.index("--integrator-name") + 1] == "music-assistant"


async def test_the_engine_wandering_to_another_item_ends_this_one(tmp_path: Path) -> None:
    """What the engine renders after it moved on by itself is not this item's audio."""
    run = _live_run(tmp_path)
    await _capture(run, _audio(2.0))
    await run._handle_event(_track_event(TRACK_B))
    # the daemon is put down rather than left to play on
    cast("MagicMock", run.mass.create_task).assert_called_once()
    assert await _collect(run) == _audio(2.0)


@pytest.mark.usefixtures("virtual_clock")
async def test_an_idle_engine_is_done_with_its_item(tmp_path: Path) -> None:
    """The engine reports idle right before it exits: the sink's padding then ends the item."""
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    reader.feed_data(_audio(0.05))
    reading = asyncio.ensure_future(run._read_capture())
    await asyncio.sleep(0.05)
    await run._handle_event(_playback_event("idle"))
    reader.feed_data(_silence(0.05))
    await asyncio.wait_for(reading, 2)
    assert _delivery(run).done
    assert _cushioned(run) == _audio(0.05)


async def test_an_idle_report_before_the_item_started_is_no_end(tmp_path: Path) -> None:
    """An engine that has not reached its item yet has nothing to end."""
    run = _make_run(tmp_path)
    await run._handle_event(_playback_event("idle"))
    assert run._engine_alive()


@pytest.mark.parametrize("status", ["paused", "idle", "stopped"])
async def test_a_report_of_the_item_at_rest_is_no_start(tmp_path: Path, status: str) -> None:
    """Only the engine loading or playing its item starts the run."""
    run = _make_run(tmp_path)
    await run._handle_event(_playback_event(status, uri=TRACK_A))
    assert not run.played
    assert run._engine_alive()


async def test_losing_the_device_mid_item_is_reported_as_a_takeover(tmp_path: Path) -> None:
    """Another player taking the account is what ends this item, and it must say so."""
    run = _live_run(tmp_path)
    await run._handle_event(_device_event(active=False))
    assert run._error is not None
    assert "already streaming somewhere else" in run._error
    assert run.lost_account


def _not_started(run: _SingleTrackRun) -> None:
    run._started.clear()
    run._started_at = None


def _engine_exited(run: _SingleTrackRun) -> None:
    run._engine_exited = True


def _item_over(run: _SingleTrackRun) -> None:
    run._item_over = True


def _delivery_done(run: _SingleTrackRun) -> None:
    run._delivery.done = True


def _stopped(run: _SingleTrackRun) -> None:
    run._stopped = True


def _released(run: _SingleTrackRun) -> None:
    run._delivery.released = True


def _seeking(run: _SingleTrackRun) -> None:
    run._seeking = True


@pytest.mark.parametrize("settle", [_not_started, _engine_exited, _item_over, _stopped])
async def test_a_run_shedding_the_device_is_no_takeover(
    tmp_path: Path, settle: Callable[[_SingleTrackRun], None]
) -> None:
    """The engine reports itself inactive while it starts up, and again on its way out."""
    run = _live_run(tmp_path)
    settle(run)
    await run._handle_event(_device_event(active=False))
    assert run._error is None
    assert not run.lost_account
    cast("MagicMock", run.mass.create_task).assert_not_called()


async def test_losing_the_device_with_no_stream_stands_down_quietly(tmp_path: Path) -> None:
    """A run kept for a seek has no stream to fail and no queue to stop."""
    run = _live_run(tmp_path)
    _released(run)
    await run._handle_event(_device_event(active=False))
    assert run._error is None
    assert run.lost_account
    cast("MagicMock", run.mass.create_task).assert_called_once()
    cast("MagicMock", run.mass).player_queues.stop.assert_not_called()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_takeover_stops_the_queue_before_its_stream_fails(tmp_path: Path) -> None:
    """A stream failing before the queue stopped skips to the next item, taking the account back."""
    run = _live_run(tmp_path)
    tasks = _run_tasks(run)
    consumer = asyncio.ensure_future(_collect(run))
    await asyncio.sleep(0)
    stream_failed_before_the_stop: list[bool] = []

    async def _stop(_queue_id: str) -> None:
        # the player acknowledges the stop only after a round trip
        await asyncio.sleep(0.01)
        stream_failed_before_the_stop.append(consumer.done())

    queues = cast("MagicMock", run.mass).player_queues
    queues.stop = AsyncMock(side_effect=_stop)
    await run._handle_event(_device_event(active=False))
    with pytest.raises(AudioError, match="already streaming somewhere else"):
        async with asyncio.timeout(5):
            await consumer
    queues.stop.assert_awaited_once_with("player1")
    assert stream_failed_before_the_stop == [False]
    await asyncio.gather(*tasks)
    assert run.stopped


def _shorten_pause_grace(monkeypatch: pytest.MonkeyPatch) -> float:
    """Shrink the wait a pause is given to prove external, and return a sleep past it."""
    monkeypatch.setattr(soloist_backend, "_EXTERNAL_PAUSE_GRACE_S", 0.02)
    return 0.1


@pytest.mark.usefixtures("virtual_clock")
async def test_a_pause_from_spotify_mid_item_stops_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause from the Spotify app is not a broken track: the queue stops once."""
    past_grace = _shorten_pause_grace(monkeypatch)
    run = _live_run(tmp_path)
    mass = cast("MagicMock", run.mass)
    await run._handle_event(_playback_event("playing"))
    mass.player_queues.stop.assert_not_called()
    await run._handle_event(_playback_event("paused"))
    # the engine repeats the pause in its next snapshot
    await run._handle_event(_playback_event("paused"))
    await asyncio.sleep(past_grace)
    mass.player_queues.stop.assert_called_once_with("player1")
    mass.create_task.assert_called_once()
    assert run._error is None


@pytest.mark.parametrize(
    "settle", [_engine_exited, _item_over, _delivery_done, _stopped, _released]
)
@pytest.mark.parametrize("settles", ["before_the_pause", "within_the_grace"])
async def test_a_pause_as_the_run_ends_does_not_stop_the_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settle: Callable[[_SingleTrackRun], None],
    settles: str,
) -> None:
    """The engine settling as its item ends or its stream lets go is no listener's pause."""
    past_grace = _shorten_pause_grace(monkeypatch)
    run = _live_run(tmp_path)
    await run._handle_event(_playback_event("playing"))
    if settles == "before_the_pause":
        settle(run)
    await run._handle_event(_playback_event("paused"))
    settle(run)
    await asyncio.sleep(past_grace)
    cast("MagicMock", run.mass).player_queues.stop.assert_not_called()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_pause_the_app_takes_back_does_not_stop_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Play pressed again in the Spotify app before the grace ran out leaves the queue alone."""
    past_grace = _shorten_pause_grace(monkeypatch)
    run = _live_run(tmp_path)
    await run._handle_event(_playback_event("playing"))
    await run._handle_event(_playback_event("paused"))
    first_watch = run._pause_watch
    # a resume may land as a rebuffer first
    await run._handle_event(_playback_event("buffering"))
    await asyncio.sleep(past_grace)
    cast("MagicMock", run.mass).player_queues.stop.assert_not_called()
    assert first_watch is not None
    assert first_watch.done()


async def test_a_repeated_pause_gets_its_own_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause taken back and repeated is judged on a fresh deadline, not the first one's."""
    _shorten_pause_grace(monkeypatch)
    run = _live_run(tmp_path)
    await run._handle_event(_playback_event("playing"))
    await run._handle_event(_playback_event("paused"))
    first_watch = run._pause_watch
    await run._handle_event(_playback_event("playing"))
    await run._handle_event(_playback_event("paused"))
    await asyncio.sleep(0)
    assert first_watch is not None
    assert first_watch.cancelled()
    assert run._pause_watch is not first_watch
    _cancel_run_tasks(run)


async def test_a_pause_before_audio_flows_does_not_stop_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run still seeking to its start position has released no audio to pause."""
    past_grace = _shorten_pause_grace(monkeypatch)
    run = _live_run(tmp_path)
    _seeking(run)
    await run._handle_event(_playback_event("paused"))
    await asyncio.sleep(past_grace)
    cast("MagicMock", run.mass).player_queues.stop.assert_not_called()


async def test_the_engine_is_kept_at_unity_volume(tmp_path: Path) -> None:
    """A volume change from the Spotify app would scale the captured audio."""
    run = _live_run(tmp_path)
    await run._handle_event(
        SoloistEvent(type="volume_changed", data=SoloistVolumeChanged(volume=40), raw={})
    )
    _client(run).set_volume.assert_awaited_once_with(100)
    _client(run).set_volume.reset_mock()
    await run._handle_event(
        SoloistEvent(type="volume_changed", data=SoloistVolumeChanged(volume=100), raw={})
    )
    _client(run).set_volume.assert_not_called()
    # a full state report carries the volume too
    await run._handle_event(
        SoloistEvent(
            type="playback_state", data=SoloistPlaybackState(status="playing", volume=60), raw={}
        )
    )
    _client(run).set_volume.assert_awaited_once_with(100)


async def test_a_failed_sign_in_fails_the_run_at_once(tmp_path: Path) -> None:
    """The engine's failed-login line ends the run; the daemon itself only sits there."""
    run = _make_run(tmp_path)
    run._logged_in = False
    create_task = _swallow_tasks(run)
    run.backend.provider.unload_with_error = MagicMock()  # type: ignore[method-assign]
    await run._log_output(_daemon_saying("login failed: make sure --api-key is valid"))
    assert run._error is not None
    assert "could not sign in" in run._error
    # the daemon is put down right away rather than left to sit out the budget
    create_task.assert_called_once()
    # a sign-in turned down once is not a lost pairing: the item fails, the
    # provider stays up and the next track signs in afresh
    with pytest.raises(AudioError, match="could not sign in"):
        run._raise_startup_error("did not start up correctly")
    run.backend.provider.unload_with_error.assert_not_called()


async def test_a_login_complaint_once_the_item_plays_is_left_to_the_engine(
    tmp_path: Path,
) -> None:
    """An item that started has audio to lose; a later login complaint is the engine's."""
    run = _live_run(tmp_path)
    await run._log_output(_daemon_saying("login failed: make sure --api-key is valid"))
    assert run._error is None


def test_a_sign_in_that_never_arrived_is_not_a_lost_pairing(tmp_path: Path) -> None:
    """Timing out on the login fails the item and leaves the provider in service."""
    run = _make_run(tmp_path)
    run._logged_in = False
    run.backend.provider.unload_with_error = MagicMock()  # type: ignore[method-assign]
    with pytest.raises(AudioError, match="could not connect and sign in"):
        run._raise_startup_error("could not connect and sign in")
    run.backend.provider.unload_with_error.assert_not_called()


async def test_a_confirmed_lost_pairing_sends_the_user_back_through_setup(
    tmp_path: Path,
) -> None:
    """The engine advertising itself for pairing, with no stored session, points at setup."""
    run = _make_run(tmp_path)
    run._logged_in = False
    _swallow_tasks(run)
    run.backend.provider.unload_with_error = MagicMock()  # type: ignore[method-assign]
    # the data directory under tmp_path holds no session to confirm against
    await run._log_output(
        _daemon_saying('waiting for login - connect to "Music Assistant" from your Spotify app')
    )
    assert run._unpaired is True
    with pytest.raises(LoginFailed) as err:
        run._raise_startup_error("did not start up correctly")
    assert err.value.translation_key == "soloist_pairing_required"
    run.backend.provider.unload_with_error.assert_called_once()


async def _read_for(run: _SingleTrackRun, seconds: float = 0.1) -> asyncio.Future[None]:
    """Have the capture read what its FIFO holds, and return the reader still running."""
    reading = asyncio.ensure_future(run._read_capture())
    await asyncio.sleep(seconds)
    return reading


async def _stop_reading(run: _SingleTrackRun, reading: asyncio.Future[None]) -> None:
    """End a capture reader left running by a test."""
    run._stopped = True
    await asyncio.wait_for(reading, 2)
    _cancel_run_tasks(run)


@pytest.mark.usefixtures("virtual_clock")
async def test_what_the_sink_renders_before_the_item_starts_is_dropped(tmp_path: Path) -> None:
    """The capture is read from the spawn on, and the item starts on a whole frame."""
    run = _make_run(tmp_path)
    _swallow_tasks(run)
    run._reader = reader = asyncio.StreamReader()
    # not a whole number of frames: the item's audio has to stay on the frame grid
    reader.feed_data(_audio(0.05, 9) + b"\x09" * 3)
    reading = await _read_for(run)
    assert _cushioned(run) == b""
    await run._handle_event(_playback_event("playing", uri=TRACK_A))
    reader.feed_data(b"\x09" * 5 + _audio(0.25))
    await asyncio.sleep(0.1)
    assert _cushioned(run) == _audio(0.25)
    await _stop_reading(run, reading)


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize("status", ["buffering", "paused"])
async def test_padding_while_the_engine_holds_is_not_the_items_audio(
    tmp_path: Path, status: str
) -> None:
    """The zeros a running sink renders while Spotify loads or is paused never reach the item."""
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    await run._handle_event(_playback_event(status, uri=TRACK_A))
    # not a whole number of frames: what is left of the last one stays on the grid
    reader.feed_data(_silence(0.05) + b"\x00" * 3)
    reading = await _read_for(run)
    assert _cushioned(run) == b""
    # the engine's audio arrives before its report that it plays again
    reader.feed_data(b"\x00" * 5 + _audio(0.25))
    await asyncio.sleep(0.1)
    assert _cushioned(run) == _audio(0.25)
    await _stop_reading(run, reading)


@pytest.mark.usefixtures("virtual_clock")
async def test_silence_while_the_engine_loads_at_the_items_end_is_its_own(tmp_path: Path) -> None:
    """In its last seconds the engine reports loading while the rest of the item still renders."""
    run = _live_run(tmp_path, duration=180)
    run._reader = reader = asyncio.StreamReader()
    # shaped already, so the lead trim is behind it
    await _capture(run, _audio(0.05))
    _delivery(run).read_bytes = round(177 * _BYTES_PER_SECOND)
    _cushioned(run)
    await run._handle_event(_playback_event("buffering", uri=TRACK_A))
    reader.feed_data(_silence(0.05))
    reading = await _read_for(run)
    assert _cushioned(run) == _silence(0.05)
    await _stop_reading(run, reading)


def _shorten_stall_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the capture give up on a silent FIFO within a fraction of a second."""
    monkeypatch.setattr(soloist_backend, "_READ_SLICE_S", 0.01)
    monkeypatch.setattr(soloist_backend, "_STALL_TIMEOUT_S", 0.05)


@pytest.mark.usefixtures("virtual_clock")
async def test_a_capture_that_runs_dry_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running sink always renders: one that sends nothing means the run has died."""
    _shorten_stall_timeout(monkeypatch)
    run = _live_run(tmp_path)
    run._reader = asyncio.StreamReader()
    async with asyncio.timeout(5):
        await run._read_capture()
    assert run._error == "Spotify stopped sending audio"


@pytest.mark.usefixtures("virtual_clock")
async def test_only_padding_from_a_loading_engine_still_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running sink pads a loading engine that never recovers: that is no audio either."""
    _shorten_stall_timeout(monkeypatch)
    # several reads of padding, so it has to add up
    monkeypatch.setattr(soloist_backend, "_STALL_TIMEOUT_S", 0.3)
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    await run._handle_event(_playback_event("buffering", uri=TRACK_A))
    reader.feed_data(_silence(2.0))
    async with asyncio.timeout(5):
        await run._read_capture()
    assert run._error == "Spotify stopped sending audio"
    assert run._raw_total > _READ_CHUNK_SIZE
    # it failed on the padding itself, not once the pipe ran dry
    assert await asyncio.wait_for(reader.read(1), 0.1)


@pytest.mark.usefixtures("virtual_clock")
async def test_padding_from_a_paused_engine_is_no_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause is not audio the engine owes: the pause grace decides what happens next."""
    _shorten_stall_timeout(monkeypatch)
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    await run._handle_event(_playback_event("paused", uri=TRACK_A))
    # far more padding than the stall timeout allows a loading engine
    reader.feed_data(_silence(2.0))
    reading = await _read_for(run, 0.4)
    assert run._raw_total > _READ_CHUNK_SIZE
    assert run._error is None
    assert _cushioned(run) == b""
    await _stop_reading(run, reading)


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize("hold", ["cushion_full", "seeking"])
async def test_a_sink_held_on_purpose_is_no_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str
) -> None:
    """A suspension of our own may outlast the stall timeout: the consumer can stop for minutes."""
    _shorten_stall_timeout(monkeypatch)
    run = _live_run(tmp_path)
    run._reader = asyncio.StreamReader()
    if hold == "cushion_full":
        # a full cushion suspends the sink at the next hand-over
        await run._set_sink(running=False)
    else:
        _seeking(run)
    reading = await _read_for(run, 0.2)
    assert run._error is None
    await _stop_reading(run, reading)


@pytest.mark.usefixtures("virtual_clock")
async def test_the_sinks_padding_after_the_engine_left_ends_the_stream_at_once(
    tmp_path: Path,
) -> None:
    """Once the engine exited, silence in the capture is the sink idling, not the item."""
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    reader.feed_data(_audio(0.2))
    reading = await _read_for(run)
    assert not reading.done()
    _engine_exited(run)
    # what the FIFO still held of the item is read first
    reader.feed_data(_audio(0.05, 2))
    # shorter than an emptied FIFO takes to end the stream by itself
    await asyncio.sleep(soloist_backend._DRAIN_QUIET_S / 2)
    reader.feed_data(_silence(0.2))
    await asyncio.wait_for(reading, 2)
    assert _delivery(run).done
    assert _cushioned(run) == _audio(0.2) + _audio(0.05, 2)


@pytest.mark.usefixtures("virtual_clock")
async def test_a_capture_that_ran_empty_after_the_engine_left_ends_the_stream(
    tmp_path: Path,
) -> None:
    """An emptied FIFO tells the end of the item as well as the sink's padding does."""
    run = _live_run(tmp_path)
    run._reader = reader = asyncio.StreamReader()
    reader.feed_data(_audio(0.2))
    _engine_exited(run)
    async with asyncio.timeout(2):
        await run._read_capture()
    assert _delivery(run).done
    assert _cushioned(run) == _audio(0.2)


async def _know_exact_length(run: _SingleTrackRun, duration_ms: int) -> None:
    """Have the engine report the exact length of the run's item."""
    await run._handle_event(_playback_event("playing", uri=TRACK_A, duration_ms=duration_ms))


async def test_silence_past_the_items_exact_length_is_the_sinks_padding(tmp_path: Path) -> None:
    """The sink pads while the engine winds down; the item ends where its length says."""
    run = _live_run(tmp_path)
    await _know_exact_length(run, 1_000)
    await _capture(run, _audio(0.9) + _silence(0.5))
    assert _cushioned(run) == _audio(0.9) + _silence(0.1)


async def test_audio_past_the_items_exact_length_is_never_cut(tmp_path: Path) -> None:
    """A length that falls short of what the engine renders costs the item nothing."""
    run = _live_run(tmp_path)
    await _know_exact_length(run, 1_000)
    await _capture(run, _audio(1.2) + _silence(0.2))
    assert _cushioned(run) == _audio(1.2)


async def test_a_remainder_under_a_millisecond_gets_no_silence(tmp_path: Path) -> None:
    """The length comes in whole milliseconds: rounding must not put a gap after the item."""
    run = _live_run(tmp_path)
    await _know_exact_length(run, 1_000)
    audio = _audio(1.0)[: -10 * _FRAME_BYTES]
    await _capture(run, audio + _silence(0.2))
    assert _cushioned(run) == audio


async def test_a_silent_ending_the_exit_cut_short_is_brought_to_its_length(tmp_path: Path) -> None:
    """The engine exits before the capture has read the last of a silent ending."""
    run = _live_run(tmp_path)
    await _know_exact_length(run, 2_000)
    await _capture(run, _audio(1.0) + _silence(0.7))
    _engine_exited(run)
    await run._finish_delivery()
    assert await _collect(run) == _audio(1.0) + _silence(1.0)


@pytest.mark.parametrize(
    ("duration_ms", "captured"),
    [
        # an ending that sounds is never followed by silence of our own making
        (2_000, _audio(1.7)),
        # an item the Spotify app skipped is not filled up to its length
        (180_000, _audio(1.5) + _silence(0.2)),
    ],
)
async def test_an_item_that_ended_short_of_its_length_is_left_as_it_is(
    tmp_path: Path, duration_ms: int, captured: bytes
) -> None:
    """Only the missing rest of a silent ending is the capture's to add."""
    run = _live_run(tmp_path)
    await _know_exact_length(run, duration_ms)
    await _capture(run, captured)
    _engine_exited(run)
    cast("MagicMock", run._proc).returncode = 0
    await run._finish_delivery()
    assert await _collect(run) == captured


async def test_a_run_for_another_item_reports_capacity(tmp_path: Path) -> None:
    """A run held by one stream is the one stream slot: anything else waits or resolves elsewhere."""
    backend = _streamable_backend(tmp_path)
    backend._run = _make_run(tmp_path, uri=TRACK_A, backend=backend)
    with pytest.raises(ProviderStreamLimitError):
        await backend._acquire_run(TRACK_B, 0, _streamdetails_for(uri=TRACK_B), continuation=False)


async def test_a_replaced_streams_continuation_is_superseded(tmp_path: Path) -> None:
    """A stream coming back for its next chapter must not take the run of the one that replaced it."""
    backend = _streamable_backend(tmp_path)
    book = _streamdetails_for(uri="spotify:show:book", media_type=MediaType.AUDIOBOOK)
    backend._run = _make_run(tmp_path, uri=CHAPTER_C, streamdetails=book, backend=backend)
    with pytest.raises(StreamSupersededError):
        await backend._acquire_run(CHAPTER_B, 0, book, continuation=True)


async def test_session_normalizes_answers_only_for_the_items_own_run(tmp_path: Path) -> None:
    """Another item gets its own run, whose normalization the configuration decides."""
    backend = _streamable_backend(tmp_path)
    run = _make_run(tmp_path, uri=TRACK_A, backend=backend)
    run.engine_normalizes = False
    backend._run = run
    assert backend.session_normalizes(_streamdetails_for(uri=TRACK_A)) is False
    assert backend.session_normalizes(_streamdetails_for(uri=TRACK_B)) is None
    # a seek of the item after the switch was toggled goes to a fresh run
    run.engine_normalizes = True
    assert backend.session_normalizes(_streamdetails_for(uri=TRACK_A)) is None


async def _held_run(tmp_path: Path, backend: SoloistBackend) -> _SingleTrackRun:
    """Return the backend's run, playing TRACK_A and let go of by its stream mid-item."""
    run = _live_run(tmp_path, backend=backend)
    await _know_exact_length(run, 180_000)
    _confirm_seeks(run)
    backend._run = run
    await backend.release_run(run)
    assert run.held
    return run


def _fresh_runs() -> Any:
    """Let the backend start runs without a binary or an engine."""
    return (
        patch(
            "music_assistant.providers.spotify.backends.soloist.SoloistBinaryManager.ensure_fresh",
            AsyncMock(),
        ),
        patch.object(_SingleTrackRun, "start", AsyncMock()),
    )


@pytest.mark.parametrize("seek_s", [30, 0])
async def test_a_seek_moves_the_engine_its_stream_let_go_of(tmp_path: Path, seek_s: int) -> None:
    """A seek or restart of the item finds its engine still running, and needs no new run."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    previous = _delivery(held)
    seeking_to = _streamdetails_for(uri=TRACK_A)

    run = await backend._acquire_run(TRACK_A, seek_s, seeking_to, continuation=False)

    assert run is held
    assert backend._run is held
    assert not held.held
    assert _delivery(held) is not previous
    assert _delivery(held).seek_target_ms == seek_s * 1000
    _client(held).seek.assert_awaited_once_with(seek_s * 1000)
    # nothing rendered before the seek landed reaches the new stream
    _sink(held).suspend.assert_awaited_once()
    _sink(held).resume.assert_awaited_once()
    assert not held._seeking
    # the stream that takes over gets the exact length the engine reported earlier
    _length_report(held).assert_called_with(seeking_to, 180.0)
    _cancel_run_tasks(held)


async def test_a_seek_wakes_an_engine_the_spotify_app_paused(tmp_path: Path) -> None:
    """Play pressed in Music Assistant after a pause in the app continues on the same engine."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    held._engine_paused = True
    await backend._acquire_run(TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False)
    _client(held).resume.assert_awaited_once()
    _cancel_run_tasks(held)


async def test_another_item_gets_a_fresh_run_at_once(tmp_path: Path) -> None:
    """A run kept for a seek of its item makes way for a skip or a jump."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    held.stop = AsyncMock()  # type: ignore[method-assign]
    starting, started = _fresh_runs()
    with starting, started:
        run = await backend._acquire_run(
            TRACK_B, 0, _streamdetails_for(uri=TRACK_B), continuation=False
        )
    held.stop.assert_awaited_once()
    assert run is not held
    assert backend._run is run
    assert run.spotify_uri == TRACK_B
    _cancel_run_tasks(held)


@pytest.mark.parametrize("gone", [_engine_exited, _item_over, "normalization_toggled"])
async def test_a_seek_gets_a_fresh_run_when_the_engine_cannot_serve_it(
    tmp_path: Path, gone: Callable[[_SingleTrackRun], None] | str
) -> None:
    """An engine that is done, or normalizes otherwise than the queue now asks, is not seeked."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    held.stop = AsyncMock()  # type: ignore[method-assign]
    if callable(gone):
        gone(held)
    else:
        held.engine_normalizes = True
    starting, started = _fresh_runs()
    with starting, started:
        run = await backend._acquire_run(
            TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False
        )
    held.stop.assert_awaited_once()
    assert run is not held
    _client(held).seek.assert_not_called()
    _cancel_run_tasks(held)


async def test_a_seek_never_steals_a_run_its_stream_still_holds(tmp_path: Path) -> None:
    """A second queue occurrence of the same track must not cut its playing twin."""
    backend = _streamable_backend(tmp_path)
    live = _live_run(tmp_path, backend=backend)
    backend._run = live
    with (
        patch.object(backend, "_wait_run_released", AsyncMock()),
        pytest.raises(ProviderStreamLimitError),
    ):
        await backend._acquire_run(TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False)
    assert not live.held
    _client(live).seek.assert_not_called()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_seek_waits_for_the_stream_it_replaces_to_let_go(tmp_path: Path) -> None:
    """A seek races the release of the stream it replaces, and takes the engine after it."""
    backend = _streamable_backend(tmp_path)
    live = _live_run(tmp_path, backend=backend)
    _confirm_seeks(live)
    backend._run = live

    async def _release() -> None:
        await asyncio.sleep(0.1)
        await backend.release_run(live)

    releasing = asyncio.ensure_future(_release())
    run = await backend._acquire_run(
        TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False
    )
    await releasing
    assert run is live
    _client(live).seek.assert_awaited_once_with(30_000)
    _cancel_run_tasks(live)


async def test_a_run_whose_teardown_was_cut_short_is_reclaimed(tmp_path: Path) -> None:
    """A stopped run left behind finishes its teardown instead of reporting capacity."""
    backend = _streamable_backend(tmp_path)
    left = _make_run(tmp_path, uri=TRACK_A, backend=backend)
    _stopped(left)
    left.stop = AsyncMock()  # type: ignore[method-assign]
    backend._run = left
    starting, started = _fresh_runs()
    with starting, started:
        run = await backend._acquire_run(
            TRACK_B, 0, _streamdetails_for(uri=TRACK_B), continuation=False
        )
    left.stop.assert_awaited_once()
    assert run is not left
    assert backend._run is run


async def test_a_failed_seek_falls_back_to_a_fresh_run(tmp_path: Path) -> None:
    """An engine that will not go where it was asked is replaced by one started on the item."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    _client(held).seek.side_effect = SoloistError("websocket connection closed")
    held.stop = AsyncMock()  # type: ignore[method-assign]
    starting, started = _fresh_runs()
    with starting, started:
        run = await backend._acquire_run(
            TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False
        )
    held.stop.assert_awaited_once()
    assert run is not held
    assert backend._run is run
    assert _delivery(run).seek_target_ms == 30_000
    _cancel_run_tasks(held)


async def test_a_seek_cut_short_lets_the_run_go(tmp_path: Path) -> None:
    """No stream takes a run whose seek was cancelled half-way, so nothing would ever stop it."""
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    held.seek_to = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]
    held.stop = AsyncMock()  # type: ignore[method-assign]
    tasks = _run_tasks(held)
    with pytest.raises(asyncio.CancelledError):
        await backend._acquire_run(TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False)
    await asyncio.gather(*tasks)
    held.stop.assert_awaited_once()
    assert backend._run is None
    _cancel_run_tasks(held)


@pytest.mark.parametrize("ended", [_delivery_done, _engine_exited, _item_over])
async def test_a_run_whose_item_ended_stops_with_its_stream(
    tmp_path: Path, ended: Callable[[_SingleTrackRun], None]
) -> None:
    """The next item gets its own run, which can only start once this one is gone."""
    backend = _streamable_backend(tmp_path)
    run = _live_run(tmp_path, backend=backend)
    run.stop = AsyncMock()  # type: ignore[method-assign]
    backend._run = run
    ended(run)
    await backend.release_run(run)
    run.stop.assert_awaited_once()
    assert backend._run is None


@pytest.mark.usefixtures("virtual_clock")
async def test_a_run_let_go_mid_item_stops_when_no_seek_comes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine must not play on to nobody on the account's one stream."""
    monkeypatch.setattr(soloist_backend, "_SEEK_GRACE_S", 0.02)
    backend = _streamable_backend(tmp_path)
    run = _live_run(tmp_path, backend=backend)
    tasks = _run_tasks(run)
    backend._run = run
    await backend.release_run(run)
    # kept for a seek of its item
    assert _current_run(backend) is run
    assert not _is_stopped(run)
    await asyncio.sleep(0.1)
    await asyncio.gather(*tasks)
    assert _is_stopped(run)
    assert _current_run(backend) is None


async def test_the_grace_stop_spares_a_run_a_seek_took_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run serving a stream again is no longer the grace stop's to end."""
    monkeypatch.setattr(soloist_backend, "_SEEK_GRACE_S", 0.02)
    backend = _streamable_backend(tmp_path)
    held = await _held_run(tmp_path, backend)
    tasks = _run_tasks(held)
    await backend._acquire_run(TRACK_A, 30, _streamdetails_for(uri=TRACK_A), continuation=False)
    await asyncio.sleep(0.1)
    await asyncio.gather(*tasks)
    assert not held.stopped
    assert backend._run is held
    # nor does a stop that was already under way take it
    await backend.discard_run(held, unless_taken=True)
    assert backend._run is held


async def test_a_stream_cancelled_again_during_its_release_frees_the_run(
    tmp_path: Path,
) -> None:
    """
    A second cancel while the stream releases its run must not leave the run held.

    The release is shielded, so the second cancel finds nothing to interrupt
    and the run is dropped once the release finishes.
    """
    backend = _streamable_backend(tmp_path)
    run = _live_run(tmp_path, backend=backend)
    _delivery_done(run)
    backend._run = run
    release_started = asyncio.Event()
    finish_release = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    async def _stop(start_error: BaseException | None = None) -> None:  # noqa: ARG001
        release_started.set()
        await finish_release.wait()

    async def _stream() -> AsyncGenerator[bytes]:
        yield b"\x00" * 64
        await asyncio.Event().wait()

    def _create_task(coro: Any) -> asyncio.Task[Any]:
        tasks.append(task := asyncio.get_running_loop().create_task(coro))
        return task

    run.stop = _stop  # type: ignore[method-assign]
    run.stream = _stream  # type: ignore[method-assign]
    first_chunk = asyncio.Event()

    async def _consume() -> None:
        async for _chunk in backend.stream_spotify_uri(TRACK_A):
            first_chunk.set()

    with (
        patch.object(backend, "_acquire_run", AsyncMock(return_value=run)),
        patch.object(backend.mass, "create_task", side_effect=_create_task),
    ):
        consumer = asyncio.create_task(_consume())
        await first_chunk.wait()
        consumer.cancel()
        await release_started.wait()
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        # released only once its release is through, never by the cancel itself
        assert backend._run is run
        finish_release.set()
        await asyncio.gather(*tasks)
    assert backend._run is None


@pytest.mark.usefixtures("virtual_clock")
async def test_the_account_stays_music_assistants_between_two_items(tmp_path: Path) -> None:
    """No run is up between two items of a queue, yet nobody else took the account."""
    backend = _streamable_backend(tmp_path)
    assert not _holds_account(backend)
    run = _live_run(tmp_path, backend=backend)
    run.stop = AsyncMock()  # type: ignore[method-assign]
    backend._run = run
    assert _holds_account(backend)
    await backend.discard_run(run)
    assert _current_run(backend) is None
    assert _holds_account(backend)


@pytest.mark.parametrize("why", ["lost_account", "never_played", "grace_over"])
async def test_the_account_is_not_held_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Only a run that played, moments ago, on an account nobody took says where it plays."""
    if why == "grace_over":
        monkeypatch.setattr(soloist_backend, "_ACCOUNT_HELD_GRACE_S", 0.0)
    backend = _streamable_backend(tmp_path)
    run = _live_run(tmp_path, backend=backend)
    # a teardown releases whatever waits on the run, its start included
    run.stop = AsyncMock(side_effect=run._release_waiters)  # type: ignore[method-assign]
    if why == "lost_account":
        run.lost_account = True
    elif why == "never_played":
        _not_started(run)
    backend._run = run
    await backend.discard_run(run)
    assert not backend.holds_account


class _FakeEngine:
    """Stands in for the engine's process, WebSocket client and capture sink at a run's start."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *reports: SoloistEvent) -> None:
        """
        Replace what a run spawns and connects to.

        :param monkeypatch: Patches the backend module.
        :param reports: What the engine reports once it has signed in.
        """
        self.order: list[str] = []
        self.handlers: list[Callable[[SoloistEvent], Any]] = []
        self.client = client = AsyncMock()
        client.connected = True
        client.wait_until_ready = AsyncMock(return_value=True)
        client.listen_events = self._listen
        client.seek.side_effect = self._seek
        self.sink = AsyncMock()
        self.proc = proc = MagicMock(returncode=None, iter_stdout=self._no_output)
        proc.start = AsyncMock(side_effect=lambda: self.order.append("spawn"))
        proc.wait = AsyncMock(side_effect=self._hang)
        proc.close = AsyncMock()
        self.process_class = MagicMock(return_value=proc)
        self._reports = reports
        self.capture = asyncio.StreamReader()
        monkeypatch.setattr(soloist_backend, "SoloistClient", MagicMock(return_value=client))
        monkeypatch.setattr(soloist_backend, "AsyncProcess", self.process_class)
        monkeypatch.setattr(
            soloist_backend, "PipeSink", MagicMock(create=AsyncMock(return_value=self.sink))
        )
        monkeypatch.setattr(soloist_backend, "_open_fifo_reader", self._open_reader)

    async def _open_reader(self, _path: Any) -> tuple[asyncio.StreamReader, None]:
        self.order.append("reader")
        return self.capture, None

    async def _listen(self, handler: Callable[[SoloistEvent], Any]) -> None:
        self.handlers.append(handler)
        await handler(
            SoloistEvent(
                type="auth_state", data=SoloistAuthState(logged_in=True, is_active=False), raw={}
            )
        )
        for report in self._reports:
            await handler(report)
        await asyncio.Event().wait()

    async def _seek(self, position_ms: int, **_kwargs: Any) -> None:
        self.order.append("seek")
        await self.handlers[0](_playback_event("buffering", position_ms=position_ms))

    async def _hang(self) -> None:
        await asyncio.Event().wait()

    async def _no_output(self) -> AsyncGenerator[str]:
        lines: tuple[str, ...] = ()
        for line in lines:
            yield line


@pytest.mark.usefixtures("virtual_clock")
async def test_a_run_starts_with_its_sink_running_and_its_capture_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine only starts playing once its audio is taken, so the sink is never held."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, TRACK_A, 0, _streamdetails_for(uri=TRACK_A))
    # the engine loads its item, and only plays it once the sink asks for audio
    engine = _FakeEngine(monkeypatch, _playback_event("buffering", uri=TRACK_A, position_ms=0))
    try:
        async with asyncio.timeout(5):
            await run.start()
        assert run.played
        # the capture has a reader before the engine can render anything
        assert engine.order == ["reader", "spawn"]
        args = engine.process_class.call_args.args[0]
        assert args[args.index("--single-track") + 1] == TRACK_A
        engine.sink.set_volume.assert_awaited_once_with(100)
        engine.sink.suspend.assert_not_called()
        engine.client.seek.assert_not_called()
        # the engine is told nothing: it plays its one item by itself
        engine.client.play.assert_not_called()
        engine.client.wait_until_ready.assert_awaited_once()
    finally:
        await run.stop()
    engine.sink.unload.assert_awaited_once()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_run_starting_from_a_position_seeks_before_any_audio_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume starts a new run on the item, which then seeks its engine."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, TRACK_A, 30_000, _streamdetails_for(uri=TRACK_A))
    engine = _FakeEngine(monkeypatch, _playback_event("buffering", uri=TRACK_A, position_ms=0))
    try:
        # what the engine renders from the start of the item is not the stream's
        assert run._seeking
        async with asyncio.timeout(5):
            await run.start()
        engine.client.seek.assert_awaited_once_with(30_000)
        engine.sink.suspend.assert_awaited_once()
        engine.sink.resume.assert_awaited_once()
        assert not run._seeking
    finally:
        await run.stop()


async def _start_with_audio(run: _SingleTrackRun, engine: _FakeEngine, audio: bytes) -> bytes:
    """Start the run, its engine rendering the audio on its own; return what is cushioned."""
    start = asyncio.create_task(run.start())
    try:
        async with asyncio.timeout(5):
            await run._started.wait()
            engine.capture.feed_data(audio)
            await start
            await asyncio.sleep(0.05)
    finally:
        start.cancel()
    return _cushioned(run)


@pytest.mark.parametrize("media_type", [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK])
@pytest.mark.parametrize(
    "reports",
    [
        [_playback_event("playing", uri=EPISODE, position_ms=226_000)],
        # the engine reports 0 while it loads an item it then plays from further in
        [
            _playback_event("buffering", uri=EPISODE, position_ms=0),
            _playback_event("playing", uri=EPISODE, position_ms=226_000),
        ],
        # it never tells where it plays
        [_track_event(EPISODE)],
        [_playback_event("buffering", uri=EPISODE, position_ms=0)],
    ],
    ids=["resume point", "loading at 0 first", "no position", "loading only"],
)
async def test_an_episode_the_engine_resumes_is_taken_back_to_its_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reports: list[SoloistEvent],
    media_type: MediaType,
) -> None:
    """Spotify's own resume point does not decide where an episode or chapter starts."""
    monkeypatch.setattr(soloist_backend, "_START_POSITION_TIMEOUT_S", 0.3)
    backend = _streamable_backend(tmp_path)
    details = _streamdetails_for(uri=EPISODE, media_type=media_type)
    run = _SingleTrackRun(backend, EPISODE, 0, details)
    engine = _FakeEngine(monkeypatch, *reports)
    try:
        assert await _start_with_audio(run, engine, _audio(0.1)) == b""
        engine.client.seek.assert_awaited_once_with(0)
        assert not run._seeking
        engine.capture.feed_data(_audio(0.1, 2))
        await asyncio.sleep(0.05)
        assert _cushioned(run) == _audio(0.1, 2)
    finally:
        await run.stop()


async def test_an_episode_that_ignored_the_seek_while_loading_is_taken_back_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report of 0 while the engine still loads does not prove that it took the seek."""
    monkeypatch.setattr(soloist_backend, "_START_POSITION_TIMEOUT_S", 0.3)
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, EPISODE, 0, _streamdetails_for(uri=EPISODE))
    engine = _FakeEngine(monkeypatch, _playback_event("buffering", uri=EPISODE, position_ms=0))

    async def _resume_after_loading(**_kwargs: Any) -> None:
        if engine.client.seek.await_count == 1:
            engine.capture.feed_data(_audio(0.1))
            await asyncio.sleep(0.05)
            await engine.handlers[0](_playback_event("playing", uri=EPISODE, position_ms=226_000))

    engine.sink.resume.side_effect = _resume_after_loading
    try:
        async with asyncio.timeout(5):
            await run.start()
        assert engine.client.seek.await_args_list == [call(0), call(0)]
        engine.capture.feed_data(_audio(0.1, 2))
        await asyncio.sleep(0.05)
        assert _cushioned(run) == _audio(0.1, 2)
    finally:
        await run.stop()


async def test_an_episode_starting_at_its_beginning_keeps_its_first_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An episode without a resume point needs no seek and loses nothing to the check."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, EPISODE, 0, _streamdetails_for(uri=EPISODE))
    engine = _FakeEngine(monkeypatch, _playback_event("buffering", uri=EPISODE, position_ms=0))
    start = asyncio.create_task(run.start())
    try:
        async with asyncio.timeout(5):
            await run._started.wait()
            engine.capture.feed_data(_audio(0.1))
            await asyncio.sleep(0.1)
            # not decided before the engine plays
            assert not start.done()
            await engine.handlers[0](_playback_event("playing", uri=EPISODE, position_ms=40))
            await start
        engine.client.seek.assert_not_called()
        engine.sink.suspend.assert_not_called()
        assert _cushioned(run) == _audio(0.1)
    finally:
        start.cancel()
        await run.stop()


async def test_an_episode_resumed_by_music_assistant_seeks_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A requested position wins over the one Spotify holds."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, EPISODE, 30_000, _streamdetails_for(uri=EPISODE))
    engine = _FakeEngine(monkeypatch, _playback_event("playing", uri=EPISODE, position_ms=226_000))
    try:
        assert await _start_with_audio(run, engine, _audio(0.1)) == b""
        engine.client.seek.assert_awaited_once_with(30_000)
    finally:
        await run.stop()


async def test_a_track_is_not_checked_for_a_resume_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only episodes have one, and a track should start without delay."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, TRACK_A, 0, _streamdetails_for(uri=TRACK_A))
    engine = _FakeEngine(monkeypatch, _playback_event("playing", uri=TRACK_A, position_ms=5000))
    try:
        assert await _start_with_audio(run, engine, _audio(0.1)) == _audio(0.1)
        engine.client.seek.assert_not_called()
    finally:
        await run.stop()


async def test_an_episode_whose_engine_ends_during_the_check_is_left_to_its_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused episode is reported as refused, not as a failed seek."""
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, EPISODE, 0, _streamdetails_for(uri=EPISODE))
    engine = _FakeEngine(
        monkeypatch,
        _playback_event("buffering", uri=EPISODE, position_ms=0),
        _playback_event("idle", uri=EPISODE),
    )
    try:
        async with asyncio.timeout(3):
            await run.start()
        engine.client.seek.assert_not_called()
    finally:
        await run.stop()


@pytest.mark.usefixtures("virtual_clock")
async def test_a_seek_is_sent_again_until_the_engine_confirms_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine drops a seek that arrives while it is still loading the track."""
    monkeypatch.setattr(soloist_backend, "_SEEK_RETRY_INTERVAL_S", 0.01)
    run = _live_run(tmp_path)
    attempts: list[int] = []

    def _land_on_the_second(position_ms: int, **_: Any) -> None:
        attempts.append(position_ms)
        if len(attempts) == 2:
            run._observe_position(position_ms)

    _client(run).seek.side_effect = _land_on_the_second
    await run._seek(_client(run), 30_000)
    assert attempts == [30_000, 30_000]


async def test_a_seek_the_engine_cannot_take_fails_as_an_audio_error(tmp_path: Path) -> None:
    """A connection lost during a seek is a failure of the item, like any other."""
    run = _live_run(tmp_path)
    _client(run).seek.side_effect = SoloistError("websocket connection closed")
    with pytest.raises(AudioError, match="did not seek"):
        await run._seek(_client(run), 30_000)


@pytest.mark.usefixtures("virtual_clock")
async def test_the_drain_waits_for_a_capture_busy_elsewhere(tmp_path: Path) -> None:
    """Audio read but not yet taken by a capture blocked on a cushion is not yet drained."""
    run = _live_run(tmp_path)
    run._read_waiting = False
    drain = asyncio.ensure_future(run._drain())
    await asyncio.sleep(0.15)
    assert not drain.done()
    run._read_waiting = True
    await asyncio.wait_for(drain, 1)


_real_sleep = asyncio.sleep
_CHUNK_S = _READ_CHUNK_SIZE / _BYTES_PER_SECOND


class _VirtualFifo:
    """
    A capture FIFO on a virtual clock that only moves while the capture waits.

    The pipe sink renders on demand, so a read returns a full chunk at once unless
    the engine delivers slower than that; the consumer takes the audio as it comes.
    """

    def __init__(
        self,
        run: _SingleTrackRun,
        monkeypatch: pytest.MonkeyPatch,
        rate: float | None = None,
    ) -> None:
        """
        Have the run's capture read this FIFO and pace itself on its clock.

        :param run: The run whose capture reads the FIFO.
        :param monkeypatch: Patches the event loop's clock and the pacing sleep.
        :param rate: How fast the engine delivers, relative to realtime; None renders on demand.
        """
        self.run = run
        self.rate = rate
        self.now = 0.0
        # when the capture got to read again after a stalled loop or a held cushion
        self.resumed_at = 0.0
        self.reads: list[tuple[float, int]] = []
        self.sleeps: list[float] = []
        self._until = 0.0
        self._total = 0
        self._stall: tuple[float, float] | None = None
        self._hold: tuple[float, float] | None = None
        self._release: asyncio.Future[None] | None = None
        self._padding_until = 0.0
        run._reader = cast("asyncio.StreamReader", self)
        monkeypatch.setattr(asyncio.get_running_loop(), "time", self.time)
        monkeypatch.setattr(
            "music_assistant.providers.spotify.backends.soloist.asyncio.sleep", self.sleep
        )

    def pad_until(self, at: float) -> None:
        """Have the sink render only padding until the given time, as while the engine loads."""
        self._padding_until = at

    def stall_loop(self, at: float, seconds: float) -> None:
        """Stall the event loop once the given time is reached, with audio waiting in the FIFO."""
        self._stall = (at, seconds)

    def hold_cushion(self, at: float, seconds: float) -> None:
        """Have the consumer stop taking audio for a while once the given time is reached."""
        self._hold = (at, seconds)

    async def read_until(self, until: float) -> None:
        """Run the capture until the virtual clock reaches the given time."""
        self._until = until
        await self.run._read_capture()
        if self._release is not None:
            await self._release

    def read_s(self, start: float, end: float) -> float:
        """Return the seconds of audio the capture read from the given start until its end."""
        read = sum(size for at, size in self.reads if start <= at < end)
        return read / _BYTES_PER_SECOND

    def time(self) -> float:
        """Return the virtual time."""
        return self.now

    async def sleep(self, delay: float) -> None:
        """Move the virtual clock on instead of waiting."""
        self.sleeps.append(delay)
        self.now += delay
        await _real_sleep(0)

    async def read(self, size: int) -> bytes:
        """Return a chunk once the engine delivered it; no read ever waits out a read slice."""
        if self.now >= self._until:
            self.run._stopped = True
        if self.rate is not None:
            self.now = max(self.now, (self._total + size) / (_BYTES_PER_SECOND * self.rate))
        if self._stall is not None and self.now >= self._stall[0]:
            self.now += self._stall[1]
            self.resumed_at = self.now
            self._stall = None
        chunks = self.run._delivery.chunks
        if self._hold is not None and self.now >= self._hold[0]:
            # this chunk finds the cushion full and waits for room
            while not chunks.full():
                chunks.put_nowait(b"\x01")
            self._release = asyncio.ensure_future(self._take_audio_after(self._hold[1]))
            self._hold = None
        else:
            while not chunks.empty():
                chunks.get_nowait()
        self._total += size
        self.reads.append((self.now, size))
        return (b"\x00" if self.now < self._padding_until else b"\x01") * size

    async def _take_audio_after(self, seconds: float) -> None:
        """Make room in the cushion again once the capture has waited the given time on it."""
        # first runs when the capture waits on the full cushion: nothing yields before that
        self.now += seconds
        self.resumed_at = self.now
        chunks = self.run._delivery.chunks
        while not chunks.empty():
            chunks.get_nowait()


async def test_the_capture_reads_its_burst_and_then_its_pace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipe sink rendering on demand is read at the pace, apart from the initial burst."""
    run = _live_run(tmp_path)
    fifo = _VirtualFifo(run, monkeypatch)
    await fifo.read_until(10.0)
    assert fifo.read_s(0.0, 10.0) == pytest.approx(
        (_PACE_BURST_S + 10.0) * _PACE_RATE, abs=_CHUNK_S
    )
    assert fifo.read_s(5.0, 10.0) == pytest.approx(5.0 * _PACE_RATE, abs=_CHUNK_S)


async def test_a_capture_behind_its_pace_never_waits_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An engine delivering below the pace is read as fast as it delivers, however long it plays."""
    run = _live_run(tmp_path)
    fifo = _VirtualFifo(run, monkeypatch, rate=1.08)
    # long enough for the time it falls behind the pace to outgrow the burst
    await fifo.read_until(120.0)
    assert not fifo.sleeps
    assert fifo.read_s(0.0, 120.0) == pytest.approx(120.0 * 1.08, abs=_CHUNK_S)


@pytest.mark.parametrize("gap", ["stalled_loop", "full_cushion"])
async def test_time_the_capture_could_not_read_is_not_made_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: str
) -> None:
    """Catching up would be an unpaced burst, which PulseAudio fills with silence."""
    run = _live_run(tmp_path)
    fifo = _VirtualFifo(run, monkeypatch)
    if gap == "stalled_loop":
        fifo.stall_loop(at=2.0, seconds=5.0)
    else:
        fifo.hold_cushion(at=2.0, seconds=5.0)
    await fifo.read_until(10.0)
    if gap == "full_cushion":
        # the capture really waited on the full cushion
        _sink(run).suspend.assert_awaited_once()
    assert fifo.resumed_at == pytest.approx(7.0, abs=_CHUNK_S)
    # the burst and the pace, as from a fresh start
    assert fifo.read_s(fifo.resumed_at, fifo.resumed_at + 1.0) == pytest.approx(
        (_PACE_BURST_S + 1.0) * _PACE_RATE, abs=2 * _CHUNK_S
    )


@pytest.mark.parametrize("dropped_as", ["padding", "not_started"])
async def test_what_is_dropped_leaves_the_burst_of_a_start_to_the_audio_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dropped_as: str
) -> None:
    """What nobody gets is read at the pace, and the item's audio then gets the burst."""
    run = _live_run(tmp_path)
    if dropped_as == "padding":
        await run._handle_event(_playback_event("buffering", uri=TRACK_A))
    else:
        _not_started(run)
    fifo = _VirtualFifo(run, monkeypatch)
    fifo.pad_until(2.0)
    reading = asyncio.ensure_future(fifo.read_until(3.0))
    while fifo.now < 2.0:
        await _real_sleep(0)
    run._started.set()
    await reading
    assert fifo.read_s(0.0, 2.0) == pytest.approx(2.0 * _PACE_RATE, abs=_CHUNK_S)
    assert fifo.read_s(2.0, 3.0) == pytest.approx(
        (_PACE_BURST_S + 1.0) * _PACE_RATE, abs=2 * _CHUNK_S
    )


class _ReleaseEngine(_FakeEngine):
    """Stands in for the ordinary engine run that releases the account."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, backend: SoloistBackend) -> None:
        """
        Replace what the release spawns, and let the backend's tasks run.

        :param monkeypatch: Patches the backend module and the provider.
        :param backend: The backend whose account is released.
        """
        super().__init__(monkeypatch)
        self.active = False
        self.idle = AsyncMock(return_value=True)
        monkeypatch.setattr(backend.provider, "account_is_idle", self.idle, raising=False)
        monkeypatch.setattr(backend.mass, "create_task", MagicMock(side_effect=asyncio.create_task))
        self.proc.__aenter__.side_effect = lambda: self.order.append("spawn")
        self.proc.__aexit__.side_effect = lambda *_: self.order.append("closed")
        for command in ("activate", "pause", "deactivate"):
            getattr(self.client, command).side_effect = partial(self._command, command)
        self.client.get_auth_state.side_effect = self._report_auth_state

    def _command(self, command: str, **_kwargs: Any) -> None:
        self.order.append(command)
        self.active = command != "deactivate"

    async def _report_auth_state(self) -> None:
        state = SoloistAuthState(logged_in=True, is_active=self.active)
        await self.handlers[-1](SoloistEvent(type="auth_state", data=state, raw={}))


async def _end_a_run(tmp_path: Path, backend: SoloistBackend) -> _SingleTrackRun:
    """End the backend's current run after it played, and return it."""
    run = _make_run(tmp_path, backend=backend)
    run._started_at = 0.0
    run.stop = AsyncMock()  # type: ignore[method-assign]
    backend._run = run
    await backend.discard_run(run)
    return run


@pytest.mark.usefixtures("virtual_clock")
async def test_the_account_is_released_after_the_last_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary engine run takes the account over and lets it go, playing nothing."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    await _end_a_run(tmp_path, backend)

    await asyncio.sleep(4)
    # another item of the queue may still follow
    assert engine.order == []
    await asyncio.sleep(20)
    assert engine.order == ["spawn", "activate", "pause", "deactivate", "closed"]
    assert "--single-track" not in engine.process_class.call_args.args[0]
    # nothing the engine prints may reach the log: it can hold the API key
    assert engine.process_class.call_args.kwargs["stdout"] == asyncio.subprocess.DEVNULL
    engine.client.play.assert_not_called()
    engine.sink.unload.assert_awaited_once()


@pytest.mark.usefixtures("virtual_clock")
async def test_an_account_in_use_is_not_taken_over_to_release_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release must never take the music from a phone that plays meanwhile."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    engine.idle.return_value = False
    await _end_a_run(tmp_path, backend)

    await asyncio.sleep(30)
    assert engine.order == ["spawn", "closed"]
    engine.sink.unload.assert_awaited_once()


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize("why", ["lost_account", "never_played"])
async def test_no_release_follows_a_run_that_left_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Playing on another device clears the account, and a run that never played left it alone."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    run = _make_run(tmp_path, backend=backend)
    run.stop = AsyncMock()  # type: ignore[method-assign]
    if why == "lost_account":
        run._started_at = 0.0
        run.lost_account = True
    backend._run = run
    await backend.discard_run(run)

    await asyncio.sleep(30)
    assert engine.order == []


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize(("after_s", "released"), [(2, []), (6, ["spawn", "activate", "closed"])])
async def test_a_new_run_ends_the_release_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_s: float, released: list[str]
) -> None:
    """The next item may only start once the data directory is free, and stays undisturbed."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    ended = await _end_a_run(tmp_path, backend)
    await asyncio.sleep(after_s)

    ensure_fresh, _ = _fresh_runs()
    start = AsyncMock(side_effect=lambda: engine.order.append("next run"))
    with ensure_fresh, patch.object(_SingleTrackRun, "start", start):
        run = await backend._acquire_run(
            TRACK_B, 0, _streamdetails_for(uri=TRACK_B), continuation=False
        )
    # a failed run is torn down twice, the second time possibly this late
    await backend.discard_run(ended)
    await asyncio.sleep(30)
    assert engine.order == [*released, "next run"]
    assert _current_run(backend) is run


@pytest.mark.usefixtures("virtual_clock")
async def test_a_run_that_fails_to_start_does_not_cost_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A last item that Spotify refuses leaves the account as the item before it did."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    await _end_a_run(tmp_path, backend)

    ensure_fresh, _ = _fresh_runs()
    start = AsyncMock(side_effect=AudioError("refused"))
    with ensure_fresh, patch.object(_SingleTrackRun, "start", start), pytest.raises(AudioError):
        await backend._acquire_run(TRACK_B, 0, _streamdetails_for(uri=TRACK_B), continuation=False)
    await asyncio.sleep(30)
    assert engine.order == ["spawn", "activate", "pause", "deactivate", "closed"]


@pytest.mark.usefixtures("virtual_clock")
async def test_unloading_ends_the_release_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release's engine plays into the capture server, which goes with the provider."""
    backend = _streamable_backend(tmp_path)
    engine = _ReleaseEngine(monkeypatch, backend)
    server = MagicMock()
    server.release = AsyncMock(side_effect=lambda: engine.order.append("server released"))
    backend._server = server
    await _end_a_run(tmp_path, backend)
    await asyncio.sleep(6)
    await backend.unload()

    await asyncio.sleep(30)
    assert engine.order == ["spawn", "activate", "closed", "server released"]


def _install_build(monkeypatch: pytest.MonkeyPatch, version: str = "1.2.3") -> MagicMock:
    """Replace the shared binary manager with one that reports the given installed build."""
    manager = MagicMock()
    manager.diagnostics = MagicMock(return_value={"installed": True, "version": version})
    manager.ensure_fresh = AsyncMock(return_value=Path("/nonexistent/soloist"))
    monkeypatch.setattr(soloist_backend, "SoloistBinaryManager", MagicMock(return_value=manager))
    return manager


def _run_that_got_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    *,
    waited: float = 30.0,
    exit_code: int | None = None,
    backend: SoloistBackend | None = None,
) -> _SingleTrackRun:
    """
    Return a run spawned `waited` seconds ago that reached the given startup stage.

    The loop's clock holds still until the run is stopped, so it ends `waited` after its spawn.

    :param monkeypatch: Holds the event loop's clock.
    :param stage: The last stage reached: spawned, endpoint, signed_in, started or audio.
    """
    run = _make_run(tmp_path, backend=backend)
    run.logger = MagicMock()
    hold_loop_clock(monkeypatch, until=lambda: run._stopped)
    spawned = asyncio.get_running_loop().time() - waited
    run._spawned_at = spawned
    stages = ["spawned", "endpoint", "signed_in", "started", "audio"]
    reached = stages.index(stage)
    if reached >= 1:
        run._endpoint_at = spawned + 0.05
    if reached >= 2:
        run._login_at = spawned + 0.4
    if reached >= 3:
        run._started_at = spawned + 0.6
        run._engine_status = "buffering"
    if reached >= 4:
        run._first_audio_at = spawned + 0.7
        run._engine_status = "playing"
    if exit_code is not None:
        run._proc = MagicMock(returncode=exit_code)
        run._engine_exited = True
    return run


def _no_audio_warnings(run: _SingleTrackRun) -> list[str]:
    """Return the warnings the run logged about ending without audio, formatted."""
    logger = cast("MagicMock", run.logger)
    return [
        call.args[0] % call.args[1:]
        for call in logger.warning.call_args_list
        if "gave no audio" in call.args[0]
    ]


@pytest.mark.parametrize(
    ("stage", "exit_code", "progress"),
    [
        ("spawned", None, "no response from the engine within 30.0 s"),
        ("spawned", 1, "exited right after starting (exit code 1)"),
        ("endpoint", None, "did not sign in to Spotify within 30.0 s"),
        ("endpoint", 1, "exited before it signed in to Spotify (exit code 1)"),
        ("signed_in", None, "signed in but did not start the track within 30.0 s"),
        ("signed_in", 1, "signed in but exited before it started the track (exit code 1)"),
        (
            "started",
            None,
            "started the track but delivered no audio within 30.0 s (engine status: buffering)",
        ),
        ("started", 1, "started the track but exited before any audio (exit code 1)"),
    ],
)
async def test_a_run_ending_without_audio_warns_how_far_it_got(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    exit_code: int | None,
    progress: str,
) -> None:
    """The queue gives up with a plain timeout; the run's own warning says where it stuck."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, stage, exit_code=exit_code)
    await run.stop()
    assert _no_audio_warnings(run) == [
        f"Spotify Soloist gave no audio for {TRACK_A}: {progress} (Soloist build 1.2.3)"
    ]


async def test_the_warning_names_the_known_engine_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's own known lines are named, never the lines themselves."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "endpoint", waited=1.0)
    _swallow_tasks(run)
    await run._log_output(
        _daemon_saying(
            "restoring session",
            'waiting for login - connect to "Music Assistant" from your Spotify app',
            "login failed: make sure --api-key is valid",
        )
    )
    await run.stop()
    assert _no_audio_warnings(run) == [
        f"Spotify Soloist gave no audio for {TRACK_A}: did not sign in to Spotify within 1.0 s "
        '(engine reported "waiting for login", "login failed"; Soloist build 1.2.3)'
    ]


async def test_a_start_that_failed_early_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure is reported however soon it came."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "spawned", waited=0.5, exit_code=1)
    await run.stop(start_error=AudioError("Spotify stopped right after it started (exit code 1)"))
    assert len(_no_audio_warnings(run)) == 1
    assert run.backend._finished_runs[-1]["error"] == (
        "Spotify stopped right after it started (exit code 1)"
    )


@pytest.mark.parametrize("returncode", [0, 1, None])
async def test_an_item_that_ended_without_audio_soon_after_its_start_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int | None
) -> None:
    """A refused item, or an engine that died or gave up on it, failed however soon it ended."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "started", waited=1.0)
    _end_with(run, b"", returncode=returncode)
    with pytest.raises(AudioError) as raised:
        await _collect(run)
    await run.stop()
    assert len(_no_audio_warnings(run)) == 1
    assert run.backend._finished_runs[-1]["outcome"] == "failed"
    assert run.backend._finished_runs[-1]["error"] == str(raised.value)


@pytest.mark.parametrize("start_error", [None, asyncio.CancelledError()])
async def test_a_run_stopped_soon_after_its_spawn_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_error: BaseException | None
) -> None:
    """A skip or a stop right after the spawn is no failure, also when it cut the start short."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "signed_in", waited=1.0)
    await run.stop(start_error=start_error)
    assert _no_audio_warnings(run) == []
    assert run.backend._finished_runs[-1]["outcome"] == "stopped early"


async def test_a_run_that_played_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audio arrived: whatever ended the run afterwards is not a failed start."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "audio", waited=200.0, exit_code=0)
    await run.stop()
    assert _no_audio_warnings(run) == []
    assert run.backend._finished_runs[-1]["outcome"] == "played"


async def test_the_first_audio_is_recorded_when_it_arrives(tmp_path: Path) -> None:
    """The first delivered audio marks the run as played."""
    run = _live_run(tmp_path)
    await _capture(run, _audio(0.1))
    assert run._first_audio_at is not None


async def test_a_second_teardown_records_the_run_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teardown cut short is finished by a second stop, which reports nothing again."""
    _install_build(monkeypatch)
    run = _run_that_got_to(tmp_path, monkeypatch, "endpoint")
    _sink(run).unload.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await run.stop()
    _sink(run).unload.side_effect = None
    await run.stop()
    assert len(run.backend._finished_runs) == 1


async def test_the_diagnostics_describe_the_last_runs_without_uris_or_engine_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Diagnostics land on public issues: how each run went, never what played or the log."""
    _install_build(monkeypatch)
    backend = _make_backend(tmp_path)
    for _ in range(5):
        await _run_that_got_to(tmp_path, monkeypatch, "audio", exit_code=0, backend=backend).stop()
    run = _run_that_got_to(tmp_path, monkeypatch, "started", backend=backend)
    run._error = "Spotify stopped sending audio"
    _swallow_tasks(run)
    await run._log_output(_daemon_saying("login failed: make sure --api-key is valid"))
    await run.stop()

    diagnostics = await backend.get_diagnostics()

    recent = cast("list[dict[str, Any]]", diagnostics["recent_runs"])
    assert len(recent) == 5
    assert [entry["outcome"] for entry in recent] == ["played"] * 4 + ["failed"]
    last = recent[-1]
    del last["ended_at"]
    assert last == {
        "outcome": "failed",
        "progress": (
            "started the track but delivered no audio within 30.0 s (engine status: buffering)"
        ),
        "seconds_from_spawn": {
            "endpoint": 0.05,
            "signed_in": 0.4,
            "track_started": 0.6,
            "first_audio": None,
            "ended": 30.0,
        },
        "exit_code": None,
        "engine_status": "buffering",
        "engine_messages": ["login failed"],
        "error": "Spotify stopped sending audio",
    }
    assert "spotify:" not in repr(recent)
    assert "api-key" not in repr(recent)


def _engine_exiting_at_start(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, *lines: str
) -> _FakeEngine:
    """Return an engine that exits right at its spawn and never publishes its endpoint."""
    engine = _FakeEngine(monkeypatch)
    engine.proc.returncode = exit_code
    engine.proc.wait = AsyncMock(return_value=exit_code)
    engine.proc.iter_stdout = _daemon_saying(*lines).iter_stdout
    # the endpoint wait polls for its whole budget when nothing is ever published
    engine.client.wait_until_ready = AsyncMock(side_effect=_never_ready)
    return engine


async def _never_ready(*_args: Any) -> bool:
    """Stand in for an endpoint wait whose engine never publishes it."""
    await asyncio.Event().wait()
    return False


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize(
    ("exit_code", "lines", "error"),
    [
        (1, (), r"Spotify stopped right after it started \(exit code 1\)"),
        (1, ("another session is running",), "Another Spotify Soloist session is still running"),
        (10, (), "Spotify Soloist build expired; a replacement was installed"),
    ],
)
async def test_an_engine_exiting_at_its_start_fails_the_start_at_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    lines: tuple[str, ...],
    error: str,
) -> None:
    """Nothing is left to wait for, and the most specific reason is the one reported."""
    manager = _install_build(monkeypatch)
    backend = _streamable_backend(tmp_path)
    run = _SingleTrackRun(backend, TRACK_A, 0, _streamdetails_for(uri=TRACK_A))
    _engine_exiting_at_start(monkeypatch, exit_code, *lines)
    try:
        with pytest.raises(AudioError, match=error):
            async with asyncio.timeout(5):
                await run.start()
    finally:
        await run.stop()
    if exit_code == 10:
        manager.ensure_fresh.assert_awaited_once_with(False, force=True)
    else:
        manager.ensure_fresh.assert_not_called()


@pytest.mark.usefixtures("virtual_clock")
async def test_an_engine_without_a_stored_login_sends_the_user_back_through_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine erased a refused login: the per-user folder it left does not count as a pairing."""
    _install_build(monkeypatch)
    backend = _streamable_backend(tmp_path)
    (backend._data_dir / "settings" / "Users" / "alice-user").mkdir(parents=True)
    backend.provider.unload_with_error = MagicMock()  # type: ignore[method-assign]
    run = _SingleTrackRun(backend, TRACK_A, 0, _streamdetails_for(uri=TRACK_A))
    _swallow_tasks(run)
    _engine_exiting_at_start(
        monkeypatch, 1, "--single-track requires stored credentials — run with --pair first"
    )
    try:
        with pytest.raises(LoginFailed) as err:
            async with asyncio.timeout(5):
                await run.start()
    finally:
        await run.stop()
    assert err.value.translation_key == "soloist_pairing_required"
    backend.provider.unload_with_error.assert_called_once()
    # setup then pairs again instead of offering to keep a pairing that is gone
    assert backend._has_stored_session() is False
    assert (backend._data_dir / "settings").is_dir()


@pytest.mark.usefixtures("virtual_clock")
async def test_an_expired_build_is_named_in_the_warning_not_its_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warning names the build that failed, not the one installed in its place."""
    manager = _install_build(monkeypatch, version="1.2.3")

    async def _install_replacement(*_args: Any, **_kwargs: Any) -> Path:
        manager.diagnostics.return_value = {"installed": True, "version": "1.2.4"}
        return Path("/nonexistent/soloist")

    manager.ensure_fresh.side_effect = _install_replacement
    run = _SingleTrackRun(
        _streamable_backend(tmp_path), TRACK_A, 0, _streamdetails_for(uri=TRACK_A)
    )
    run.logger = MagicMock()
    _engine_exiting_at_start(monkeypatch, 10)
    with pytest.raises(AudioError, match="build expired") as raised:
        async with asyncio.timeout(5):
            await run.start()
    await run.stop(start_error=raised.value)
    assert _no_audio_warnings(run) == [
        f"Spotify Soloist gave no audio for {TRACK_A}: "
        "exited right after starting (exit code 10) (Soloist build 1.2.3)"
    ]
