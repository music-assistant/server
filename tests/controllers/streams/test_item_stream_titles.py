"""
Tests for the titles the stream of a queue carries, as the ICY metadata setting says.

A radio station and a queue in flow mode are one stream without an end, so a player can only
learn what plays from metadata inside the stream (ICY).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from music_assistant_models.enums import MediaType
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import ATTR_SHOWN_AS, MASS_LOGO_ONLINE, IcyMetadata
from music_assistant.controllers.streams import controller as controller_mod
from tests.controllers.streams.route_rig import (
    FakeStreamResponse,
    flow_handler_stopping_at_encode,
    single_item_handler_stopping_early,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

BASIC_INTERVAL = 16384
FULL_INTERVAL = 256000
AUDIO = b"a" * (FULL_INTERVAL + 1000)
IMAGE_URL = "http://image/cover.jpg"


class _RecordingStreamResponse(FakeStreamResponse):
    """Keep the headers and the body the handler answers with."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.headers: dict[str, str] = kwargs["headers"]
        self.body = b""

    async def write(self, chunk: bytes) -> None:
        """Keep a written chunk."""
        self.body += chunk


def _framed(metadata: bytes, interval: int) -> bytes:
    """
    Return the audio with a metadata block after every full interval.

    :param metadata: The metadata in each block.
    :param interval: The number of audio bytes between two blocks.
    """
    padded = metadata.ljust(-(-len(metadata) // 16) * 16, b"\x00")
    block = bytes([len(padded) // 16]) + padded
    return block.join(AUDIO[start : start + interval] for start in range(0, len(AUDIO), interval))


async def _serve_item(
    monkeypatch: pytest.MonkeyPatch,
    media_type: MediaType,
    *,
    icy_metadata: IcyMetadata,
    asks_for_metadata: bool = True,
    shown_as: str | None = None,
) -> _RecordingStreamResponse:
    """
    Serve one queue item over the single item route and return the answer.

    :param monkeypatch: The fixture that stands in for the encoder and the response.
    :param media_type: The media type of the queue item.
    :param icy_metadata: The ICY metadata setting of the player.
    :param asks_for_metadata: Whether the player asks for metadata in the stream.
    :param shown_as: The title that hides what the queue item is, if any.
    """
    controller, request, _ = single_item_handler_stopping_early(
        is_realtime=True, capture_ffmpeg=monkeypatch
    )
    controller._active_output_streams = 0
    controller._audio_analysis = MagicMock()
    controller._audio_analysis.shown_stream_metadata.return_value = StreamMetadata(
        title="Song", artist="Band"
    )
    protocol = controller.mass.players.get_output_protocol.return_value
    protocol.icy_metadata = icy_metadata
    queue_item = controller.mass.player_queues.get_item.return_value
    queue_item.media_type = media_type
    queue_item.image = SimpleNamespace(path=IMAGE_URL)
    if shown_as:
        queue_item.extra_attributes[ATTR_SHOWN_AS] = shown_as
    # the queue still plays another item, as when a player fetches its next item ahead
    controller.mass.player_queues.get.return_value.current_item = SimpleNamespace(
        name="Other", streamdetails=None, image=None
    )
    request.headers = {"Icy-MetaData": "1"} if asks_for_metadata else {}

    async def _encoded_audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield AUDIO[:10000]
        yield AUDIO[10000:]

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _encoded_audio)
    monkeypatch.setattr(
        controller_mod,
        "web",
        SimpleNamespace(StreamResponse=_RecordingStreamResponse, HTTPNotFound=web.HTTPNotFound),
    )

    response = await controller.serve_queue_item_stream(request)

    assert isinstance(response, _RecordingStreamResponse)
    return response


@pytest.mark.parametrize(
    ("icy_metadata", "interval", "metadata"),
    [
        (IcyMetadata.BASIC, BASIC_INTERVAL, b"StreamTitle='Band - Song';"),
        (
            IcyMetadata.FULL,
            FULL_INTERVAL,
            f"StreamTitle='Band - Song';StreamURL='{IMAGE_URL}'".encode(),
        ),
    ],
)
async def test_a_radio_station_carries_its_titles_as_the_setting_says(
    monkeypatch: pytest.MonkeyPatch, icy_metadata: IcyMetadata, interval: int, metadata: bytes
) -> None:
    """The title of what the station plays is framed in, with the image when set to full."""
    response = await _serve_item(monkeypatch, MediaType.RADIO, icy_metadata=icy_metadata)

    assert response.headers["icy-metaint"] == str(interval)
    # the name of the item itself, not the one of the server
    assert response.headers["icy-name"] == "Track"
    assert response.body == _framed(metadata, interval)


async def test_the_stream_of_a_hidden_item_names_only_its_other_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the titles in the stream nor its headers tell what the item is."""
    response = await _serve_item(
        monkeypatch, MediaType.RADIO, icy_metadata=IcyMetadata.FULL, shown_as="Music Quiz"
    )

    assert response.headers["icy-name"] == "Music Quiz"
    metadata = f"StreamTitle='Music Quiz';StreamURL='{MASS_LOGO_ONLINE}'".encode()
    assert response.body == _framed(metadata, FULL_INTERVAL)


@pytest.mark.parametrize(
    ("media_type", "icy_metadata", "asks_for_metadata"),
    [
        (MediaType.TRACK, IcyMetadata.BASIC, True),
        (MediaType.RADIO, IcyMetadata.DISABLED, True),
        (MediaType.RADIO, IcyMetadata.BASIC, False),
    ],
    ids=["a_track", "setting_off", "player_does_not_ask"],
)
async def test_a_stream_without_titles_is_the_audio_alone(
    monkeypatch: pytest.MonkeyPatch,
    media_type: MediaType,
    icy_metadata: IcyMetadata,
    asks_for_metadata: bool,
) -> None:
    """A track, a player with the setting off and one that does not ask get no titles."""
    response = await _serve_item(
        monkeypatch, media_type, icy_metadata=icy_metadata, asks_for_metadata=asks_for_metadata
    )

    assert "icy-metaint" not in response.headers
    assert response.body == AUDIO


@pytest.mark.parametrize(
    ("icy_metadata", "interval", "metadata"),
    [
        (IcyMetadata.DISABLED, None, b""),
        (IcyMetadata.BASIC, BASIC_INTERVAL, b"StreamTitle='Track';"),
        (
            IcyMetadata.FULL,
            FULL_INTERVAL,
            f"StreamTitle='Track';StreamURL='{IMAGE_URL}'".encode(),
        ),
    ],
)
async def test_a_flow_stream_carries_its_titles_as_the_setting_says(
    monkeypatch: pytest.MonkeyPatch,
    icy_metadata: IcyMetadata,
    interval: int | None,
    metadata: bytes,
) -> None:
    """A queue in flow mode follows the same setting as a radio station."""
    controller, request, _ = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    controller._audio_analysis = MagicMock()
    controller._audio_analysis.shown_stream_metadata.return_value = None
    controller.mass.players.get_output_protocol.return_value.icy_metadata = icy_metadata
    queue = controller.mass.player_queues.get.return_value
    queue.current_item.image = SimpleNamespace(path=IMAGE_URL)
    request.headers = {"Icy-MetaData": "1"}

    async def _encoded_audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield AUDIO

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _encoded_audio)
    monkeypatch.setattr(
        controller_mod,
        "web",
        SimpleNamespace(StreamResponse=_RecordingStreamResponse, HTTPNotFound=web.HTTPNotFound),
    )

    response = await controller.serve_queue_flow_stream(request)

    assert response.headers.get("icy-metaint") == (str(interval) if interval else None)
    assert response.body == (_framed(metadata, interval) if interval else AUDIO)
