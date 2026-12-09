"""Tests for reading a legacy Shoutcast stream, with its ICY metadata blocks inline."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError, InvalidDataError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.radio import RadioStreams
from music_assistant.helpers.audio import HTTP_HEADERS

_LOGGER = logging.getLogger(__name__)
_URL = "http://shoutcast.example.test:8000/stream?sid=1"
_HEADER = b"ICY 200 OK\r\nicy-name: Test Radio\r\nicy-metaint: 4\r\n\r\n"


def _meta_block(text: bytes) -> bytes:
    """Return an ICY metadata block: its length in 16-byte units, then the padded text."""
    units = -(-len(text) // 16)
    return bytes([units]) + text.ljust(units * 16, b"\0")


class _FakeReader:
    """Stand-in for an asyncio StreamReader over a fixed byte stream."""

    def __init__(self, data: bytes, error: Exception | None = None) -> None:
        self._data = data
        # raised once the data is read, instead of the end of the stream
        self._error = error

    async def readline(self) -> bytes:
        end = self._data.find(b"\n") + 1 or len(self._data)
        line, self._data = self._data[:end], self._data[end:]
        return line

    async def readexactly(self, n: int) -> bytes:
        if len(self._data) < n:
            if self._error is not None:
                raise self._error
            partial, self._data = self._data, b""
            raise asyncio.IncompleteReadError(partial, n)
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk


class _FakeWriter:
    """Stand-in for an asyncio StreamWriter that records what is sent."""

    def __init__(self) -> None:
        self.sent = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.sent += data

    async def drain(self) -> None:
        return

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return


def _serve(
    monkeypatch: pytest.MonkeyPatch, data: bytes, error: Exception | None = None
) -> tuple[_FakeWriter, list[tuple[Any, ...]]]:
    """Answer the next connection with the given bytes; return its writer and the connects."""
    writer = _FakeWriter()
    connects: list[tuple[Any, ...]] = []

    async def _open_connection(*args: Any) -> tuple[_FakeReader, _FakeWriter]:
        connects.append(args)
        return _FakeReader(data, error), writer

    monkeypatch.setattr(asyncio, "open_connection", _open_connection)
    return writer, connects


def _streamdetails() -> StreamDetails:
    return StreamDetails(
        provider="test_provider",
        item_id="radio1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.SHOUTCAST,
        path=_URL,
    )


async def _read_all(
    radio: RadioStreams, streamdetails: StreamDetails, chunks: list[bytes] | None = None
) -> list[bytes]:
    """Read the stream to its end; return the chunks, also collected in the given list."""
    chunks = [] if chunks is None else chunks
    async for chunk in radio.get_shoutcast_stream(_URL, streamdetails):
        chunks.append(chunk)
    return chunks


@pytest.mark.asyncio
async def test_shoutcast_stream_yields_the_audio_without_the_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio between the metadata blocks comes out, the blocks and their length bytes not."""
    data = (
        _HEADER
        + b"AAAA"
        + b"\x00"
        + b"BBBB"
        + _meta_block(b"StreamTitle='Some Station Jingle';")
        + b"CCCC"
        + b"\x00"
    )
    writer, connects = _serve(monkeypatch, data)

    chunks = await _read_all(RadioStreams(MagicMock(), _LOGGER), _streamdetails())

    assert chunks == [b"AAAA", b"BBBB", b"CCCC"]
    assert connects == [("shoutcast.example.test", 8000)]
    assert writer.sent == (
        b"GET /stream?sid=1 HTTP/1.1\r\n"
        b"Host: shoutcast.example.test\r\n"
        + f"User-Agent: {HTTP_HEADERS['User-Agent']}\r\n".encode()
        + b"Icy-MetaData: 1\r\n\r\n"
    )
    assert writer.closed


@pytest.mark.asyncio
async def test_shoutcast_stream_hands_on_a_title_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new StreamTitle in a metadata block becomes the title of the stream."""
    data = (
        _HEADER
        + b"AAAA"
        + _meta_block(b"StreamTitle='Daft Punk - One More Time';")
        + b"BBBB"
        + _meta_block(b"StreamTitle='Air - Kelly Watch the Stars';")
        + b"CCCC"
    )
    _serve(monkeypatch, data)
    mass = MagicMock()
    mass.metadata.normalize_radio_artist_name.side_effect = lambda artist: artist
    streamdetails = _streamdetails()
    titles: list[str | None] = []

    async for _chunk in RadioStreams(mass, _LOGGER).get_shoutcast_stream(_URL, streamdetails):
        titles.append(streamdetails.stream_title)

    # the title of a block is there once the audio after it is read
    assert titles == [None, "Daft Punk - One More Time", "Air - Kelly Watch the Stars"]
    assert streamdetails.stream_metadata is not None
    assert streamdetails.stream_metadata.artist == "Air"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail",
    [b"AA", b"\x02StreamTitle="],
    ids=["mid-audio", "mid-metadata"],
)
async def test_shoutcast_stream_ends_when_the_server_closes(
    monkeypatch: pytest.MonkeyPatch, tail: bytes
) -> None:
    """A server that closes the connection ends the stream without an error."""
    writer, connects = _serve(monkeypatch, _HEADER + b"AAAA" + b"\x00" + b"BBBB" + tail)

    chunks = await _read_all(RadioStreams(MagicMock(), _LOGGER), _streamdetails())

    assert chunks == [b"AAAA", b"BBBB"]
    assert len(connects) == 1
    assert writer.closed


@pytest.mark.asyncio
async def test_shoutcast_stream_raises_a_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read error other than the end of the stream is raised, after the audio before it."""
    writer, _ = _serve(monkeypatch, _HEADER + b"AAAA" + b"\x00", ConnectionResetError())
    chunks: list[bytes] = []

    with pytest.raises(ConnectionResetError):
        await _read_all(RadioStreams(MagicMock(), _LOGGER), _streamdetails(), chunks)

    assert chunks == [b"AAAA"]
    assert writer.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 200 OK\r\nicy-metaint: 4\r\n\r\nAAAA",
        b"ICY 200 OK\r\nicy-name: Test Radio\r\n\r\nAAAA",
        b"ICY 200 OK\r\nicy-metaint: often\r\n\r\nAAAA",
    ],
    ids=["no-icy-response", "no-metaint", "invalid-metaint"],
)
async def test_shoutcast_stream_refuses_a_response_it_can_not_read(
    monkeypatch: pytest.MonkeyPatch, response: bytes
) -> None:
    """A response that is no Shoutcast stream with a metadata interval yields no audio."""
    writer, _ = _serve(monkeypatch, response)

    with pytest.raises(InvalidDataError):
        await _read_all(RadioStreams(MagicMock(), _LOGGER), _streamdetails())

    assert writer.closed


@pytest.mark.asyncio
async def test_shoutcast_stream_fails_when_it_can_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station that can not be reached raises an AudioError."""

    async def _refuse(*_args: Any) -> tuple[_FakeReader, _FakeWriter]:
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", _refuse)

    with pytest.raises(AudioError):
        await _read_all(RadioStreams(MagicMock(), _LOGGER), _streamdetails())
