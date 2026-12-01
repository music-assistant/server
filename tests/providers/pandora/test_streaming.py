"""Tests for Pandora on-demand stream resolution and per-file XOR decryption."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator
from typing import Any, Self
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.providers.pandora import streaming as streaming_module
from music_assistant.providers.pandora.constants import PLAYBACK_SOURCE_ENDPOINT
from music_assistant.providers.pandora.streaming import (
    PandoraStreamingManager,
    audio_format_for_encoding,
    decode_xor_key,
    decrypt_xor_chunk,
)

from .test_provider import _provider


def _xor_encrypt(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt bytes with Pandora's repeating XOR mask."""
    return decrypt_xor_chunk(plaintext, key, offset=0)


class _StreamContent:
    """Minimal aiohttp StreamReader stand-in yielding fixed-size chunks or raising mid-stream."""

    def __init__(self, chunks: list[bytes | Exception]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        for item in self._chunks:
            if isinstance(item, Exception):
                raise item
            yield item


class _StreamResponse:
    """Stand-in for an aiohttp GET response from Pandora's audio CDN."""

    def __init__(
        self,
        status: int,
        chunks: list[bytes | Exception] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _StreamContent(chunks or [])

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _StreamSession:
    """Stand-in for http_session recording GET URLs and Range headers."""

    def __init__(self, responses: list[_StreamResponse]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, dict[str, str]]] = []

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> _StreamResponse:
        self.requests.append((url, headers or {}))
        return self._responses.pop(0)


def test_decode_xor_key_validates_base64() -> None:
    """Valid base64 keys decode to raw bytes; empty or malformed strings fail cleanly."""
    raw = bytes(range(64))
    encoded = base64.b64encode(raw).decode("ascii")
    assert decode_xor_key(encoded) == raw
    with pytest.raises(MediaNotFoundError):
        decode_xor_key("")
    with pytest.raises(MediaNotFoundError):
        decode_xor_key("not-valid-base64!!!")


def test_decrypt_xor_chunk_handles_unaligned_offsets() -> None:
    """Chunk decryption aligns with the repeating key regardless of file offset."""
    key = bytes(range(1, 65))
    plaintext = b"\x00\x00\x00\x1cftypisom" + bytes(range(200))
    ciphertext = _xor_encrypt(plaintext, key)

    parts = [
        decrypt_xor_chunk(ciphertext[:17], key, 0),
        decrypt_xor_chunk(ciphertext[17:83], key, 17),
        decrypt_xor_chunk(ciphertext[83:], key, 83),
    ]
    assert b"".join(parts) == plaintext
    assert decrypt_xor_chunk(b"", key, 0) == b""


def test_audio_format_for_encoding_maps_known_containers() -> None:
    """Pandora's aacplus on-demand encoding maps to AAC inside an MP4 container."""
    aac = audio_format_for_encoding("aacplus")
    assert aac.content_type is ContentType.MP4
    assert aac.codec_type is ContentType.AAC

    mp3 = audio_format_for_encoding("mp3-hifi")
    assert mp3.content_type is ContentType.MP3

    unknown = audio_format_for_encoding("mystery")
    assert unknown.content_type is ContentType.UNKNOWN


async def test_get_stream_details_requests_playback_source_with_listener_id() -> None:
    """On-demand stream details return StreamType.CUSTOM with the per-file key."""
    provider = _provider()
    provider._listener_id = "1476127"
    captured: list[tuple[str, str, dict[str, Any] | None]] = []
    key_b64 = base64.b64encode(b"k" * 64).decode("ascii")

    async def _fake_api_request(
        method: str,
        url: str,
        data: dict[str, Any] | None = None,
        exhausted_retry_reasons: frozenset[str] = frozenset(),  # noqa: ARG001
    ) -> dict[str, Any]:
        captured.append((method, url, data))
        return {
            "item": {
                "pandoraId": "TR:16611283",
                "audioUrl": "https://audio-iad1.pandora.com/access/?token=abc",
                "key": key_b64,
                "encoding": "aacplus",
                "duration": 207,
            }
        }

    provider._api_request = _fake_api_request  # type: ignore[method-assign]
    details = await provider.streaming_manager.get_stream_details("TR:16611283")

    assert len(captured) == 1
    method, url, payload = captured[0]
    assert method == "POST"
    assert url == PLAYBACK_SOURCE_ENDPOINT
    assert payload is not None
    assert payload["sourceId"] == "TR:16611283"
    assert payload["deviceProperties"]["listener_id"] == "1476127"
    assert details.stream_type is StreamType.CUSTOM
    assert details.audio_format.content_type is ContentType.MP4
    assert details.audio_format.codec_type is ContentType.AAC
    assert details.duration == 207
    assert details.can_seek is False
    assert details.allow_seek is True
    assert details.data == {
        "item_id": "TR:16611283",
        "url": "https://audio-iad1.pandora.com/access/?token=abc",
        "key": key_b64,
    }


async def test_get_stream_details_without_key_returns_http_stream() -> None:
    """An unencrypted on-demand track streams directly via StreamType.HTTP."""
    provider = _provider()

    async def _fake_api_request(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {
            "item": {
                "audioUrl": "https://audio-iad1.pandora.com/access/clear.mp3",
                "encoding": "mp3-hifi",
                "duration": 180,
            }
        }

    provider._api_request = _fake_api_request  # type: ignore[method-assign]
    details = await provider.streaming_manager.get_stream_details("TR:CLEAR")
    assert details.stream_type is StreamType.HTTP
    assert details.path == "https://audio-iad1.pandora.com/access/clear.mp3"
    assert details.audio_format.content_type is ContentType.MP3
    assert details.can_seek is True
    assert details.allow_seek is True


async def test_get_stream_details_rejects_missing_url_or_bad_key() -> None:
    """Missing audioUrl or invalid base64 key fails loudly with MediaNotFoundError."""
    provider = _provider()

    async def _missing_url(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {"item": {"duration": 180}}

    provider._api_request = _missing_url  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.streaming_manager.get_stream_details("TR:NOURL")

    async def _bad_key(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {
            "item": {
                "audioUrl": "https://audio-iad1.pandora.com/access/x",
                "key": "not-base64!!!",
            }
        }

    provider._api_request = _bad_key  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.streaming_manager.get_stream_details("TR:BADKEY")


async def test_get_audio_stream_decrypts_across_window_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windowed 206 Range responses are decrypted seamlessly with the per-file key."""
    monkeypatch.setattr(streaming_module, "_RANGE_WINDOW", 100)
    key = bytes((i * 7 + 3) % 256 for i in range(64))
    plaintext = bytes((i * 13) % 256 for i in range(235))
    ciphertext = _xor_encrypt(plaintext, key)

    session = _StreamSession(
        [
            _StreamResponse(
                206,
                [ciphertext[:37], ciphertext[37:100]],
                headers={"Content-Range": "bytes 0-99/235"},
            ),
            _StreamResponse(
                206,
                [ciphertext[100:173], ciphertext[173:200]],
                headers={"Content-Range": "bytes 100-199/235"},
            ),
            _StreamResponse(
                206,
                [ciphertext[200:]],
                headers={"Content-Range": "bytes 200-234/235"},
            ),
        ]
    )
    provider = _provider()
    provider.http_session = session  # type: ignore[assignment]
    details = StreamDetails(
        provider="pandora--test",
        item_id="TR:1",
        audio_format=audio_format_for_encoding("aacplus"),
        stream_type=StreamType.CUSTOM,
        data={
            "item_id": "TR:1",
            "url": "https://audio-iad1.pandora.com/access/?token=1",
            "key": base64.b64encode(key).decode("ascii"),
        },
    )

    chunks = [chunk async for chunk in provider.get_audio_stream(details)]
    assert b"".join(chunks) == plaintext
    assert [headers["Range"] for _, headers in session.requests] == [
        "bytes=0-99",
        "bytes=100-199",
        "bytes=200-299",
    ]


async def test_get_audio_stream_handles_ignored_range_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the CDN answers 200 instead of 206, already-sent bytes are skipped cleanly."""
    monkeypatch.setattr(streaming_module, "_RANGE_WINDOW", 80)
    key = bytes(range(64))
    plaintext = b"0123456789abcdefghijklmnopqrstuvwxyz" * 5  # 180 bytes
    ciphertext = _xor_encrypt(plaintext, key)

    session = _StreamSession(
        [
            _StreamResponse(
                206,
                [ciphertext[:80]],
                headers={"Content-Range": "bytes 0-79/180"},
            ),
            # CDN ignores Range=bytes=80-159 and sends the full file with HTTP 200
            _StreamResponse(200, [ciphertext[:50], ciphertext[50:110], ciphertext[110:]]),
        ]
    )
    provider = _provider()
    provider.http_session = session  # type: ignore[assignment]
    details = StreamDetails(
        provider="pandora--test",
        item_id="TR:2",
        audio_format=audio_format_for_encoding("aacplus"),
        stream_type=StreamType.CUSTOM,
        data={
            "item_id": "TR:2",
            "url": "https://audio-iad1.pandora.com/access/?token=2",
            "key": base64.b64encode(key).decode("ascii"),
        },
    )

    received = b"".join([chunk async for chunk in provider.get_audio_stream(details)])
    assert received == plaintext


async def test_get_audio_stream_refreshes_expired_url_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 mid-stream re-fetches /api/v1/playback/source and resumes with the new key."""
    monkeypatch.setattr(streaming_module, "_RANGE_WINDOW", 80)
    key_1 = bytes(range(1, 65))
    key_2 = bytes(range(101, 165))
    plaintext = bytes((i * 19) % 256 for i in range(150))
    cipher_1 = _xor_encrypt(plaintext, key_1)
    cipher_2 = _xor_encrypt(plaintext, key_2)

    session = _StreamSession(
        [
            _StreamResponse(
                206,
                [cipher_1[:80]],
                headers={"Content-Range": "bytes 0-79/150"},
            ),
            _StreamResponse(403),
            _StreamResponse(
                206,
                [cipher_2[80:]],
                headers={"Content-Range": "bytes 80-149/150"},
            ),
        ]
    )
    provider = _provider()
    provider.http_session = session  # type: ignore[assignment]

    async def _refresh(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {
            "item": {
                "audioUrl": "https://audio-iad1.pandora.com/access/?token=refreshed",
                "key": base64.b64encode(key_2).decode("ascii"),
            }
        }

    provider._api_request = _refresh  # type: ignore[method-assign]
    details = StreamDetails(
        provider="pandora--test",
        item_id="TR:3",
        audio_format=audio_format_for_encoding("aacplus"),
        stream_type=StreamType.CUSTOM,
        data={
            "item_id": "TR:3",
            "url": "https://audio-iad1.pandora.com/access/?token=expired",
            "key": base64.b64encode(key_1).decode("ascii"),
        },
    )

    received = b"".join([chunk async for chunk in provider.get_audio_stream(details)])
    assert received == plaintext
    assert session.requests[1][0].endswith("token=expired")
    assert session.requests[2] == (
        "https://audio-iad1.pandora.com/access/?token=refreshed",
        {"Range": "bytes=80-159"},
    )


async def test_get_audio_stream_retries_transient_drop_and_raises_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient payload drops retry from bytes_yielded; fatal HTTP errors omit the signed URL."""
    monkeypatch.setattr(streaming_module, "_RANGE_WINDOW", 80)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    key = bytes(range(64))
    plaintext = b"pandora-audio-bytes-" * 6  # 120 bytes
    ciphertext = _xor_encrypt(plaintext, key)

    session = _StreamSession(
        [
            _StreamResponse(
                206,
                [ciphertext[:40], aiohttp.ClientPayloadError("drop")],
                headers={"Content-Range": "bytes 0-79/120"},
            ),
            _StreamResponse(
                206,
                [ciphertext[40:]],
                headers={"Content-Range": "bytes 40-119/120"},
            ),
        ]
    )
    provider = _provider()
    provider.http_session = session  # type: ignore[assignment]
    details = StreamDetails(
        provider="pandora--test",
        item_id="TR:4",
        audio_format=audio_format_for_encoding("aacplus"),
        stream_type=StreamType.CUSTOM,
        data={
            "item_id": "TR:4",
            "url": "https://audio-iad1.pandora.com/access/?token=secret-sig",
            "key": base64.b64encode(key).decode("ascii"),
        },
    )

    received = b"".join([chunk async for chunk in provider.get_audio_stream(details)])
    assert received == plaintext
    assert session.requests[1][1]["Range"] == "bytes=40-119"

    # HTTP 500 must fail loudly without exposing the signed CDN URL
    manager = PandoraStreamingManager(
        Mock(http_session=_StreamSession([_StreamResponse(500)]), logger=Mock())
    )
    with pytest.raises(MediaNotFoundError, match="HTTP 500") as exc_info:
        async for _chunk in manager.get_audio_stream(details):
            pass
    assert "secret-sig" not in str(exc_info.value)
