"""Tests for live fingerprint recognition."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ContentType, MediaType, ProviderFeature
from music_assistant_models.errors import InvalidConfigValueError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.models.media_capabilities import AudioSourceMixin
from music_assistant.providers.dejavu_fingerprint_recognize import (
    CAPTURE_LENGTHS,
    FingerprintRecognizer,
    _parse_metadata,
)
from music_assistant.providers.dejavu_fingerprint_recognize.extract import extract


def _capture_extractor(captures: list[bytes]) -> Callable[..., Awaitable[dict[str, Any]]]:
    async def extract_capture(_function: Any, pcm: bytes, *_args: Any) -> dict[str, Any]:
        captures.append(pcm)
        return {
            "version": 1,
            "sample_count": len(pcm) // 16000 * 44100,
            "fingerprints": [("a" * 20, 0)],
        }

    return extract_capture


def _provider(
    url: str, match_interval: int = 60, short_captures: bool = False
) -> FingerprintRecognizer:
    mass = MagicMock()
    mass.create_task = asyncio.create_task
    mass.config.get_raw_core_config_value.return_value = False
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    manifest = MagicMock(domain="dejavu_fingerprint_recognize")
    config = MagicMock(instance_id="recognizer")
    values = {
        "server_url": url,
        "api_key": "test-key",
        "application_key": "test-app-key",
        "sources": ["input|source"],
        "match_interval": match_interval,
        "experimental_short_captures": short_captures,
        "log_level": "GLOBAL",
    }
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    mass.config.get.return_value = {
        "server_url": url,
        "api_key": "test-key",
        "application_key": "test-app-key",
    }
    mass.config.decrypt_string.side_effect = lambda value: value
    return FingerprintRecognizer(mass, manifest, config)


async def _short_server(handler: Callable[[web.Request], Awaitable[web.Response]]) -> TestServer:
    async def capabilities(_request: web.Request) -> web.Response:
        return web.json_response({"recognition_landmarks_version": 2})

    app = web.Application()
    app.router.add_get("/api/v1/dejavu/recognize/capabilities", capabilities)
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", handler)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_short_captures_are_cumulative_even_when_request_is_delayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the original capture and timestamp while PCM arrives during a request."""
    received = asyncio.Event()
    release = asyncio.Event()
    captures: list[bytes] = []
    requests: list[tuple[int, int]] = []
    clock = [100.0]

    async def recognize(request: web.Request) -> web.Response:
        payload = await request.json()
        requests.append((payload["version"], payload["sample_count"]))
        if len(requests) == 1:
            received.set()
            await release.wait()
            return web.json_response({"status": "no_match", "match": None})
        return web.json_response(
            {
                "status": "matched",
                "match": {
                    "offset_seconds": 30,
                    "metadata": {"title": "Song", "artists": ["Artist"], "duration": 240},
                },
            }
        )

    server = await _short_server(recognize)
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
    chunks = [bytes([index, 0]) * 8000 for index in range(1, 6)]
    reports = MagicMock(return_value=True)

    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", _capture_extractor(captures))
            monkeypatch.setattr(provider, "report_stream_metadata", reports)
            monkeypatch.setattr(
                "music_assistant.providers.dejavu_fingerprint_recognize.time.time",
                lambda: clock[0],
            )
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            clock[0] = 101.0
            await provider.process_pcm_chunk("session", chunks[0])
            await received.wait()
            for index in range(1, 4):
                clock[0] += 1
                await provider.process_pcm_chunk("session", chunks[index])
            release.set()
            assert session.task is not None
            await session.task
            provider._next_request = 0
            clock[0] += 1
            await provider.process_pcm_chunk("session", chunks[4])
            assert session.task is not None
            await session.task
            assert requests == [(2, 44100), (2, 88200)]
            assert captures == [chunks[0], b"".join(chunks[:2])]
            metadata = reports.call_args.args[1]
            assert metadata.elapsed_time == 32
            assert metadata.elapsed_time_last_updated == 102.0
            await provider.cancel("session")
    finally:
        release.set()
        await server.close()


async def test_short_capture_sequence_extends_the_same_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Try 1, 2, 3, 5, 10 and 15 seconds from one common start."""
    captures: list[bytes] = []
    requests: list[tuple[int, int]] = []

    async def recognize(request: web.Request) -> web.Response:
        payload = await request.json()
        requests.append((payload["version"], payload["sample_count"]))
        return web.json_response({"status": "no_match", "match": None})

    server = await _short_server(recognize)
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
    chunks = [bytes([index, 0]) * 8000 for index in range(1, 16)]

    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", _capture_extractor(captures))
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            previous = None
            for chunk in chunks:
                provider._next_request = 0
                await provider.process_pcm_chunk("session", chunk)
                if session.task is not None and session.task is not previous:
                    previous = session.task
                    await session.task
            assert requests == [(2, seconds * 44100) for seconds in (1, 2, 3, 5, 10, 15)]
            assert captures == [b"".join(chunks[:seconds]) for seconds in (1, 2, 3, 5, 10, 15)]
            await provider.cancel("session")
    finally:
        await server.close()


async def test_short_capture_sequence_survives_audio_arriving_during_a_slow_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the original capture when more than 15 seconds arrive during a request."""
    received = asyncio.Event()
    release = asyncio.Event()
    captures: list[bytes] = []

    async def recognize(_request: web.Request) -> web.Response:
        if not received.is_set():
            received.set()
            await release.wait()
        return web.json_response({"status": "no_match", "match": None})

    server = await _short_server(recognize)
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
    chunks = [bytes([index, 0]) * 8000 for index in range(1, 31)]

    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", _capture_extractor(captures))
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            await provider.process_pcm_chunk("session", chunks[0])
            await received.wait()
            for chunk in chunks[1:25]:
                await provider.process_pcm_chunk("session", chunk)
                assert len(session.buffer) <= 15 * 16000
            release.set()
            assert session.task is not None
            await session.task
            for chunk in chunks[25:]:
                provider._next_request = 0
                previous = session.task
                await provider.process_pcm_chunk("session", chunk)
                assert session.task is not None
                assert session.task is not previous
                await session.task
            assert captures == [b"".join(chunks[:seconds]) for seconds in (1, 2, 3, 5, 10, 15)]
            await provider.cancel("session")
    finally:
        release.set()
        await server.close()


@pytest.mark.parametrize("status", [429, 503])
async def test_short_capture_restarts_after_server_backoff(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Respect server backoff and discard a capture that would otherwise become stale."""
    captures: list[bytes] = []
    calls = 0

    async def recognize(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return web.Response(status=status, headers={"Retry-After": "120"})
        return web.json_response({"status": "no_match", "match": None})

    server = await _short_server(recognize)
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
    chunks = [bytes([index, 0]) * 8000 for index in range(1, 7)]
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", _capture_extractor(captures))
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            await provider.process_pcm_chunk("session", chunks[0])
            assert session.task is not None
            await session.task
            assert session.capture_start is None
            assert session.capture_index == 0
            assert not session.buffer
            previous = session.task
            for chunk in chunks[1:5]:
                await provider.process_pcm_chunk("session", chunk)
                assert session.task is previous
            assert calls == 1
            provider._next_request = 0
            await provider.process_pcm_chunk("session", chunks[5])
            assert session.task is not None
            assert session.task is not previous
            await session.task
            assert captures == [chunks[0], chunks[5]]
            await provider.cancel("session")
    finally:
        await server.close()


async def test_empty_short_capture_extends_without_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extend an empty first capture instead of issuing an empty request."""
    captures: list[bytes] = []
    requests: list[dict[str, Any]] = []

    async def recognize(request: web.Request) -> web.Response:
        requests.append(await request.json())
        return web.json_response({"status": "no_match", "match": None})

    async def extract_capture(_function: Any, pcm: bytes, *_args: Any) -> dict[str, Any]:
        captures.append(pcm)
        return {
            "version": 1,
            "sample_count": len(pcm) // 16000 * 44100,
            "fingerprints": [] if len(captures) == 1 else [("a" * 20, 0)],
        }

    server = await _short_server(recognize)
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
    chunks = [bytes([index, 0]) * 8000 for index in (1, 2)]
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", extract_capture)
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            for chunk in chunks:
                await provider.process_pcm_chunk("session", chunk)
                assert session.task is not None
                await session.task
            assert captures == [chunks[0], b"".join(chunks)]
            assert len(requests) == 1
            assert requests[0]["version"] == 2
            assert requests[0]["sample_count"] == 88200
            await provider.cancel("session")
    finally:
        await server.close()


async def test_old_server_keeps_three_second_captures() -> None:
    """An old server without recognition capabilities retains the existing flow."""
    server = TestServer(web.Application())
    await server.start_server()
    provider = _provider(f"http://127.0.0.1:{server.port}", short_captures=True)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            await provider.handle_async_init()
            fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=1)
            assert await provider._start_analysis("session", _stream(), fmt)
            assert not provider._live["session"].short_capture
            await provider.cancel("session")
    finally:
        await server.close()


def _stream(item_id: str = "source") -> StreamDetails:
    return StreamDetails(
        provider="input",
        item_id=item_id,
        audio_format=AudioFormat(),
        media_type=MediaType.AUDIO_SOURCE,
        stream_metadata=StreamMetadata(title="Turntable"),
    )


@pytest.mark.parametrize("seconds", [1, 2, 3, 5])
def test_extract_normalizes_stereo_capture(seconds: int) -> None:
    """Extract valid relative landmarks after resampling stereo audio."""
    rng = np.random.default_rng(42)
    pcm = rng.integers(-30000, 30000, size=48000 * seconds * 2, dtype=np.int16).tobytes()
    payload = extract(pcm, 48000, 2, "pcm_s16le")
    assert payload["sample_rate"] == 44100
    assert payload["sample_count"] == seconds * 44100
    assert payload["fingerprints"]
    assert min(offset for _, offset in payload["fingerprints"]) >= 0
    assert max(offset for _, offset in payload["fingerprints"]) <= (seconds * 44100 - 4096) // 2048


async def test_artwork_enriches_latest_report_without_blocking_recognition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the latest position when a delayed cover arrives and on subsequent reports."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    mass.config.get_raw_core_config_value.return_value = True
    gate = asyncio.Event()

    async def lookup(**_kwargs: Any) -> tuple[str, None, None]:
        await gate.wait()
        return "https://example.test/cover.jpg", None, None

    mass.metadata.get_image_url_by_name = AsyncMock(side_effect=lookup)
    reports = MagicMock(return_value=True)
    monkeypatch.setattr(provider, "report_stream_metadata", reports)
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    provider._show_metadata("session", session, StreamMetadata(title="Song", artist="Artist"))
    assert reports.call_count == 1
    provider._show_metadata(
        "session",
        session,
        StreamMetadata(title="Song", artist="Artist", elapsed_time=30, duration=240),
    )
    task = session.artwork_task
    assert task is not None
    gate.set()
    await task
    latest = reports.call_args.args[1]
    assert (latest.image_url, latest.elapsed_time, latest.duration) == (
        "https://example.test/cover.jpg",
        30,
        240,
    )
    mass.metadata.get_image_url_by_name.assert_awaited_once()
    provider._show_metadata("session", session, StreamMetadata(title="Song", artist="Artist"))
    assert reports.call_args.args[1].image_url == "https://example.test/cover.jpg"
    await provider.cancel("session")


async def test_outdated_artwork_is_not_shown_after_return_to_same_song(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject a cancelled lookup even if it completes after the same song returns."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    mass.config.get_raw_core_config_value.return_value = True
    started = asyncio.Event()
    old_gate = asyncio.Event()
    new_gate = asyncio.Event()
    calls = 0

    async def lookup(**_kwargs: Any) -> tuple[str, None, None]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            try:
                await old_gate.wait()
            except asyncio.CancelledError:
                await old_gate.wait()
            return "https://example.test/old.jpg", None, None
        await new_gate.wait()
        return "https://example.test/new.jpg", None, None

    mass.metadata.get_image_url_by_name = AsyncMock(side_effect=lookup)
    reports = MagicMock(return_value=True)
    monkeypatch.setattr(provider, "report_stream_metadata", reports)
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    song = StreamMetadata(title="Song", artist="Artist")
    provider._show_metadata("session", session, song)
    await started.wait()
    old_task = session.artwork_task
    assert old_task is not None
    provider._show_metadata("session", session, StreamMetadata(title="Other"))
    provider._show_metadata("session", session, song)
    new_task = session.artwork_task
    assert new_task is not None
    old_gate.set()
    await old_task
    assert reports.call_count == 3
    new_gate.set()
    await new_task
    assert reports.call_args.args[1].image_url == "https://example.test/new.jpg"
    await provider.cancel("session")


@pytest.mark.parametrize("reason", ["disabled", "supplied", "rejected"])
async def test_artwork_lookup_only_runs_for_accepted_reports(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Respect the metadata setting, provided artwork and source ownership."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    mass.config.get_raw_core_config_value.return_value = reason != "disabled"
    mass.metadata.get_image_url_by_name = AsyncMock()
    monkeypatch.setattr(
        provider, "report_stream_metadata", MagicMock(return_value=reason != "rejected")
    )
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    provider._show_metadata(
        "session",
        session,
        StreamMetadata(
            title="Song",
            artist="Artist",
            image_url="https://example.test/provided.jpg" if reason == "supplied" else None,
        ),
    )
    await asyncio.sleep(0)
    mass.metadata.get_image_url_by_name.assert_not_awaited()
    assert session.stopped == (reason == "rejected")
    await provider.cancel("session")


async def test_artwork_result_is_discarded_after_source_takes_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop reporting when the source rejects the delayed cover."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    mass.config.get_raw_core_config_value.return_value = True
    gate = asyncio.Event()

    async def lookup(**_kwargs: Any) -> tuple[str, None, None]:
        await gate.wait()
        return "https://example.test/cover.jpg", None, None

    mass.metadata.get_image_url_by_name = AsyncMock(side_effect=lookup)
    reports = MagicMock(side_effect=[True, False])
    monkeypatch.setattr(provider, "report_stream_metadata", reports)
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    provider._show_metadata("session", session, StreamMetadata(title="Song", artist="Artist"))
    task = session.artwork_task
    assert task is not None
    session.task = asyncio.create_task(asyncio.sleep(3600))
    gate.set()
    await task
    await asyncio.gather(session.task, return_exceptions=True)
    assert session.stopped
    assert session.task.cancelled()
    assert session.metadata is not None
    assert session.metadata.image_url is None
    await provider.cancel("session")


async def test_pending_artwork_is_cancelled_on_session_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release the lookup when playback ends."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    mass.config.get_raw_core_config_value.return_value = True
    started = asyncio.Event()

    async def lookup(**_kwargs: Any) -> tuple[str, None, None]:
        started.set()
        await asyncio.Event().wait()
        return "https://example.test/cover.jpg", None, None

    mass.metadata.get_image_url_by_name = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    provider._show_metadata("session", session, StreamMetadata(title="Song", artist="Artist"))
    await started.wait()
    task = session.artwork_task
    assert task is not None
    await provider.cancel("session")
    assert task.cancelled()


@pytest.mark.parametrize("status", ["no_match", "ambiguous"])
def test_unmatched_results_restore_placeholder(status: str) -> None:
    """Do not show the previous song when a new capture is inconclusive."""
    placeholder = StreamMetadata(title="Turntable")
    assert _parse_metadata(
        json.dumps({"status": status, "match": None}).encode(), placeholder, 3, 1000
    ) == (
        False,
        placeholder,
        None,
    )


def test_invalid_result_is_not_a_match() -> None:
    """Reject malformed matches."""
    with pytest.raises((TypeError, ValueError)):
        _parse_metadata(
            b'{"status":"matched","match":{"metadata":{}}}', StreamMetadata(title="x"), 3, 1000
        )


@pytest.mark.parametrize(
    ("duration", "offset", "expected_interval", "position"),
    [
        (240, 30, 60, 33),
        (240, 220, 20, 223),
        (240, 236, 5, 239),
        (None, 30, None, None),
        (240, None, None, None),
        (240, 300, None, None),
        (True, 30, None, None),
        (240, -1, None, None),
        (float("nan"), 30, None, None),
        (10**400, 30, None, None),
        (240, 10**400, None, None),
    ],
)
def test_recognition_timing(
    duration: object, offset: object, expected_interval: float | None, position: int | None
) -> None:
    """Schedule from the start of the capture and ignore unusable timing."""
    body = json.dumps(
        {
            "status": "matched",
            "match": {
                "offset_seconds": offset,
                "metadata": {"title": "Song", "artists": ["Artist"], "duration": duration},
            },
        }
    ).encode()
    matched, metadata, interval = _parse_metadata(body, StreamMetadata(title="Live"), 3, 1000)
    assert matched
    assert interval == expected_interval
    assert metadata.elapsed_time == position
    assert metadata.elapsed_time_last_updated == (1000 if position is not None else None)


@pytest.mark.parametrize(("offset", "position"), [(30.25, 33), (30.75, 34)])
def test_recognition_rounds_position_at_capture_end(
    monkeypatch: pytest.MonkeyPatch, offset: float, position: int
) -> None:
    """Keep the capture-end anchor when the match and its response take time."""
    body = json.dumps(
        {
            "status": "matched",
            "match": {
                "offset_seconds": offset,
                "metadata": {"title": "Song", "artists": ["Artist"], "duration": 240},
            },
        }
    ).encode()
    _, metadata, _ = _parse_metadata(body, StreamMetadata(title="Live"), 3, 1000)
    monkeypatch.setattr("music_assistant_models.streamdetails.time.time", lambda: 1002.0)
    assert metadata.elapsed_time == position
    assert metadata.elapsed_time_last_updated == 1000
    assert metadata.corrected_elapsed_time == position + 2


@pytest.mark.parametrize(
    ("offset", "match_interval", "next_interval"),
    [
        (30, 60, 60),
        (220, 60, 20),
        (30, 20, 20),
        (30, 40, 40),
        (236, 20, 5),
        (None, 20, 20),
        (None, 40, 40),
        (None, 60, 60),
    ],
)
async def test_next_capture_uses_audio_elapsed_during_server_request(
    monkeypatch: pytest.MonkeyPatch, offset: int | None, match_interval: int, next_interval: int
) -> None:
    """Recheck at the configured interval or song boundary, including request time."""
    received = asyncio.Event()
    release = asyncio.Event()
    sizes: list[int] = []

    async def recognize(request: web.Request) -> web.Response:
        payload = await request.json()
        sizes.append(payload["sample_count"])
        if len(sizes) == 1:
            received.set()
            await release.wait()
            return web.json_response(
                {
                    "status": "matched",
                    "match": {
                        "offset_seconds": offset,
                        "metadata": {"title": "Song", "artists": ["Artist"], "duration": 240},
                    },
                }
            )
        return web.json_response({"status": "no_match", "match": None})

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", recognize)
    server = TestServer(app)
    await server.start_server()
    provider = _provider(f"http://127.0.0.1:{server.port}", match_interval)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    second = b"\0" * (44100 * 2)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(
                provider,
                "_run_offloaded",
                AsyncMock(return_value={"sample_count": 132300, "fingerprints": [("a" * 20, 0)]}),
            )
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            for _ in range(3):
                await provider.process_pcm_chunk("session", second)
            await received.wait()
            for _ in range(2):
                await provider.process_pcm_chunk("session", second)
            release.set()
            assert session.task is not None
            await session.task
            assert session.interval == next_interval
            provider._next_request = 0
            for _ in range(next_interval - 3):
                await provider.process_pcm_chunk("session", second)
            assert len(sizes) == 1
            await provider.process_pcm_chunk("session", second)
            assert session.task is not None
            await session.task
            assert len(sizes) == 2
            await provider.cancel("session")
    finally:
        release.set()
        await server.close()


async def test_recognition_interval_rejects_values_outside_the_range() -> None:
    """Enforce the supported interval even when the API receives invalid values."""
    provider = _provider("http://127.0.0.1")
    cast("MagicMock", provider.mass).providers = []
    entry = next(
        entry for entry in await provider.get_config_entries() if entry.key == "match_interval"
    )
    assert entry.advanced
    for value in (19, 61, True):
        with pytest.raises(InvalidConfigValueError):
            entry.parse_value(value)
    for value in (20, 60):
        assert entry.parse_value(value) == value


async def test_interval_change_updates_active_session_without_losing_backoff() -> None:
    """Apply interval changes without reloading or bypassing a server backoff."""
    provider = _provider("http://127.0.0.1")
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    assert await provider._start_analysis("session", _stream(), fmt)
    session = provider._live["session"]
    session.match_interval = 25
    session.interval = 25
    provider._next_request = asyncio.get_running_loop().time() + 120
    deadline = provider._next_request
    config = MagicMock()
    config.get_value.return_value = 20
    await provider.update_config(config, {"values/match_interval"})
    assert session.interval == 20
    assert provider._next_request == deadline
    assert provider._live["session"] is session
    cast("MagicMock", provider.mass).call_later.assert_not_called()
    for _ in range(25):
        await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
    assert session.task is None
    config.get_value.return_value = 40
    await provider.update_config(config, {"values/match_interval"})
    assert session.interval == 25
    assert provider._next_request == deadline
    await provider.cancel("session")


async def test_competing_session_retries_without_consuming_its_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session skipped by the shared request deadline remains ready to retry."""
    calls = 0

    async def recognize(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.json_response({"status": "no_match", "match": None})

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", recognize)
    server = TestServer(app)
    await server.start_server()
    provider = _provider(f"http://127.0.0.1:{server.port}")
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    second = b"\0" * (44100 * 2)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(
                provider,
                "_run_offloaded",
                AsyncMock(return_value={"sample_count": 132300, "fingerprints": [("a" * 20, 0)]}),
            )
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("first", _stream(), fmt)
            assert await provider._start_analysis("second", _stream(), fmt)
            session = provider._live["second"]
            session.last_capture = len(second)
            session.elapsed_bytes = len(second) * 61
            session.interval = 60
            async with provider._request_lock:
                for name in ("first", "second"):
                    for _ in range(3):
                        await provider.process_pcm_chunk(name, second)
                await asyncio.sleep(0)
            assert provider._live["first"].task is not None
            assert session.task is not None
            await asyncio.gather(provider._live["first"].task, session.task)
            assert calls == 1
            assert session.last_capture == len(second)
            provider._next_request = 0
            await provider.process_pcm_chunk("second", second)
            assert session.task is not None
            await session.task
            assert calls == 2
            await provider.cancel("first")
            await provider.cancel("second")
    finally:
        await server.close()


async def test_source_options_include_sendspin_style_player_provider() -> None:
    """Offer sources from any provider with the live source capability."""
    provider = _provider("http://127.0.0.1")
    source_provider = MagicMock(spec=AudioSourceMixin)
    source_provider.instance_id = "sendspin"
    source_provider.name = "Sendspin"
    source_provider.supported_features = {ProviderFeature.AUDIO_SOURCE}
    source_provider.get_audio_sources = AsyncMock(
        return_value=[MagicMock(item_id="line-in", name="Line-in")]
    )
    cast("MagicMock", provider.mass).providers = [source_provider]
    entry = (await provider.get_config_entries())[0]
    assert entry.options is not None
    assert entry.options[0].value == "sendspin|line-in"


async def test_live_recognition_grows_captures_after_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Submit progressively longer captures and publish a successful result."""
    sizes: list[int] = []
    responses = ["no_match", "ambiguous", "no_match", "matched"]

    async def recognize(request: web.Request) -> web.Response:
        assert request.headers["X-API-Key"] == "test-key"
        assert request.headers["X-Application-Key"] == "test-app-key"
        payload = await request.json()
        sizes.append(payload["sample_count"])
        assert payload["fingerprints"]
        status = responses[len(sizes) - 1]
        match = (
            {"metadata": {"title": "Song", "artists": ["Artist"], "album": "Album"}}
            if status == "matched"
            else None
        )
        return web.json_response({"status": status, "match": match})

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", recognize)
    server = TestServer(app)
    await server.start_server()
    port = server.port
    provider = _provider(f"http://127.0.0.1:{port}")
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    rng = np.random.default_rng(39)
    second = rng.integers(-30000, 30000, size=44100, dtype=np.int16).tobytes()
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            monkeypatch.setattr(
                provider, "_run_offloaded", AsyncMock(side_effect=asyncio.to_thread)
            )
            await provider.handle_async_init()
            assert not await provider._start_analysis("other", _stream("other"), fmt)
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            for attempt, seconds in enumerate((3, 5, 5, 5)):
                for _ in range(seconds):
                    await provider.process_pcm_chunk("session", second)
                assert session.task is not None
                await session.task
                assert sizes == [length * 44100 for length in CAPTURE_LENGTHS[: attempt + 1]]
                provider._next_request = 0
            assert session.capture_index == 0
            assert session.interval == 60
            last_report = cast("MagicMock", provider.report_stream_metadata).call_args.args[1]
            assert (last_report.title, last_report.artist, last_report.album) == (
                "Song",
                "Artist",
                "Album",
            )
            assert len(session.buffer) <= 15 * 44100 * 2
            await provider.cancel("session")
            assert "session" not in provider._live
    finally:
        await server.close()


async def test_retry_after_stops_requests_without_losing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Respect server rate limits across future input chunks."""
    calls = 0

    async def busy(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.Response(status=429, headers={"Retry-After": "120"})

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", busy)
    server = TestServer(app)
    await server.start_server()
    port = server.port
    provider = _provider(f"http://127.0.0.1:{port}", 20)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(
                provider,
                "_run_offloaded",
                AsyncMock(return_value={"sample_count": 132300, "fingerprints": [("a" * 20, 0)]}),
            )
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            for _ in range(3):
                await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            assert session.task is not None
            await session.task
            assert provider._next_request - asyncio.get_running_loop().time() > 115
            for _ in range(10):
                await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            assert calls == 1
            await provider.cancel("session")
    finally:
        await server.close()


@pytest.mark.parametrize("failure", ["connection", "timeout", "404"])
async def test_request_errors_defer_competing_sources(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Defer all sources after a request error and allow another attempt afterwards."""
    provider = _provider("http://127.0.0.1")
    mass = cast("MagicMock", provider.mass)
    started = asyncio.Event()
    release = asyncio.Event()
    response = MagicMock(status=404)
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(
        MagicMock(real_url="http://127.0.0.1"), (), status=404
    )
    request = MagicMock()

    async def enter() -> MagicMock:
        started.set()
        await release.wait()
        if failure == "connection":
            raise aiohttp.ClientConnectionError("connection failed")
        if failure == "timeout":
            raise TimeoutError
        return response

    request.__aenter__.side_effect = enter
    mass.http_session.post.return_value = request
    monkeypatch.setattr(
        provider,
        "_run_offloaded",
        AsyncMock(return_value={"sample_count": 132300, "fingerprints": [("a" * 20, 0)]}),
    )
    await provider.handle_async_init()
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    for name in ("first", "second"):
        assert await provider._start_analysis(name, _stream(), fmt)
    second = b"\0" * (44100 * 2)
    async with provider._request_lock:
        for name in ("first", "second"):
            for _ in range(3):
                await provider.process_pcm_chunk(name, second)
        await asyncio.sleep(0)
    await started.wait()
    await asyncio.sleep(0)
    first_task = provider._live["first"].task
    second_task = provider._live["second"].task
    assert first_task is not None
    assert second_task is not None
    provider._next_request = 0
    failed_at = asyncio.get_running_loop().time()
    release.set()
    await asyncio.gather(first_task, second_task)
    assert mass.http_session.post.call_count == 1
    assert provider._next_request >= failed_at + 60
    for _ in range(10):
        await provider.process_pcm_chunk("second", second)
    assert mass.http_session.post.call_count == 1
    provider._next_request = 0
    await provider.process_pcm_chunk("second", second)
    retry_task = provider._live["second"].task
    assert retry_task is not None
    await retry_task
    assert mass.http_session.post.call_count == 2
    await provider.cancel("first")
    await provider.cancel("second")


@pytest.mark.parametrize("status", [401, 403])
async def test_authentication_errors_disable_recognition(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Stop sending requests after the server rejects the credentials."""
    calls = 0

    async def reject(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.Response(status=status)

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", reject)
    server = TestServer(app)
    await server.start_server()
    provider = _provider(f"http://127.0.0.1:{server.port}")
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(
                provider,
                "_run_offloaded",
                AsyncMock(return_value={"sample_count": 132300, "fingerprints": [("a" * 20, 0)]}),
            )
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            for _ in range(3):
                await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            task = provider._live["session"].task
            assert task is not None
            await task
            assert provider._disabled
            provider._next_request = 0
            for _ in range(10):
                await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            assert calls == 1
            await provider.cancel("session")
    finally:
        await server.close()


async def test_server_error_retries_with_shortest_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the backoff but avoid repeatedly submitting a longer refused capture."""
    sizes: list[int] = []

    async def recognize(request: web.Request) -> web.Response:
        payload = await request.json()
        sizes.append(payload["sample_count"])
        if len(sizes) == 2:
            return web.Response(status=503)
        return web.json_response({"status": "no_match", "match": None})

    async def extract_capture(
        _function: Any, pcm: bytes, _sample_rate: int, _channels: int, _encoding: str
    ) -> dict[str, Any]:
        return {
            "sample_count": len(pcm) // 2,
            "fingerprints": [("a" * 20, 0)],
        }

    app = web.Application()
    app.router.add_post("/api/v1/dejavu/recognize/landmarks", recognize)
    server = TestServer(app)
    await server.start_server()
    provider = _provider(f"http://127.0.0.1:{server.port}", 20)
    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=1)
    try:
        async with aiohttp.ClientSession() as client:
            cast("MagicMock", provider.mass).http_session = client
            monkeypatch.setattr(provider, "_run_offloaded", AsyncMock(side_effect=extract_capture))
            monkeypatch.setattr(provider, "report_stream_metadata", MagicMock(return_value=True))
            await provider.handle_async_init()
            assert await provider._start_analysis("session", _stream(), fmt)
            session = provider._live["session"]
            for seconds in (3, 5):
                for _ in range(seconds):
                    await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
                assert session.task is not None
                await session.task
                if seconds == 3:
                    provider._next_request = 0
            assert sizes == [3 * 44100, 5 * 44100]
            assert session.capture_index == 0
            assert provider._next_request - asyncio.get_running_loop().time() > 55
            for _ in range(5):
                await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            assert len(sizes) == 2
            provider._next_request = 0
            await provider.process_pcm_chunk("session", b"\0" * (44100 * 2))
            assert session.task is not None
            await session.task
            assert sizes == [3 * 44100, 5 * 44100, 3 * 44100]
            await provider.cancel("session")
    finally:
        await server.close()
