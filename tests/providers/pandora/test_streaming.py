"""Tests for Pandora on-demand stream resolution and per-file XOR decryption."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from typing import Any, Self
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import AudioError
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import STREAM_STALL_TIMEOUT
from music_assistant.providers.pandora import streaming as streaming_module
from music_assistant.providers.pandora.constants import NO_STREAM_TAKEOVER, PLAYBACK_SOURCE_ENDPOINT
from music_assistant.providers.pandora.provider import PandoraProvider, StreamViolationError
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
    with pytest.raises(AudioError):
        decode_xor_key("")
    with pytest.raises(AudioError):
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
        "encoding": "aacplus",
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
    """Missing audioUrl or invalid base64 key fails loudly with AudioError."""
    provider = _provider()

    async def _missing_url(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {"item": {"duration": 180}}

    provider._api_request = _missing_url  # type: ignore[method-assign]
    with pytest.raises(AudioError):
        await provider.streaming_manager.get_stream_details("TR:NOURL")

    async def _bad_key(*args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
        return {
            "item": {
                "audioUrl": "https://audio-iad1.pandora.com/access/x",
                "key": "not-base64!!!",
            }
        }

    provider._api_request = _bad_key  # type: ignore[method-assign]
    with pytest.raises(AudioError):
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

    # a persistent HTTP error must fail loudly without exposing the signed CDN URL
    manager = PandoraStreamingManager(
        Mock(http_session=_StreamSession([_StreamResponse(404)]), logger=Mock())
    )
    with pytest.raises(AudioError, match="HTTP 404") as exc_info:
        async for _chunk in manager.get_audio_stream(details):
            pass
    assert "secret-sig" not in str(exc_info.value)


_KEY = bytes(range(1, 65))


def _encrypted_stream(
    monkeypatch: pytest.MonkeyPatch, responses: list[_StreamResponse]
) -> tuple[PandoraProvider, _StreamSession, StreamDetails, AsyncMock]:
    """Build a provider streaming the given CDN responses in 80-byte windows, without waiting."""
    monkeypatch.setattr(streaming_module, "_RANGE_WINDOW", 80)
    clock = [0.0]

    async def _advance(delay: float) -> None:
        clock[0] += delay

    sleep = AsyncMock(side_effect=_advance)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(streaming_module, "monotonic", lambda: clock[0])
    provider = _provider()
    session = _StreamSession(responses)
    provider.http_session = session  # type: ignore[assignment]
    details = StreamDetails(
        provider="pandora--test",
        item_id="TR:5",
        audio_format=audio_format_for_encoding("aacplus"),
        stream_type=StreamType.CUSTOM,
        data={
            "item_id": "TR:5",
            "url": "https://audio-iad1.pandora.com/access/?token=secret-sig",
            "key": base64.b64encode(_KEY).decode("ascii"),
        },
    )
    return provider, session, details, sleep


_PLAIN = bytes((i * 19) % 256 for i in range(160))
_CIPHER = _xor_encrypt(_PLAIN, _KEY)


def _part(start: int, end: int, total: int | str = 160) -> _StreamResponse:
    """Build a 206 response carrying the given bytes of the file."""
    return _StreamResponse(
        206, [_CIPHER[start:end]], headers={"Content-Range": f"bytes {start}-{end - 1}/{total}"}
    )


async def _read(provider: PandoraProvider, details: StreamDetails) -> bytes:
    """Return everything the provider streams."""
    return b"".join([chunk async for chunk in provider.get_audio_stream(details)])


async def test_a_short_range_answer_does_not_end_the_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server may answer with less than was asked for; only the file's size tells the end."""
    provider, session, details, _ = _encrypted_stream(
        monkeypatch, [_part(0, 30), _part(30, 110), _part(110, 160)]
    )
    assert await _read(provider, details) == _PLAIN
    assert [headers["Range"] for _, headers in session.requests] == [
        "bytes=0-79",
        "bytes=30-109",
        "bytes=110-189",
    ]


async def test_an_empty_range_answer_does_not_repeat_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Answers that never carry data end in an error."""
    empty = [_StreamResponse(206, [], headers={"Content-Range": "bytes 0-0/160"}) for _ in range(7)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, empty)
    with pytest.raises(AudioError, match="no data"):
        await _read(provider, details)


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_brief_cdn_error_is_retried(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """One failed window must not end a track a dropped connection would not have ended."""
    provider, session, details, sleep = _encrypted_stream(
        monkeypatch, [_part(0, 80), _StreamResponse(status), _part(80, 160)]
    )
    assert await _read(provider, details) == _PLAIN
    assert len(session.requests) == 3
    sleep.assert_awaited_once_with(2.0)


async def test_a_retry_waits_as_long_as_the_cdn_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Retry-After is waited out before the next request."""
    limited = _StreamResponse(429, headers={"Retry-After": "7"})
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [_part(0, 80), limited, _part(80, 160)]
    )
    assert await _read(provider, details) == _PLAIN
    sleep.assert_awaited_once_with(7)


async def test_a_long_retry_after_ends_the_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is sent into a wait too long to play through."""
    limited = _StreamResponse(429, headers={"Retry-After": "600"})
    provider, session, details, _ = _encrypted_stream(monkeypatch, [limited])
    with pytest.raises(AudioError, match="in time"):
        await _read(provider, details)
    assert len(session.requests) == 1


async def test_a_lasting_cdn_error_ends_in_an_audio_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries run out by name, without the signed URL in the message."""
    provider, _, details, _ = _encrypted_stream(
        monkeypatch, [_StreamResponse(503) for _ in range(7)]
    )
    with pytest.raises(AudioError, match="HTTP 503") as exc_info:
        await _read(provider, details)
    assert "secret-sig" not in str(exc_info.value)


async def test_a_range_past_the_end_is_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file that ends on a window boundary, its size unnamed, ends in a 416."""
    provider, _, details, _ = _encrypted_stream(
        monkeypatch, [_part(0, 80, "*"), _part(80, 160, "*"), _StreamResponse(416)]
    )
    assert await _read(provider, details) == _PLAIN


async def test_a_refused_range_before_the_end_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 416 short of the file's size is not the end of the track."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_part(0, 80), _StreamResponse(416)])
    with pytest.raises(AudioError, match="HTTP 416"):
        await _read(provider, details)


async def test_a_lasting_refusal_is_refreshed_twice_at_most(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A region block answers 403 forever, and must not turn into a run of API requests."""
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [_StreamResponse(403) for _ in range(7)]
    )
    refresh = AsyncMock(return_value={"item": {"audioUrl": "https://audio/x", "key": "AQID"}})
    provider._api_request = refresh  # type: ignore[method-assign]
    with pytest.raises(AudioError, match="HTTP 403"):
        await _read(provider, details)
    assert refresh.await_count == 2
    sleep.assert_awaited_once_with(1.0)


async def test_resolving_a_track_leaves_other_devices_and_the_explicit_filter_alone() -> None:
    """Preloads resolve tracks too, and the filter on the account is the user's choice."""
    provider = _provider()
    request = AsyncMock(return_value={"item": {"audioUrl": "https://audio/x", "key": "AQID"}})
    provider._api_request = request  # type: ignore[method-assign]
    await provider.streaming_manager.get_stream_details("TR:1")
    assert request.await_args is not None
    assert request.await_args.kwargs["exhausted_retry_reasons"] == NO_STREAM_TAKEOVER
    assert request.await_args.kwargs["data"]["skipExplicitCheck"] is False


@pytest.mark.parametrize(
    "answer",
    [
        _StreamResponse(206, []),
        _StreamResponse(206, [], headers={"Content-Range": "bytes 80-80/*"}),
        _StreamResponse(204),
        _StreamResponse(200, []),
    ],
    ids=["no range", "no size", "204", "empty 200"],
)
async def test_a_known_size_is_not_forgotten(
    monkeypatch: pytest.MonkeyPatch, answer: _StreamResponse
) -> None:
    """Once the size is known, an answer that does not name it cannot end the track early."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_part(0, 80), answer, _part(80, 160)])
    assert await _read(provider, details) == _PLAIN


async def test_another_part_of_the_file_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bytes of another offset would decrypt to noise."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_part(0, 80), _part(0, 80)])
    with pytest.raises(AudioError, match="another part"):
        await _read(provider, details)


async def test_a_trickle_of_data_does_not_renew_the_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal after every few bytes must not turn into a run of API requests."""
    responses: list[_StreamResponse] = []
    for offset in range(10):
        responses += [_StreamResponse(403), _part(offset, offset + 1)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, responses)
    key = base64.b64encode(_KEY).decode("ascii")
    refresh = AsyncMock(return_value={"item": {"audioUrl": "https://audio/x", "key": key}})
    provider._api_request = refresh  # type: ignore[method-assign]
    with pytest.raises(AudioError, match="HTTP 403"):
        await _read(provider, details)
    assert refresh.await_count == 2


@pytest.mark.parametrize("status", [401, 403, 410])
async def test_a_full_window_renews_the_refreshes(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A long track outlives more URLs than one failure may refresh."""
    responses = [_StreamResponse(status), _part(0, 80), _StreamResponse(status)]
    responses += [_StreamResponse(status), _part(80, 160)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, responses)
    key = base64.b64encode(_KEY).decode("ascii")
    refresh = AsyncMock(return_value={"item": {"audioUrl": "https://audio/x", "key": key}})
    provider._api_request = refresh  # type: ignore[method-assign]
    assert await _read(provider, details) == _PLAIN
    assert refresh.await_count == 3


async def test_a_refreshed_url_without_a_key_is_not_decrypted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old key belongs to the old file."""
    plain = _StreamResponse(206, [_PLAIN], headers={"Content-Range": "bytes 0-159/160"})
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_StreamResponse(403), plain])
    provider._api_request = AsyncMock(  # type: ignore[method-assign]
        return_value={"item": {"audioUrl": "https://audio/x"}}
    )
    assert await _read(provider, details) == _PLAIN
    assert "key" not in details.data


async def test_a_416_on_the_first_request_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing was streamed, so nothing has ended."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_StreamResponse(416)])
    with pytest.raises(AudioError, match="HTTP 416"):
        await _read(provider, details)


async def test_a_short_retry_after_does_not_shorten_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CDN's wait is a floor."""
    limited = _StreamResponse(429, headers={"Retry-After": "1"})
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [limited, _part(0, 80), _part(80, 160)]
    )
    assert await _read(provider, details) == _PLAIN
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.parametrize(
    "answer",
    [
        lambda: _StreamResponse(503),
        lambda: _StreamResponse(503, headers={"Retry-After": "15"}),
        lambda: _StreamResponse(206, [TimeoutError()]),
        lambda: _StreamResponse(206, [aiohttp.SocketTimeoutError()]),
        lambda: _StreamResponse(206, []),
    ],
    ids=["503", "Retry-After", "timeout", "socket timeout", "no data"],
)
async def test_waits_stay_below_the_stall_limit(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[], _StreamResponse]
) -> None:
    """Core drops a stream that stays silent for 20 seconds, so waiting longer is pointless."""
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [_part(0, 80), *[answer() for _ in range(9)]]
    )
    with pytest.raises(AudioError):
        await _read(provider, details)
    assert sum(call.args[0] for call in sleep.await_args_list) < STREAM_STALL_TIMEOUT


def test_a_silent_connection_is_retried_before_core_gives_up() -> None:
    """A read that times out after core dropped the stream is never retried."""
    timeout = streaming_module._STREAM_TIMEOUT
    assert timeout.connect is not None
    assert timeout.sock_read is not None
    first_retry = streaming_module._STALL_DELAYS[0]
    assert timeout.connect + timeout.sock_read + first_retry < STREAM_STALL_TIMEOUT


@pytest.mark.parametrize("error", [aiohttp.SocketTimeoutError, aiohttp.ConnectionTimeoutError])
async def test_aiohttp_timeouts_are_stalls(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """They are connection errors too, but a stall needs the longer wait."""
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [_StreamResponse(206, [error()]), _part(0, 80), _part(80, 160)]
    )
    assert await _read(provider, details) == _PLAIN
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.parametrize(
    "answer",
    [_StreamResponse(206, []), _StreamResponse(204), _part(80, 100, "*")],
    ids=["empty 206", "204", "short 206"],
)
async def test_an_unknown_size_ends_only_past_the_end(
    monkeypatch: pytest.MonkeyPatch, answer: _StreamResponse
) -> None:
    """Without a size, an empty or short answer says nothing about the end of the file."""
    start = 100 if answer.status == 206 and answer.headers else 80
    parts = [_part(start, min(start + 80, 160), "*"), _StreamResponse(416)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_part(0, 80, "*"), answer, *parts])
    assert await _read(provider, details) == _PLAIN


async def test_busy_answers_do_not_add_up_over_a_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full window in between means the CDN recovered."""
    responses = [_StreamResponse(503), _StreamResponse(503), _part(0, 80)]
    responses += [_StreamResponse(503), _StreamResponse(503), _part(80, 160)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, responses)
    assert await _read(provider, details) == _PLAIN


async def test_a_different_file_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its bytes would be spliced into the middle of the other one."""
    provider, _, details, _ = _encrypted_stream(
        monkeypatch, [_part(0, 80), _part(80, 160, total=200)]
    )
    with pytest.raises(AudioError, match="different file"):
        await _read(provider, details)


async def test_a_changed_encoding_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decoder was opened for the first encoding."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_StreamResponse(403)])
    details.data["encoding"] = "aacplus"
    item = {"audioUrl": "https://audio/x", "key": "AQID", "encoding": "mp3-hifi"}
    provider._api_request = AsyncMock(return_value={"item": item})  # type: ignore[method-assign]
    with pytest.raises(AudioError, match="encoding"):
        await _read(provider, details)


async def test_resolved_details_carry_the_encoding() -> None:
    """A refresh compares against it."""
    provider = _provider()
    item = {"audioUrl": "https://audio/x", "key": "AQID", "encoding": "aacplus"}
    provider._api_request = AsyncMock(return_value={"item": item})  # type: ignore[method-assign]
    details = await provider.streaming_manager.get_stream_details("TR:1")
    assert details.data["encoding"] == "aacplus"


async def test_a_malformed_response_does_not_expose_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aiohttp names the signed URL in this error, and the text reaches the user."""
    error = aiohttp.InvalidURL("https://audio/?token=secret-sig")
    broken = _StreamResponse(206, [error], headers={"Content-Range": "bytes 0-79/160"})
    provider, _, details, _ = _encrypted_stream(monkeypatch, [broken])
    with pytest.raises(AudioError) as exc_info:
        await _read(provider, details)
    assert "secret-sig" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ or exc_info.value.__context__ is None


@pytest.mark.parametrize("error", [aiohttp.ConnectionTimeoutError, aiohttp.ClientPayloadError])
async def test_exhausted_retries_do_not_expose_the_url(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """Core logs the deepest cause of an error, and aiohttp names the URL in some of them."""
    drops = [
        _StreamResponse(206, [error("timeout to https://audio/?token=secret-sig")])
        for _ in range(7)
    ]
    provider, _, details, _ = _encrypted_stream(monkeypatch, drops)
    with pytest.raises(AudioError) as exc_info:
        await _read(provider, details)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ or exc_info.value.__context__ is None
    assert "secret-sig" not in str(exc_info.value)


@pytest.mark.parametrize("status", [200, 204, 206, 416])
async def test_a_size_named_by_a_dropped_response_counts(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """The answer after the drop cannot end the track short of the size the first one named."""
    dropped = _StreamResponse(
        206,
        [_CIPHER[:40], aiohttp.ClientPayloadError("drop")],
        headers={"Content-Range": "bytes 0-79/160"},
    )
    answers = [_StreamResponse(status) for _ in range(7)]
    provider, _, details, _ = _encrypted_stream(monkeypatch, [dropped, *answers])
    with pytest.raises(AudioError):
        await _read(provider, details)


async def test_drops_do_not_use_up_the_busy_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection that was dropped before still gets its 503 retried."""
    drops = [_StreamResponse(206, [aiohttp.ClientPayloadError("drop")]) for _ in range(3)]
    provider, _, details, _ = _encrypted_stream(
        monkeypatch, [*drops, _StreamResponse(503), _part(0, 80), _part(80, 160)]
    )
    assert await _read(provider, details) == _PLAIN


async def test_a_full_window_renews_the_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drops spread over a track must not add up."""
    responses: list[_StreamResponse] = []
    for start in (0, 80):
        responses += [_StreamResponse(206, [aiohttp.ClientPayloadError("x")]) for _ in range(5)]
        responses.append(_part(start, start + 80))
    provider, _, details, _ = _encrypted_stream(monkeypatch, responses)
    assert await _read(provider, details) == _PLAIN


async def test_a_violation_while_refreshing_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user is pointed at the takeover button mid-track too."""
    provider, _, details, _ = _encrypted_stream(monkeypatch, [_StreamResponse(403)])
    provider._api_request = AsyncMock(  # type: ignore[method-assign]
        side_effect=StreamViolationError("STREAM_VIOLATION")
    )
    with pytest.raises(AudioError, match="Take over stream"):
        await _read(provider, details)


async def test_time_spent_playing_is_not_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream waits for the player most of the time, and a retry late in a track is fine."""
    provider, _, details, sleep = _encrypted_stream(
        monkeypatch, [_part(0, 80), _StreamResponse(503), _part(80, 160)]
    )
    received = b""
    async for chunk in provider.get_audio_stream(details):
        received += chunk
        await asyncio.sleep(100)
    assert received == _PLAIN
    assert [call.args[0] for call in sleep.await_args_list] == [100, 2.0, 100]
