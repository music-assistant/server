"""
Tests for the audio overlay on the stream of a single queue item.

Among the streams of single items only a radio station carries the overlay of its queue (see
`overlay_mixed_in`): its audio goes out mixed with the overlay, and the processing details of
the item say so.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, MagicMock, patch

from music_assistant_models.enums import MediaType

from music_assistant.constants import IcyMetadata
from tests.controllers.streams.route_rig import PCM_16, SingleItemRig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

STATION = b"the audio of the station"
MIXED = b"mixed with the overlay"


async def _station(**_kwargs: Any) -> AsyncGenerator[bytes]:
    """Yield the audio of the station."""
    yield STATION


async def _overlay_mixed(
    _queue: Any, audio: AsyncGenerator[bytes], _pcm_format: Any
) -> AsyncGenerator[bytes]:
    """Mark the audio as mixed with the overlay, and pass it on."""
    yield MIXED
    async with aclosing(audio):
        async for chunk in audio:
            yield chunk


async def _encoded(audio_input: AsyncGenerator[bytes], **_kwargs: Any) -> AsyncGenerator[bytes]:
    """Pass the audio to encode on as it is."""
    async with aclosing(audio_input):
        async for chunk in audio_input:
            yield chunk


async def test_a_radio_station_goes_out_mixed_with_the_overlay_of_its_queue() -> None:
    """The audio of the station passes the overlay mix, and its processing details say so."""
    rig = SingleItemRig(b"", duration=0, media_type=MediaType.RADIO)
    rig.player.requires_content_length = False
    rig.player.icy_metadata = IcyMetadata.DISABLED
    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_station)
    rig.ctrl.audio.get_overlay_mixed_stream = MagicMock(side_effect=_overlay_mixed)

    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoded):
        _resp, body = await rig.fetch()

    assert body == MIXED + STATION
    rig.ctrl.audio.get_overlay_mixed_stream.assert_called_once_with(
        rig.queue_data.queue, ANY, PCM_16
    )
    context = rig.ctrl._update_audio_processing_context.call_args.kwargs
    assert context["overlay_enabled"] is True
