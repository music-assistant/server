"""Tests for the stream format the Roku app is told for the stream it plays."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackQuality
from tests.providers.roku_media_assistant.test_app_ids import (
    MEDIA_ASSISTANT,
    PLAYER_ID,
    _make_player,
    _media,
)


@pytest.mark.parametrize("codec", ["wav", "flac", "mp3"])
async def test_the_app_is_told_the_codec_of_the_stream(codec: str) -> None:
    """The app gets the codec of the stream, when it is in front, launched and for the next item."""
    url = f"http://192.0.2.10:8097/single/session/queue/item/{PLAYER_ID}.{codec}"
    in_front = _make_player("dev", in_front="dev")
    cast("AsyncMock", in_front.mass.streams.resolve_stream_url).return_value = url
    await in_front.play_media(_media())
    await in_front.enqueue_next_media(_media())
    launched = _make_player(MEDIA_ASSISTANT)
    cast("AsyncMock", launched.mass.streams.resolve_stream_url).return_value = url
    await launched.play_media(_media())

    payloads = [call.args[0] for call in cast("AsyncMock", in_front.roku_input).await_args_list]
    payloads += [call.args[1] for call in cast("AsyncMock", launched.roku.launch).await_args_list]
    assert [payload["songFormat"] for payload in payloads] == [codec] * 3


@pytest.mark.parametrize(
    ("picked", "codec"),
    [
        (None, ContentType.FLAC),
        (PlaybackQuality.LOSSLESS_UNCOMPRESSED, ContentType.WAV),
        (PlaybackQuality.LOSSLESS_COMPRESSED, ContentType.FLAC),
        (PlaybackQuality.COMPRESSED, ContentType.MP3),
    ],
)
def test_a_roku_plays_flac_unless_another_level_is_picked(
    picked: PlaybackQuality | None, codec: ContentType
) -> None:
    """Without a picked playback quality a Roku is streamed in FLAC, and a picked one is kept."""
    player = _make_player(MEDIA_ASSISTANT)
    stored = {CONF_PLAYBACK_QUALITY: picked}
    cast("MagicMock", player._config).get_value.side_effect = stored.get

    assert player.output_codec == codec
