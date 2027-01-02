"""Tests for the playback start and end reports a queue item stream sends to its provider."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, Coroutine
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from music_assistant_models.enums import ContentType, MediaType, ProviderType
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.models.music_provider import MusicProvider
from tests.controllers.streams.transition_rig import (
    STANDARD_CROSSFADE_DURATION,
    TEST_PCM_FORMAT,
    flow_queue_item,
    two_track_flow_audio,
)

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    codec_type=ContentType.PCM_S16LE,
    sample_rate=44100,
    bit_depth=16,
    channels=2,
)
# one second of audio per chunk
CHUNK = b"\x00" * PCM_FORMAT.pcm_sample_size
# the tracks of the flow stream tests, and the byte all audio of each track consists of
FLOW_TRACK_SECONDS = 40
FIRST_TRACK_BYTE = 0x11
SECOND_TRACK_BYTE = 0x22


@pytest.fixture
def audio(monkeypatch: pytest.MonkeyPatch) -> tuple[StreamsAudio, MagicMock]:
    """Build a StreamsAudio serving three seconds of audio from a fake buffer."""

    class _FakeBuffer:
        has_error = False
        pcm_format = PCM_FORMAT

        @classmethod
        async def get_buffer(cls, **_kwargs: Any) -> _FakeBuffer:
            return cls()

        async def get_stream(self, **_kwargs: Any) -> AsyncGenerator[bytes]:
            for _ in range(3):
                yield CHUNK

    monkeypatch.setattr(audio_mod, "AudioBuffer", _FakeBuffer)

    controller = StreamsAudio(MagicMock())
    mass = cast("MagicMock", controller.mass)
    mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    mass.config.get_player_config = AsyncMock(return_value=MagicMock())
    mass.player_queues.queue_data_or_none.return_value = None
    return controller, _reporting_provider(mass)


@pytest.fixture
def crossfading_flow(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Build a queue of two tracks that its flow stream plays with a standard crossfade."""
    delivered: Counter[str] = Counter()
    first = _flow_track("item-1", FIRST_TRACK_BYTE, delivered)
    second = _flow_track("item-2", SECOND_TRACK_BYTE, delivered)
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second, load_next=[second, QueueEmpty]
    )
    mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    mass.player_queues.queue_data_or_none.return_value = None

    async def _prepared_buffer(queue_item: SimpleNamespace, **_kwargs: Any) -> Any:
        return queue_item.streamdetails.buffer

    # both tracks had their audio prepared before the flow stream asks for it
    monkeypatch.setattr(audio, "get_audio_buffer", _prepared_buffer)
    return SimpleNamespace(
        audio=audio,
        queue=queue,
        mass=mass,
        first=first,
        second=second,
        delivered=delivered,
        provider=_reporting_provider(mass),
    )


def _reporting_provider(mass: MagicMock) -> MagicMock:
    """Give the server the music provider of the test items, which receives their reports."""
    mass.create_task.side_effect = lambda coro, *_a, **_kw: asyncio.ensure_future(
        cast("Coroutine[Any, Any, Any]", coro)
    )
    provider = MagicMock()
    provider.type = ProviderType.MUSIC
    provider.instance_id = "test_provider"
    provider.available = True
    # the start hook is looked up on the provider's class, like a real implementation
    type(provider).on_stream_started = AsyncMock()
    provider.on_streamed = AsyncMock()
    mass.get_provider.return_value = provider
    return provider


def _make_queue_item() -> MagicMock:
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="track_a",
        audio_format=PCM_FORMAT,
        media_type=MediaType.TRACK,
        duration=3,
    )
    queue_item = MagicMock(userid=None)
    queue_item.media_type = MediaType.TRACK
    queue_item.streamdetails = streamdetails
    queue_item.name = "Track A"
    return queue_item


async def _stream(
    controller: StreamsAudio,
    queue_item: MagicMock,
    take: int | None = None,
    seek_position: int = 0,
) -> None:
    """Consume the queue item stream, or only its first chunks when ``take`` is given."""
    stream = controller.get_queue_item_stream(queue_item, PCM_FORMAT, seek_position=seek_position)
    received = 0
    async for _ in stream:
        received += 1
        if take is not None and received >= take:
            await stream.aclose()
            break
    # the reports are scheduled as tasks
    await asyncio.sleep(0)


def _flow_track(item_id: str, marker: int, delivered: Counter[str]) -> SimpleNamespace:
    """
    Build a track of a flow stream, served from the buffer prepared for it.

    :param item_id: Id of the queue item, also used for its track.
    :param marker: The byte all audio of the track consists of.
    :param delivered: Counts the seconds of audio the buffer of each item delivered.
    """
    queue_item = flow_queue_item(item_id, item_id, duration=FLOW_TRACK_SECONDS)
    audio_buffer = queue_item.streamdetails.buffer
    one_second = bytes([marker]) * TEST_PCM_FORMAT.pcm_sample_size

    async def _get_stream(*, seek_position_ms: int = 0, **_kwargs: Any) -> AsyncGenerator[bytes]:
        for _ in range(FLOW_TRACK_SECONDS - seek_position_ms // 1000):
            delivered[item_id] += 1
            yield one_second
            await asyncio.sleep(0)

    audio_buffer.get_stream = _get_stream
    queue_item.streamdetails = StreamDetails(
        provider="test_provider",
        item_id=item_id,
        audio_format=TEST_PCM_FORMAT,
        media_type=MediaType.TRACK,
        duration=FLOW_TRACK_SECONDS,
        allow_seek=True,
    )
    queue_item.streamdetails.buffer = audio_buffer
    return queue_item


def _flow_stream(flow: SimpleNamespace, start_item: SimpleNamespace) -> AsyncGenerator[bytes]:
    """Open the flow stream of the queue, starting at the given track."""
    return cast(
        "AsyncGenerator[bytes]",
        flow.audio.get_queue_flow_stream(
            flow.queue, start_item, TEST_PCM_FORMAT, session_id="session-1"
        ),
    )


async def _play(stream: AsyncGenerator[bytes], seconds: int | None = None) -> None:
    """Play a flow stream as a player does: to its end, or for the given seconds."""
    played = 0
    async for chunk in stream:
        played += len(chunk)
        await asyncio.sleep(0)
        if seconds is not None and played >= seconds * TEST_PCM_FORMAT.pcm_sample_size:
            return
    # the end reports are scheduled as tasks
    await asyncio.sleep(0)


async def test_played_item_reports_one_start_and_one_end(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A stream reports the start with its first chunk and the end once it ran out."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item)

    provider.on_stream_started.assert_awaited_once_with(queue_item.streamdetails)
    provider.on_streamed.assert_awaited_once_with(queue_item.streamdetails)
    assert queue_item.streamdetails.seconds_streamed == 3


async def test_later_streams_of_the_same_playback_report_no_start(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A reconnect or a seek reuses the streamdetails and starts no second playback."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item, take=1)
    await _stream(controller, queue_item)
    await _stream(controller, queue_item, seek_position=1)

    provider.on_stream_started.assert_awaited_once()
    assert provider.on_streamed.await_count == 3


async def test_a_stream_from_the_start_after_the_end_starts_a_new_playback(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """An item that streamed to its end and plays from its start again, as on repeat, starts anew."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item)
    await _stream(controller, queue_item)

    assert provider.on_stream_started.await_count == 2
    assert provider.on_streamed.await_count == 2


async def test_an_item_the_queue_starts_over_reports_a_new_start(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A playback the queue starts over from the item's start reports a new start."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item, take=1)
    controller.mark_new_playback(queue_item)
    await _stream(controller, queue_item)

    assert provider.on_stream_started.await_count == 2
    assert provider.on_streamed.await_count == 2


async def test_short_stream_that_reported_the_start_also_reports_the_end(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A playback stopped right after it started still gets its end report."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item, take=1)

    provider.on_stream_started.assert_awaited_once()
    provider.on_streamed.assert_awaited_once()
    assert queue_item.streamdetails.seconds_streamed == 1


async def test_crossfade_intro_and_body_report_one_start(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A track whose intro is streamed ahead for a crossfade starts once and ends per stream."""
    controller, provider = audio
    queue_item = _make_queue_item()

    await _stream(controller, queue_item, take=1)
    await _stream(controller, queue_item)

    provider.on_stream_started.assert_awaited_once()
    assert provider.on_streamed.await_count == 2


async def test_short_stream_without_a_start_reports_nothing(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A short follow-up stream (e.g. a crossfade body cut off early) stays unreported."""
    controller, provider = audio
    queue_item = _make_queue_item()
    queue_item.streamdetails.seconds_streamed = 3

    await _stream(controller, queue_item, take=1)

    provider.on_stream_started.assert_not_awaited()
    provider.on_streamed.assert_not_awaited()


async def test_provider_without_the_start_hook_keeps_the_end_rule(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """A provider that never hears of the start is not owed an end for a short stream."""
    controller, provider = audio
    type(provider).on_stream_started = MusicProvider.on_stream_started
    queue_item = _make_queue_item()

    await _stream(controller, queue_item, take=1)

    provider.on_streamed.assert_not_awaited()


async def test_another_account_of_the_service_is_not_reported_to(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """Only the account that served the stream receives its playback reports."""
    controller, provider = audio
    provider.instance_id = "test_provider_other_account"
    queue_item = _make_queue_item()

    await _stream(controller, queue_item)

    provider.on_stream_started.assert_not_awaited()
    provider.on_streamed.assert_not_awaited()


async def test_plugin_provider_items_are_not_reported(
    audio: tuple[StreamsAudio, MagicMock],
) -> None:
    """The playback callbacks exist on music providers only."""
    controller, provider = audio
    provider.type = ProviderType.PLUGIN
    queue_item = _make_queue_item()

    await _stream(controller, queue_item)

    provider.on_stream_started.assert_not_awaited()
    provider.on_streamed.assert_not_awaited()


@pytest.mark.parametrize("plays_to_its_end", [True, False], ids=["played", "stopped"])
async def test_a_track_read_ahead_for_a_crossfade_reports_its_start_as_it_plays(
    crossfading_flow: SimpleNamespace, plays_to_its_end: bool
) -> None:
    """The track a flow stream fades into starts by its first audio, not when it is read ahead."""
    flow = crossfading_flow
    started, streamed = flow.provider.on_stream_started, flow.provider.on_streamed
    stream = _flow_stream(flow, flow.first)

    # the fade-in of the second track is read while the first track plays
    await _play(stream, seconds=24)
    assert flow.delivered["item-2"] >= STANDARD_CROSSFADE_DURATION
    assert started.call_args_list == [call(flow.first.streamdetails)]

    # the start of the second track goes out by the time its first audio does
    async for chunk in stream:
        if chunk[0] == SECOND_TRACK_BYTE:
            break
    assert started.call_args_list == [
        call(flow.first.streamdetails),
        call(flow.second.streamdetails),
    ]

    if plays_to_its_end:
        await _play(stream)
    else:
        # a playback that started is owed its end, however short it was
        await stream.aclose()
        await asyncio.sleep(0)
    assert started.call_count == 2
    assert streamed.call_args_list == [
        call(flow.first.streamdetails),
        call(flow.second.streamdetails),
    ]


async def test_a_track_read_ahead_for_a_crossfade_is_not_reported_when_the_flow_stops_first(
    crossfading_flow: SimpleNamespace,
) -> None:
    """A flow stream that stops before the fade reports nothing of the track it read ahead."""
    flow = crossfading_flow
    started, streamed = flow.provider.on_stream_started, flow.provider.on_streamed
    stream = _flow_stream(flow, flow.first)
    await _play(stream, seconds=24)
    assert flow.delivered["item-2"] >= STANDARD_CROSSFADE_DURATION

    await stream.aclose()
    await asyncio.sleep(0)

    assert started.call_args_list == [call(flow.first.streamdetails)]
    assert streamed.call_args_list == [call(flow.first.streamdetails)]

    # a skip to the second track plays it after all: one playback that starts and ends once
    flow.mass.player_queues.load_next_queue_item.side_effect = QueueEmpty
    await _play(_flow_stream(flow, flow.second))

    assert started.call_args_list == [
        call(flow.first.streamdetails),
        call(flow.second.streamdetails),
    ]
    assert streamed.call_args_list == [
        call(flow.first.streamdetails),
        call(flow.second.streamdetails),
    ]
