"""Tests for Yandex Music audiobook chapter streaming and seek recovery."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.providers.yandex_music.provider import YandexMusicProvider


def _make_chapter_details(chapter_id: str, *, duration: int | None = None) -> StreamDetails:
    """Build StreamDetails for one audiobook chapter."""
    return StreamDetails(
        item_id=chapter_id,
        provider="yandex_music_instance",
        audio_format=AudioFormat(content_type=ContentType.MP3, bit_rate=192),
        stream_type=StreamType.CUSTOM,
        duration=duration,
        data={"url": f"https://cdn.example/{chapter_id}.mp3", "codec": "mp3", "bit_rate": 192},
        can_seek=True,
        allow_seek=True,
    )


def _make_provider_stub() -> Mock:
    """Build a provider stub wired for _stream_audiobook_chapters."""
    provider = Mock(spec=YandexMusicProvider)
    provider.logger = Mock()
    provider.streaming = Mock()
    provider._resolve_audiobook_seek = YandexMusicProvider._resolve_audiobook_seek.__get__(
        provider, YandexMusicProvider
    )
    provider._get_audiobook_chapter_details = (
        YandexMusicProvider._get_audiobook_chapter_details.__get__(provider, YandexMusicProvider)
    )
    provider._stream_audiobook_chapters = YandexMusicProvider._stream_audiobook_chapters.__get__(
        provider, YandexMusicProvider
    )
    return provider


@pytest.mark.asyncio
async def test_stream_audiobook_chapters_retries_same_chapter_from_zero_on_seek_error() -> None:
    """If seeking inside the starting chapter fails before audio, retry that chapter from 0."""
    provider = _make_provider_stub()
    provider.streaming.get_stream_details = AsyncMock(
        side_effect=[
            _make_chapter_details("ch2", duration=600),
            _make_chapter_details("ch3", duration=600),
        ]
    )

    calls: list[tuple[str, int]] = []

    async def fake_stream(details: StreamDetails, offset: int = 0) -> Any:
        calls.append((details.item_id, offset))
        if details.item_id == "ch2" and offset > 0:
            raise MediaNotFoundError("Failed to fetch stream: HTTP 416")
        yield f"{details.item_id}@{offset}".encode()

    provider.streaming.get_audio_stream = fake_stream

    data = {
        "chapter_ids": ["ch1", "ch2", "ch3"],
        "chapter_durations_ms": [600_000, 600_000, 600_000],
    }

    chunks: list[bytes] = []
    async for chunk in provider._stream_audiobook_chapters(data, seek_position=900):
        chunks.append(chunk)

    assert calls == [("ch2", 300), ("ch2", 0), ("ch3", 0)]
    assert chunks == [b"ch2@0", b"ch3@0"]


@pytest.mark.asyncio
async def test_stream_audiobook_chapters_populates_missing_chapter_duration() -> None:
    """Missing chapter StreamDetails.duration is filled from chapter_durations_ms."""
    provider = _make_provider_stub()
    ch2_details = _make_chapter_details("ch2", duration=None)
    provider.streaming.get_stream_details = AsyncMock(return_value=ch2_details)

    observed_durations: list[float | None] = []

    async def fake_stream(details: StreamDetails, _offset: int = 0) -> Any:
        observed_durations.append(details.duration)
        yield b"ok"

    provider.streaming.get_audio_stream = fake_stream

    data = {
        "chapter_ids": ["ch1", "ch2"],
        "chapter_durations_ms": [600_000, 5_400_000],
    }

    chunks = [chunk async for chunk in provider._stream_audiobook_chapters(data, seek_position=700)]
    assert chunks == [b"ok"]
    assert observed_durations == [5400]


@pytest.mark.asyncio
async def test_stream_audiobook_chapters_raises_after_three_consecutive_failures() -> None:
    """Retry-from-zero failure still counts toward max_consecutive_failures."""
    provider = _make_provider_stub()
    provider.streaming.get_stream_details = AsyncMock(
        side_effect=[
            _make_chapter_details("ch1", duration=600),
            _make_chapter_details("ch2", duration=600),
            _make_chapter_details("ch3", duration=600),
        ]
    )

    calls: list[tuple[str, int]] = []

    async def always_fail(details: StreamDetails, offset: int = 0) -> Any:
        calls.append((details.item_id, offset))
        if details.item_id == "__never__":
            yield b""
        raise MediaNotFoundError("Failed to fetch stream: HTTP 416")

    provider.streaming.get_audio_stream = always_fail

    data = {
        "chapter_ids": ["ch1", "ch2", "ch3"],
        "chapter_durations_ms": [600_000, 600_000, 600_000],
    }

    with pytest.raises(MediaNotFoundError, match="too many consecutive chapter failures"):
        async for _ in provider._stream_audiobook_chapters(data, seek_position=120):
            pass

    assert calls == [("ch1", 120), ("ch1", 0), ("ch2", 0), ("ch3", 0)]
