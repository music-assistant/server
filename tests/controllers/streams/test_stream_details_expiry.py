"""Tests for opening the source of a queue item whose stored stream details have expired."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import AudioError, MediaNotFoundError, RateLimited

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from tests.controllers.streams.test_source_failure_report import PCM_FORMAT, SESSION
from tests.controllers.streams.test_stream_capacity import (
    BUSY_INSTANCE,
    FALLBACK_INSTANCE,
    ITEM_ID,
    _mapping,
    _mass,
    _music_provider,
    _queue_item,
    _streamdetails,
)

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails

INSTANCE = FALLBACK_INSTANCE
# what some providers put on the stream details is not the id the item was asked for with
STREAM_ID = "stream-of-item-1"
FRESH_PATH = "http://test.invalid/fresh.flac"


@pytest.fixture
def get_buffer(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stand in for the opening of a source."""
    opened = AsyncMock(return_value=MagicMock(spec=AudioBuffer))
    monkeypatch.setattr(AudioBuffer, "get_buffer", opened)
    return opened


def _details(path: str, age: float = 0) -> StreamDetails:
    """Build stream details that were fetched the given number of seconds ago."""
    details = _streamdetails(INSTANCE)
    details.item_id = STREAM_ID
    details.path = path
    details.created_at = time.time() - age
    return details


def _rig(stored: StreamDetails) -> tuple[StreamsAudio, MagicMock, MagicMock]:
    """Return the audio controller, a queue item with the stored details, and its provider."""
    provider = _music_provider(INSTANCE, has_slot=True)
    provider.get_stream_details = AsyncMock(side_effect=lambda *_args: _details(FRESH_PATH))
    audio = StreamsAudio(_mass({INSTANCE: provider}))
    audio.mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    queue_item = _queue_item(_mapping(INSTANCE))
    queue_item.streamdetails = stored
    return audio, queue_item, provider  # type: ignore[return-value]


async def test_expired_details_are_fetched_again_once_and_keep_what_the_core_set(
    get_buffer: AsyncMock,
) -> None:
    """A source opens with the fresh url, at the loudness, gain and start position it had."""
    stored = _details("http://test.invalid/expired.mp3", age=601)
    kept = {
        "loudness": -9.5,
        "loudness_album": -8.0,
        "prefer_album_loudness": True,
        "volume_normalization_gain_correct": -7.5,
        "seek_position": 12.5,
        "fade_in": True,
        "duration": 29.731,
        "seconds_streamed": 20.0,
    }
    for name, value in kept.items():
        setattr(stored, name, value)
    audio, queue_item, provider = _rig(stored)
    item_gain = audio.item_gains.get_or_create(stored, -7.5, None)

    await audio.get_audio_buffer(queue_item, seek_position_ms=25_000)
    await audio.get_audio_buffer(queue_item, seek_position_ms=25_000)

    provider.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)
    opened = get_buffer.await_args_list[0].kwargs["streamdetails"]
    assert opened is queue_item.streamdetails is stored
    assert opened.path == FRESH_PATH
    assert {name: getattr(opened, name) for name in kept} == kept
    assert audio.item_gains.get(opened) is item_gain


@pytest.mark.parametrize(("age", "buffered"), [(599, False), (601, True)])
async def test_details_that_still_serve_are_not_fetched_again(
    get_buffer: AsyncMock, age: float, buffered: bool
) -> None:
    """Details that are still valid, or an item that plays from its buffer, ask for nothing."""
    stored = _details("http://test.invalid/stored.mp3", age=age)
    if buffered:
        stored.buffer = MagicMock(spec=AudioBuffer, has_error=False)
        stored.buffer.is_valid.return_value = True
    audio, queue_item, provider = _rig(stored)

    await audio.get_audio_buffer(queue_item)

    provider.get_stream_details.assert_not_awaited()
    assert get_buffer.await_args_list[0].kwargs["streamdetails"] is stored


async def test_a_failed_buffer_does_not_keep_expired_details(get_buffer: AsyncMock) -> None:
    """A buffer whose source failed is opened anew, so its expired details are fetched again."""
    stored = _details("http://test.invalid/expired.mp3", age=601)
    stored.buffer = MagicMock(spec=AudioBuffer, has_error=True)
    stored.buffer.is_valid.return_value = True
    audio, queue_item, provider = _rig(stored)

    await audio.get_audio_buffer(queue_item)

    provider.get_stream_details.assert_awaited_once()
    assert get_buffer.await_args_list[0].kwargs["streamdetails"].path == FRESH_PATH


async def test_another_source_takes_over_when_the_expired_one_is_gone(
    get_buffer: AsyncMock,
) -> None:
    """Details of another source replace the expired ones, loudness included."""
    stored = _streamdetails(BUSY_INSTANCE)
    stored.created_at -= 601
    stored.loudness = -9.5
    stored.seek_position = 12.5
    audio, queue_item, _provider = _rig(stored)

    await audio.get_audio_buffer(queue_item, seek_position_ms=25_000)

    opened = get_buffer.await_args_list[0].kwargs["streamdetails"]
    assert opened is queue_item.streamdetails
    assert (opened.provider, opened.loudness, opened.seek_position) == (INSTANCE, None, 12.5)


@pytest.mark.parametrize("raise_on_error", [True, False])
@pytest.mark.parametrize(
    "error",
    [
        MediaNotFoundError("gone"),
        RateLimited("later"),
        AudioError("no rights"),
        aiohttp.ClientError("connection lost"),
    ],
)
async def test_a_failed_refresh_counts_as_a_failure_of_the_source(
    get_buffer: AsyncMock, error: Exception, raise_on_error: bool
) -> None:
    """The item is reported as failed, and the error is raised only to a caller that asks."""
    stored = _details("http://test.invalid/expired.mp3", age=601)
    audio, queue_item, provider = _rig(stored)
    provider.get_stream_details.side_effect = error
    stream = audio.get_queue_item_stream(
        queue_item, PCM_FORMAT, raise_on_error=raise_on_error, session_id=SESSION
    )

    if raise_on_error:
        with pytest.raises(AudioError):
            await anext(stream)
    else:
        assert [chunk async for chunk in stream] == []

    provider.get_stream_details.assert_awaited_once()
    get_buffer.assert_not_awaited()
    assert queue_item.streamdetails is stored
    assert stored.stream_error is True
    audio.mass.player_queues.report_source_failure.assert_called_once_with(queue_item, SESSION)  # type: ignore[attr-defined]
