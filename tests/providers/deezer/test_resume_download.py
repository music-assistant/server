"""Test that a Deezer track plays on when its download is dropped partway."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self
from unittest.mock import Mock

import pytest
from aiohttp import ClientPayloadError, ClientTimeout
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import STREAM_STALL_TIMEOUT
from music_assistant.providers.deezer import streaming as streaming_module
from music_assistant.providers.deezer.constants import DOWNLOAD_RESUME_DELAYS
from music_assistant.providers.deezer.streaming import DeezerStreamingManager

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

TRACK = b"".join(f"{index:08d}".encode() for index in range(2500))


class _Response:
    """A download that is dropped at the given byte of the track."""

    def __init__(self, status: int, start: int, dropped_at: int | None) -> None:
        self.status = status
        self._start = start
        self._dropped_at = dropped_at

    @property
    def content(self) -> Mock:
        return Mock(iter_chunked=self._iter_chunked)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def _iter_chunked(self, size: int) -> AsyncGenerator[bytes]:
        end = len(TRACK) if self._dropped_at is None else self._dropped_at
        for start in range(self._start, end, size):
            yield TRACK[start : min(start + size, end)]
        if self._dropped_at is not None:
            raise ClientPayloadError("Response payload is not completed")


class _Cdn:
    """A CDN that drops each download at the next of the given bytes, then serves the rest."""

    def __init__(self, dropped_at: list[int], honours_range: bool = True) -> None:
        self.requested_ranges: list[str | None] = []
        self.timeouts: list[ClientTimeout] = []
        self._dropped_at = dropped_at
        self._honours_range = honours_range

    def get(self, _url: str, headers: dict[str, str], timeout: ClientTimeout) -> _Response:
        requested_range = headers.get("Range")
        self.requested_ranges.append(requested_range)
        self.timeouts.append(timeout)
        dropped_at = self._dropped_at.pop(0) if self._dropped_at else None
        if requested_range is None or not self._honours_range:
            return _Response(200, 0, dropped_at)
        return _Response(206, int(requested_range[len("bytes=") : -1]), dropped_at)


async def _stream(monkeypatch: pytest.MonkeyPatch, cdn: _Cdn, received: bytearray) -> None:
    """Stream the track from the given CDN and collect the audio that comes out."""
    monkeypatch.setattr(streaming_module, "DOWNLOAD_RESUME_DELAYS", (0, 0, 0))
    provider = Mock()
    provider.mass.http_session = cdn
    streaming = DeezerStreamingManager(provider)
    monkeypatch.setattr(streaming, "_get_blowfish_key", lambda _track_id: "0" * 16)
    # reversed, so a chunk that is decrypted at the wrong place shows
    monkeypatch.setattr(streaming, "_decrypt_chunk", lambda chunk, _key: chunk[::-1])
    streamdetails = StreamDetails(
        provider="deezer--test",
        item_id="1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        data={"track_id": "1", "url": "http://x"},
    )
    async for chunk in streaming._stream_encrypted_track(streamdetails):
        received += chunk


async def test_dropped_download_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audio is the same as without the drops, also when one falls inside a chunk."""
    undisturbed, resumed = bytearray(), bytearray()
    # more drops than there are resume delays, each after new audio
    cdn = _Cdn(dropped_at=[5000, 12288, 14000, 16000])

    await _stream(monkeypatch, _Cdn(dropped_at=[]), undisturbed)
    await _stream(monkeypatch, cdn, resumed)

    assert resumed == undisturbed
    assert cdn.requested_ranges == [
        None,
        "bytes=5000-",
        "bytes=12288-",
        "bytes=14000-",
        "bytes=16000-",
    ]


async def test_gives_up_when_resuming_brings_no_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """A download that keeps dropping at the same byte fails instead of retrying forever."""
    cdn = _Cdn(dropped_at=[5000] * 10)

    with pytest.raises(ClientPayloadError):
        await _stream(monkeypatch, cdn, bytearray())

    assert cdn.requested_ranges == [None, *["bytes=5000-"] * 3]


async def test_resume_never_repeats_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CDN that answers a resume with the whole track fails the stream."""
    received = bytearray()

    with pytest.raises(MediaNotFoundError):
        await _stream(monkeypatch, _Cdn(dropped_at=[5000], honours_range=False), received)

    assert len(received) == 4096


async def test_silent_download_resumes_before_the_stall_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A download that goes silent is resumed before the stream counts as stalled."""
    cdn = _Cdn(dropped_at=[])

    await _stream(monkeypatch, cdn, bytearray())

    sock_read = cdn.timeouts[0].sock_read
    assert sock_read
    assert sock_read + DOWNLOAD_RESUME_DELAYS[0] < STREAM_STALL_TIMEOUT
