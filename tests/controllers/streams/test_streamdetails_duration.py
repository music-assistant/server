"""Tests that stream details and their queue item take each other's duration as it is."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

INSTANCE = "tidal--abc"
ITEM_ID = "79280548"
FLAC = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16)


def _queue_item(duration: float) -> QueueItem:
    """Build a queue item playing a track of the given duration, 0 for an unknown one."""
    track = Track(
        item_id=ITEM_ID,
        provider=INSTANCE,
        name="15 Step",
        duration=duration,
        provider_mappings={
            ProviderMapping(
                item_id=ITEM_ID,
                provider_domain="tidal",
                provider_instance=INSTANCE,
                audio_format=FLAC,
            )
        },
    )
    return QueueItem(
        queue_id="q1",
        queue_item_id="qi1",
        name=track.name,
        duration=duration or None,
        media_item=track,
    )


def _audio(stream_duration: float | None) -> StreamsAudio:
    """Build a StreamsAudio whose only provider declares the given duration on its streams."""

    async def _get_stream_details(_item_id: str, media_type: MediaType) -> StreamDetails:
        return StreamDetails(
            provider=INSTANCE,
            item_id=ITEM_ID,
            audio_format=FLAC,
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path="http://localhost/track.flac",
            duration=stream_duration,
        )

    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = INSTANCE
    provider.domain = "tidal"
    provider.available = True
    provider.is_streaming_provider = True
    provider.stream_format_supersedes_catalog = False
    provider.get_stream_details = _get_stream_details
    mass = MagicMock()
    mass.get_provider.side_effect = lambda instance, **_kwargs: (
        provider if instance == INSTANCE else None
    )
    mass.providers = [provider]
    mass.player_queues.queue_data_or_none.return_value = None
    mass.webserver.auth.get_user = AsyncMock(return_value=None)
    set_music_source_access(mass, {INSTANCE: None})
    mass.streams.get_config_value.return_value = -17
    mass.streams.audio.queue_channel_count.return_value = 2
    return StreamsAudio(mass)


@pytest.mark.parametrize("duration", [237.561, 237])
async def test_stream_details_without_a_duration_take_that_of_the_item(duration: float) -> None:
    """The duration of the media item reaches the stream details with its fraction."""
    queue_item = _queue_item(duration)

    streamdetails = await _audio(None).get_stream_details(queue_item=queue_item)

    assert streamdetails.duration == duration
    assert type(streamdetails.duration) is type(duration)


@pytest.mark.parametrize("duration", [237.561, 237])
async def test_queue_item_without_a_duration_takes_that_of_the_stream_details(
    duration: float,
) -> None:
    """The duration a provider declares on its stream reaches the queue item with its fraction."""
    queue_item = _queue_item(0)

    await _audio(duration).get_stream_details(queue_item=queue_item)

    assert queue_item.duration == duration
    assert type(queue_item.duration) is type(duration)
