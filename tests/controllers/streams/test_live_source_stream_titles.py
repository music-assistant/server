"""
Tests for the titles the stream of a live source carries, as the ICY metadata setting says.

A live source (AirPlay, Spotify Connect, ...) is one stream without an end, so a player can only
learn what it plays from metadata inside the stream (ICY), as with a radio station.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.streams import controller as controller_mod
from tests.common import pass_live_dsp_through
from tests.controllers.streams.test_audio_source_route import _controller, _session

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession

BASIC_INTERVAL = 16384
FULL_INTERVAL = 256000
AUDIO = b"a" * (2 * BASIC_INTERVAL + 1000)
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
MP3_FORMAT = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16, channels=2)


def _block(title: str) -> bytes:
    """Return the ICY metadata block a title is framed in."""
    metadata = f"StreamTitle='{title}';".encode()
    padded = metadata.ljust(-(-len(metadata) // 16) * 16, b"\x00")
    return bytes([len(padded) // 16]) + padded


async def _serve(
    monkeypatch: pytest.MonkeyPatch,
    session: AudioSourceSession,
    *,
    icy_metadata: IcyMetadata = IcyMetadata.BASIC,
    asks_for_metadata: bool = True,
    audio: bytes = AUDIO,
    on_chunk: Any = None,
) -> tuple[dict[str, str], bytes]:
    """
    Prepare the stream of a live source as an MP3 and return its headers and its body.

    :param monkeypatch: The fixture that stands in for the encoder and the response.
    :param session: The session whose source is streamed.
    :param icy_metadata: The ICY metadata setting of the player.
    :param asks_for_metadata: Whether the player asks for metadata in the stream.
    :param audio: The audio the encoder hands over.
    :param on_chunk: Called with the number of a chunk before the encoder hands it over.
    """
    ctrl, _provider, player, _store = _controller(session)
    player.icy_metadata = icy_metadata
    player.requires_content_length = False
    player.live_stream_head_start.return_value = None
    player.group_members = []
    ctrl.audio = MagicMock()
    ctrl.audio.select_pcm_format = AsyncMock(return_value=PCM_FORMAT)
    ctrl.audio.get_output_format = AsyncMock(return_value=MP3_FORMAT)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    response = MagicMock()
    response.prepare = AsyncMock()
    stream_response = MagicMock(return_value=response)
    monkeypatch.setattr(web, "StreamResponse", stream_response)

    async def _encoded_audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        for number, start in enumerate(range(0, len(audio), 10000)):
            if on_chunk:
                on_chunk(number)
            yield audio[start : start + 10000]

    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream", _encoded_audio
    )
    request = SimpleNamespace(
        match_info={"fmt": "mp3"},
        headers={"Icy-MetaData": "1"} if asks_for_metadata else {},
    )

    resp, audio_bytes = await ctrl._live_sources._prepare_audio_source_stream(
        request, player, session, MagicMock(), "tok-1"
    )

    assert resp is response
    body = b"".join([chunk async for chunk in audio_bytes])
    return stream_response.call_args.kwargs["headers"], body


async def test_a_live_source_carries_the_title_it_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The artist and title the source reports are framed in, and the source keeps its name."""
    session = _session()
    session.stream_metadata = StreamMetadata(title="Song", artist="Band")

    headers, body = await _serve(monkeypatch, session)

    assert headers["icy-metaint"] == str(BASIC_INTERVAL)
    assert headers["icy-name"] == "Spotify Connect"
    block = _block("Band - Song")
    assert body == (
        AUDIO[:BASIC_INTERVAL]
        + block
        + AUDIO[BASIC_INTERVAL : 2 * BASIC_INTERVAL]
        + block
        + AUDIO[2 * BASIC_INTERVAL :]
    )


async def test_the_full_setting_adds_the_cover_art_of_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The url of the image the source reports goes out next to the title."""
    session = _session()
    session.stream_metadata = StreamMetadata(title="Song", image_url="http://image/cover.jpg")

    audio = b"a" * (FULL_INTERVAL + 1000)
    headers, body = await _serve(monkeypatch, session, icy_metadata=IcyMetadata.FULL, audio=audio)

    assert headers["icy-metaint"] == str(FULL_INTERVAL)
    block = controller_mod._icy_block("Song", "http://image/cover.jpg")
    assert b"StreamURL='http://image/cover.jpg'" in block
    assert body == audio[:FULL_INTERVAL] + block + audio[FULL_INTERVAL:]


async def test_the_title_follows_the_track_the_source_reports_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each block shows what the source reports at the moment it is sent."""
    session = _session()
    session.stream_metadata = StreamMetadata(title="First")

    def _next_track(number: int) -> None:
        # the chunk that ends past the second interval comes after a track change
        if number == 3:
            session.stream_metadata = StreamMetadata(title="Second", artist="Band")

    _headers, body = await _serve(monkeypatch, session, on_chunk=_next_track)

    assert body == (
        AUDIO[:BASIC_INTERVAL]
        + _block("First")
        + AUDIO[BASIC_INTERVAL : 2 * BASIC_INTERVAL]
        + _block("Band - Second")
        + AUDIO[2 * BASIC_INTERVAL :]
    )


@pytest.mark.parametrize(
    "stream_metadata", [None, StreamMetadata(title="")], ids=["no_metadata", "no_title"]
)
async def test_a_source_that_reports_no_title_shows_its_name(
    monkeypatch: pytest.MonkeyPatch, stream_metadata: StreamMetadata | None
) -> None:
    """Until the source reports a title, the stream shows the name of the source."""
    session = _session()
    session.stream_metadata = stream_metadata

    _headers, body = await _serve(monkeypatch, session)

    assert body[BASIC_INTERVAL:].startswith(_block("Spotify Connect"))


@pytest.mark.parametrize(
    ("icy_metadata", "asks_for_metadata"),
    [(IcyMetadata.DISABLED, True), (IcyMetadata.BASIC, False)],
    ids=["setting_off", "player_does_not_ask"],
)
async def test_a_live_source_without_titles_is_the_audio_alone(
    monkeypatch: pytest.MonkeyPatch, icy_metadata: IcyMetadata, asks_for_metadata: bool
) -> None:
    """A player with the setting off, or that does not ask, gets the audio untouched."""
    session = _session()
    session.stream_metadata = StreamMetadata(title="Song", artist="Band")

    headers, body = await _serve(
        monkeypatch,
        session,
        icy_metadata=icy_metadata,
        asks_for_metadata=asks_for_metadata,
    )

    assert "icy-metaint" not in headers
    assert headers["icy-name"] == "Spotify Connect"
    assert body == AUDIO


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        ("Don't Stop", "Don't Stop"),
        ("Song';StreamUrl='http://elsewhere", "Song'StreamUrl='http://elsewhere"),
        ("Song'';;", "Song''"),
        ("Line\none\r\x00", "Lineone"),
    ],
    ids=["apostrophe", "field_end", "repeated_field_end", "control_characters"],
)
def test_a_title_cannot_end_its_field_early(title: str, shown: str) -> None:
    """A title the sender sets keeps its apostrophes, but cannot end its field or break lines."""
    assert controller_mod._icy_block(title) == _block(shown)


def test_a_long_title_is_cut_to_fit_the_length_byte() -> None:
    """However long the title and the url, the block stays within what its length byte tells."""
    block = controller_mod._icy_block("é" * 5000, "http://image/" + "x" * 5000)

    assert len(block) == 1 + block[0] * 16
    assert block[1:].rstrip(b"\x00").decode().startswith("StreamTitle='éé")
