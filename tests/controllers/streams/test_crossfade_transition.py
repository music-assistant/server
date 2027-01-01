"""Tests for the flow stream's transition: incoming prefetch and crossfade reporting."""

from __future__ import annotations

import asyncio
from collections import deque
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    CrossfadeMode,
    PlaybackState,
    RepeatMode,
)
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams import audio as audio_module
from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade
from tests.common import bare_queue_controller
from tests.controllers.streams.transition_rig import (
    CHUNK_SIZE,
    STANDARD_CROSSFADE_DURATION,
    TEST_PCM_FORMAT,
    flow_queue_item,
    install_flow_item_streams,
    install_lossless_mixer,
    reported_crossfade_modes,
    resident_buffer,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


async def _drain(stream: AsyncGenerator[bytes]) -> int:
    """Consume a flow stream, yielding to the loop like a real consumer does."""
    total = 0
    async for chunk in stream:
        total += len(chunk)
        await asyncio.sleep(0)
    return total


@pytest.mark.parametrize("repeat_mode", [RepeatMode.ONE, RepeatMode.ALL])
async def test_flow_repeat_preload_preserves_progress_and_duration(
    monkeypatch: pytest.MonkeyPatch, repeat_mode: RepeatMode
) -> None:
    """Preloading a playing item cannot change its flow offset or full duration."""
    item = flow_queue_item("item-1", "Book", duration=120)
    item.streamdetails.seek_position = 59
    audio, _queue, mass = two_track_flow_audio(
        monkeypatch, next_item=None, load_next=[], crossfade_mode=CrossfadeMode.DISABLED
    )
    queue = PlayerQueue(
        queue_id="queue-1",
        display_name="Queue",
        active=True,
        available=True,
        items=1,
        repeat_mode=repeat_mode,
        current_index=0,
    )
    queue.current_item = cast("Any", item)
    data = PlayerQueueData(queue=queue, items=[cast("Any", item)], session_id="session-1")
    controller = bare_queue_controller()
    controller.mass = mass
    controller.logger = MagicMock()
    controller._queue_data = {queue.queue_id: data}
    mass.player_queues.queue_data.return_value = data
    mass.player_queues.get.return_value = queue
    mass.streams.start_after_fade.return_value = None
    tasks: list[asyncio.Task[None]] = []
    mass.create_task.side_effect = lambda coro, **_kwargs: tasks.append(asyncio.create_task(coro))
    controller._enqueue_next_item = MagicMock()  # type: ignore[method-assign]

    async def _load_item(queue_item: Any, *, seek_position: int) -> None:
        queue_item.streamdetails.seek_position = seek_position

    monkeypatch.setattr(controller, "_load_item", _load_item)
    loads = 0

    async def _next_item(*args: Any, **kwargs: Any) -> Any:
        nonlocal loads
        loads += 1
        if loads > 1:
            raise QueueEmpty
        return await controller.load_next_queue_item(*args, **kwargs)

    mass.player_queues.load_next_queue_item.side_effect = _next_item
    opened: list[int] = []

    async def _stream(queue_item: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        seek = kwargs["seek_position"]
        opened.append(seek)
        for second in range(120 - seek):
            yield b"\x10\x20" * (TEST_PCM_FORMAT.pcm_sample_size // 2)
            if len(opened) == 1 and second == 0:
                controller._preload_next_item(queue.queue_id, item.queue_item_id)
                await asyncio.gather(*tasks)
                assert queue_item.streamdetails.seek_position == 0
                assert data.flow_mode_stream_log[0].seek_position == 59
                player = SimpleNamespace(
                    corrected_elapsed_time=10, playback_state=PlaybackState.PLAYING
                )
                assert controller._get_flow_queue_stream_index(queue, cast("Any", player)) == (
                    0,
                    69,
                )

    monkeypatch.setattr(audio, "get_queue_item_stream", _stream)
    total = await _drain(
        audio.get_queue_flow_stream(
            queue, cast("Any", item), TEST_PCM_FORMAT, session_id="session-1"
        )
    )
    assert opened == [59, 0]
    assert total == 181 * TEST_PCM_FORMAT.pcm_sample_size
    assert [entry.seek_position for entry in data.flow_mode_stream_log] == [59, 0]
    assert [entry.seconds_streamed for entry in data.flow_mode_stream_log] == [61, 120]
    assert [entry.duration for entry in data.flow_mode_stream_log] == [120, 120]
    assert item.duration == item.streamdetails.duration == 120
    controller._enqueue_next_item.assert_called_once_with(queue.queue_id, item)
    player = SimpleNamespace(corrected_elapsed_time=66, playback_state=PlaybackState.PLAYING)
    assert controller._get_flow_queue_stream_index(queue, cast("Any", player)) == (0, 5)


async def test_flow_mixer_failure_restores_seek_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed mix restores the incoming offset before fallback audio plays."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    second_item.streamdetails.seek_position = 10
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=None, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, _exhausted = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20}
    )
    fallback_snapshots: list[float] = []
    item_stream = audio.get_queue_item_stream

    async def _stream_with_snapshot(
        queue_item: SimpleNamespace, *args: Any, **kwargs: Any
    ) -> AsyncGenerator[bytes]:
        if queue_item is second_item and "prepared_buffer" not in kwargs:
            entry = mass.player_queues.queue_data.return_value.flow_mode_stream_log[-1]
            fallback_snapshots.append(entry.seek_position)
            assert queue_item.streamdetails.seek_position == entry.seek_position == 10
        async for chunk in item_stream(cast("Any", queue_item), *args, **kwargs):
            yield chunk

    async def _failed_mix(smart_fade: object, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if smart_fade is not None:
            raise RuntimeError("Mixer failed")
        yield b""  # pragma: no cover

    monkeypatch.setattr(audio, "get_queue_item_stream", _stream_with_snapshot)
    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _failed_mix)
    await _drain(
        audio.get_queue_flow_stream(
            cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
        )
    )

    assert opened == ["item-1", "item-2", "item-2"]
    assert fallback_snapshots == [10]


async def test_flow_short_blend_clamps_seek_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short incoming blend credits only its actual audio in the flow offset."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    second_item.streamdetails.seek_position = 10
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=None, load_next=[second_item, QueueEmpty]
    )
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 2})
    mix_calls = install_lossless_mixer(monkeypatch, audio).mixes
    await _drain(
        audio.get_queue_flow_stream(
            cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
        )
    )

    assert len(mix_calls) == 1
    entry = mass.player_queues.queue_data.return_value.flow_mode_stream_log[-1]
    assert second_item.streamdetails.seek_position == entry.seek_position == 12


async def test_flow_prefetches_the_incoming_fade_in_during_the_holdback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The incoming overlap is gathered while the outgoing tail is still being held back."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    # the whole overlap was already in hand when the outgoing track ran out
    overlap_size = TEST_PCM_FORMAT.pcm_sample_size * STANDARD_CROSSFADE_DURATION
    assert exhausted_at["item-1"]["item-2"] >= overlap_size
    # the prefetched stream is adopted, so the incoming track is only ever opened once
    assert opened == ["item-1", "item-2"]
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 60


async def test_flow_falls_back_when_the_next_item_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefetch for another item is dropped and the real next item is streamed."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    other_item = flow_queue_item("item-3", "Other")
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=other_item, load_next=[second_item, QueueEmpty]
    )
    opened, consumed, _exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20, "item-3": 20}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    # the stale prefetch is dropped and the real next item is opened once
    assert opened[:3] == ["item-1", "item-3", "item-2"]
    assert opened.count("item-2") == 1
    # the discarded prefetch never reaches the listener
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 60
    assert consumed["item-2"] == TEST_PCM_FORMAT.pcm_sample_size * 20


async def test_flow_reports_the_crossfade_that_actually_happens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fade is reported on both of its sides, once the boundary has decided."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert reported_crossfade_modes(mass) == [
        # each track starts out crediting no fade
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
        # both sides are only credited once the blend has really been rendered
        ("item-2", CrossfadeMode.STANDARD_CROSSFADE),
        ("item-1", CrossfadeMode.STANDARD_CROSSFADE),
    ]


async def test_flow_prepares_the_incoming_audio_relative_to_the_outgoing_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fade point asks for the audio of the track after the one that is fading out."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    mass.player_queues.prepare_next_audio_buffer.return_value = None
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    mass.player_queues.prepare_next_audio_buffer.assert_called_once_with("queue-1", "item-1")


async def test_flow_reports_no_crossfade_when_the_transition_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transition that never happens is not reported as a crossfade."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, mass = two_track_flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        crossfade_allowed=False,
    )
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert reported_crossfade_modes(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
    ]


async def test_flow_reports_a_smart_fade_that_degraded_to_standard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A smart fade the mixer could not plan is reported as the standard one it became."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    degraded = StandardCrossFade(logger=MagicMock(), crossfade_duration=STANDARD_CROSSFADE_DURATION)
    overlap_size = TEST_PCM_FORMAT.pcm_sample_size * STANDARD_CROSSFADE_DURATION
    degraded.build(overlap_size, overlap_size, TEST_PCM_FORMAT)
    audio, queue, mass = two_track_flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        build_result=degraded,
    )
    install_flow_item_streams(monkeypatch, audio, {"item-1": 60, "item-2": 60})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert reported_crossfade_modes(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.STANDARD_CROSSFADE),
        ("item-1", CrossfadeMode.STANDARD_CROSSFADE),
    ]


async def test_flow_reopens_the_incoming_track_when_the_prefetch_broke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefetch whose source failed is dropped so the track gets a fresh attempt."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened: list[str] = []

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        queue_item.streamdetails.stream_error = False
        opened.append(queue_item.queue_item_id)
        if queue_item is second_item and opened.count("item-2") == 1:
            # the source dies before handing over any audio
            queue_item.streamdetails.stream_error = True
            return
        total = TEST_PCM_FORMAT.pcm_sample_size * 40
        sent = 0
        while sent < total:
            size = min(CHUNK_SIZE, total - sent)
            sent += size
            yield (b"\x10\x20" * (size // 2 + 1))[:size]
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    assert opened == ["item-1", "item-2", "item-2"]
    # the retry serves the whole track, so nothing is lost to the failed prefetch
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 80


async def test_flow_drops_a_prefetch_opened_at_another_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefetch started at a stale seek position is not adopted."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    # a leftover from an earlier crossfade into this track
    second_item.streamdetails.seek_position = 8

    loads = {"count": 0}

    async def _load_next(*_args: object, **_kwargs: object) -> SimpleNamespace:
        loads["count"] += 1
        if loads["count"] > 1:
            raise QueueEmpty
        # loading the item resolves its stream details again, back to the track start
        second_item.streamdetails.seek_position = 0
        return second_item

    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=_load_next
    )
    opened, _consumed, _exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    assert opened == ["item-1", "item-2", "item-2"]
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 60


async def test_flow_never_prefetches_a_short_track_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prefetch stops short of the end, so the track is not reported as streamed."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second", duration=20)
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
    )
    _opened, _consumed, exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # the requested 45s window is clamped to half the incoming track
    assert exhausted_at["item-1"]["item-2"] <= TEST_PCM_FORMAT.pcm_sample_size * 10 + CHUNK_SIZE


async def test_flow_skips_the_prefetch_without_a_known_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track of unknown length is not prefetched, since its end cannot be avoided."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    second_item.streamdetails.duration = None
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 20}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # opened once, at the transition, with nothing read while the tail was held back
    assert opened == ["item-1", "item-2"]
    assert exhausted_at["item-1"]["item-2"] == 0


async def test_flow_reopens_a_track_whose_prefetch_ran_out_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that stops short of the clamp is not trusted to serve the track."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened: list[str] = []

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        opened.append(queue_item.queue_item_id)
        # the incoming source ends cleanly long before the prefetch target
        seconds = 2 if queue_item is second_item and opened.count("item-2") == 1 else 40
        total = TEST_PCM_FORMAT.pcm_sample_size * seconds
        sent = 0
        while sent < total:
            size = min(CHUNK_SIZE, total - sent)
            sent += size
            yield (b"\x10\x20" * (size // 2 + 1))[:size]
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    assert opened == ["item-1", "item-2", "item-2"]
    # the truncated prefetch is discarded rather than played as the whole track
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 80


async def test_flow_keeps_the_prefetch_clear_of_the_end_after_a_seek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clamp follows the seek position, so a near-the-end start is not read to EOF."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    # resuming with only 10 seconds of the track left
    second_item.streamdetails.seek_position = 290
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = install_flow_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 10}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # half of the 10s that remain, so the source is never read to its end in the background
    assert exhausted_at["item-1"]["item-2"] <= TEST_PCM_FORMAT.pcm_sample_size * 5 + CHUNK_SIZE
    assert opened.count("item-2") == 1


@pytest.mark.usefixtures("virtual_clock")
async def test_flow_starts_the_transition_without_waiting_for_the_next_incoming_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that delivers just in time does not hold the flow at the handover."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    sample_size = TEST_PCM_FORMAT.pcm_sample_size
    next_chunk_delivered = asyncio.Event()
    opened: list[str] = []

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        opened.append(queue_item.queue_item_id)
        seconds = 40 if queue_item is first_item else 20
        for second in range(seconds):
            if queue_item is second_item and second == 1:
                # the source has delivered its first second and is still on its way
                await next_chunk_delivered.wait()
            yield b"\x10\x20" * (sample_size // 2)
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )

    # the whole outgoing track and the incoming audio already in hand come out while the
    # incoming source is still on its way to its next chunk
    emitted = 0
    async with asyncio.timeout(2):
        while emitted < sample_size * 41:
            emitted += len(await anext(stream))
    next_chunk_delivered.set()
    emitted += await _drain(stream)

    assert emitted == sample_size * 60
    assert opened == ["item-1", "item-2"]


async def _collecting_prefetcher(
    stream: AsyncGenerator[bytes],
) -> tuple[Any, SimpleNamespace]:
    """
    Return a prefetcher collecting the given stream, once it has its first chunk in hand.

    :param stream: The incoming track's stream.
    :return: The prefetcher and the queue item it collects for.
    """
    prefetcher = audio_module._IncomingFadePrefetcher(
        cast("Any", MagicMock()), TEST_PCM_FORMAT, "session-1"
    )
    streamdetails = SimpleNamespace(stream_error=False)
    queue_item = SimpleNamespace(queue_item_id="item-2", streamdetails=streamdetails)
    prefetcher._queue_item_id = "item-2"
    prefetcher._streamdetails = cast("Any", streamdetails)
    prefetcher._audio_buffer = resident_buffer()
    prefetcher._seek_position = 0
    prefetcher._stream = stream
    prefetcher._read_ahead = MagicMock()
    prefetcher._chunks = deque()
    prefetcher._target = TEST_PCM_FORMAT.pcm_sample_size * 45
    prefetcher._task = asyncio.create_task(prefetcher._collect(stream, prefetcher._chunks))
    async with asyncio.timeout(1):
        while not prefetcher._chunks:
            await asyncio.sleep(0.01)
    return prefetcher, queue_item


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize(
    ("state", "handed_over"),
    [
        ({"has_error": True}, False),
        ({"cancelled": True}, False),
        # the player gets another channel count by now: the item keeps the layout it is read in
        ({"is_valid.return_value": False}, True),
    ],
    ids=["failed", "cleared", "another_width"],
)
async def test_prefetch_is_handed_over_while_its_buffer_has_the_audio(
    state: dict[str, Any], handed_over: bool
) -> None:
    """What was read ahead plays unless the audio that follows it is gone."""

    async def _waiting_stream() -> AsyncGenerator[bytes]:
        yield b"first"
        await asyncio.Event().wait()

    prefetcher, queue_item = await _collecting_prefetcher(_waiting_stream())
    cast("MagicMock", prefetcher._audio_buffer).configure_mock(**state)

    stream = await prefetcher.take(cast("Any", queue_item), 0)

    assert (stream is not None) is handed_over
    if stream is not None:
        assert await anext(stream) == b"first"
        await stream.aclose()


@pytest.mark.usefixtures("virtual_clock")
async def test_prefetch_handover_does_not_wait_for_a_stalled_source() -> None:
    """A source that stopped delivering must not hold the handover open."""
    source_resumed = asyncio.Event()

    async def _stalling_stream() -> AsyncGenerator[bytes]:
        yield b"first"
        # the source went quiet: the collector's read of the next chunk blocks here
        await source_resumed.wait()
        yield b"second"

    prefetcher, queue_item = await _collecting_prefetcher(_stalling_stream())

    # the timeout keeps a regression here a failure instead of a hung test run
    async with asyncio.timeout(1):
        handed_over = await prefetcher.take(cast("Any", queue_item), 0)
    assert handed_over is not None
    assert prefetcher.collected_at_handover == len(b"first")
    assert await anext(handed_over) == b"first"
    # the read that was in flight at the handover completes on the stream handed on
    next_chunk = asyncio.ensure_future(anext(handed_over))
    await asyncio.sleep(0)
    assert not next_chunk.done()
    source_resumed.set()
    assert await next_chunk == b"second"
    assert [chunk async for chunk in handed_over] == []


@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize("release", ["prefetch_closed", "stream_closed", "reader_cancelled"])
async def test_a_read_in_flight_is_released_with_the_stream(release: str) -> None:
    """The incoming source is released while a read of it is still in flight."""
    source_released = asyncio.Event()

    async def _stalling_stream() -> AsyncGenerator[bytes]:
        try:
            yield b"first"
            await asyncio.Event().wait()
            yield b"never"  # pragma: no cover
        finally:
            source_released.set()

    prefetcher, queue_item = await _collecting_prefetcher(_stalling_stream())

    async with asyncio.timeout(1):
        if release == "prefetch_closed":
            await prefetcher.close()
        else:
            handed_over = await prefetcher.take(cast("Any", queue_item), 0)
            assert handed_over is not None
            assert await anext(handed_over) == b"first"
            if release == "stream_closed":
                await handed_over.aclose()
            else:
                reader = asyncio.ensure_future(anext(handed_over))
                await asyncio.sleep(0)
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
                assert reader.cancelled()

    assert source_released.is_set()


async def test_enable_crossfade_mid_session_applies_after_current_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning crossfade on mid-session skips the current track and fades the next one."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    third_item = flow_queue_item("item-3", "Third")
    audio, queue, mass = two_track_flow_audio(
        monkeypatch,
        next_item=third_item,
        load_next=[second_item, third_item, QueueEmpty],
    )
    # snapshot at session start and item-1's own iteration still see the old setting;
    # item-2 and item-3 see it enabled (padded so the sequence can't run dry)
    mass.streams.get_crossfade_mode.side_effect = [
        CrossfadeMode.DISABLED,
        CrossfadeMode.DISABLED,
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.STANDARD_CROSSFADE,
    ]
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 40, "item-3": 40})
    mix_calls = install_lossless_mixer(monkeypatch, audio).mixes

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # item-1's tail was never held back, so 1->2 cannot fade; only 2->3 does
    assert len(mix_calls) == 1
    assert reported_crossfade_modes(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
        ("item-3", CrossfadeMode.DISABLED),
        ("item-3", CrossfadeMode.STANDARD_CROSSFADE),
        ("item-2", CrossfadeMode.STANDARD_CROSSFADE),
    ]


async def test_disable_crossfade_mid_session_applies_at_next_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning crossfade off mid-session flushes the held-back tail instead of fading it."""
    first_item = flow_queue_item("item-1", "First")
    second_item = flow_queue_item("item-2", "Second")
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    # snapshot and item-1's own iteration still see the old setting; item-2 sees it disabled
    mass.streams.get_crossfade_mode.side_effect = [
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.DISABLED,
        CrossfadeMode.DISABLED,
        CrossfadeMode.DISABLED,
    ]
    install_flow_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})
    mix_calls = install_lossless_mixer(monkeypatch, audio).mixes

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    # item-1's held-back tail is flushed unfaded rather than blended or dropped
    assert len(mix_calls) == 0
    assert reported_crossfade_modes(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
    ]
    assert emitted == TEST_PCM_FORMAT.pcm_sample_size * 60


@pytest.mark.parametrize(
    "chunk_size",
    [
        pytest.param(TEST_PCM_FORMAT.pcm_sample_size, id="one-second"),
        pytest.param(CHUNK_SIZE, id="third-of-a-second"),
        pytest.param(65536, id="pipe-read"),
        pytest.param(4 * 1001, id="small-odd"),
    ],
)
async def test_flow_fades_out_over_exactly_the_window(
    monkeypatch: pytest.MonkeyPatch, chunk_size: int
) -> None:
    """A track that is not a whole number of seconds still fades out over the full window."""
    first_item = flow_queue_item("item-1", "First", duration=20)
    second_item = flow_queue_item("item-2", "Second", duration=20)
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    frame_size = TEST_PCM_FORMAT.bit_depth // 8 * TEST_PCM_FORMAT.channels
    # every byte position differs within a track, so a lost or repeated slice shows
    pattern = bytes(range(1, 252))
    first_size = round(20.37 * TEST_PCM_FORMAT.sample_rate) * frame_size
    first_audio = (pattern * (first_size // len(pattern) + 1))[:first_size]
    second_size = 20 * TEST_PCM_FORMAT.pcm_sample_size
    second_audio = (pattern[::-1] * (second_size // len(pattern) + 1))[:second_size]

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        audio_data = first_audio if queue_item is first_item else second_audio
        for start in range(0, len(audio_data), chunk_size):
            yield audio_data[start : start + chunk_size]
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    output = bytearray()
    async for chunk in stream:
        output.extend(chunk)

    build = cast("AsyncMock", audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    assert build.await_args is not None
    window = STANDARD_CROSSFADE_DURATION * TEST_PCM_FORMAT.pcm_sample_size
    assert len(build.await_args.kwargs["fade_out_data"]) == window
    assert build.await_args.kwargs["fade_out_data"] == first_audio[-window:]
    assert bytes(output) == first_audio + second_audio


async def test_normal_mixer_exit_does_not_cancel_incoming_decoder() -> None:
    """The successful mixer EOF may cancel its feeder while it awaits a chunk."""
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled = False

    async def source() -> AsyncGenerator[bytes]:
        nonlocal cancelled
        try:
            yield b"head"
            started.set()
            await release.wait()
            yield b"middle"
            yield b"body"
        except asyncio.CancelledError:
            cancelled = True
            raise

    incoming = source()
    reader = audio_module._OverlapRead(incoming)
    overshoot = bytearray()
    sizes: list[int] = []
    overlap = audio_module._incoming_overlap_stream(b"", reader, 100, overshoot, sizes.append)
    assert await anext(overlap) == b"head"
    feeder = asyncio.ensure_future(anext(overlap))
    await started.wait()
    feeder.cancel()
    await asyncio.gather(feeder, return_exceptions=True)
    release.set()
    await reader.reclaim(overshoot, sizes.append)
    assert overshoot == b"middle"
    assert sizes == [4, 6]
    assert await anext(incoming) == b"body"
    assert not cancelled
    await incoming.aclose()
    await reader.close()


async def test_aborted_flow_cancels_shielded_overlap_read() -> None:
    """Stopping the flow still releases a blocked decoder read."""
    started = asyncio.Event()
    cancelled = False

    async def source() -> AsyncGenerator[bytes]:
        nonlocal cancelled
        try:
            started.set()
            await asyncio.Event().wait()
            yield b"never"
        except asyncio.CancelledError:
            cancelled = True
            raise

    incoming = source()
    reader = audio_module._OverlapRead(incoming)
    feeder = asyncio.create_task(reader.read())
    await started.wait()
    feeder.cancel()
    await asyncio.gather(feeder, return_exceptions=True)
    assert not cancelled
    await reader.close()
    assert cancelled
    await incoming.aclose()


async def test_flow_keeps_incoming_body_when_mixer_finishes_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A normal early mixer EOF must not skip the rest of the incoming track."""
    first_item = flow_queue_item("item-1", "First", duration=40)
    second_item = flow_queue_item("item-2", "Second", duration=20)
    audio, queue, _mass = two_track_flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    sample_size = TEST_PCM_FORMAT.pcm_sample_size
    first_chunk = b"\x10\x20" * (sample_size // 2)
    second_chunk = b"\x30\x40" * (sample_size // 2)
    blocked = asyncio.Event()
    release = asyncio.Event()
    opened: list[str] = []
    cancelled = False

    async def _item_stream(
        item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        nonlocal cancelled
        opened.append(item.queue_item_id)
        try:
            for second in range(40 if item is first_item else 20):
                if item is second_item and second == 1:
                    blocked.set()
                    await release.wait()
                yield first_chunk if item is first_item else second_chunk
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            if item is second_item:
                cancelled = True
            raise

    async def _early_mix(
        _fade: object,
        *,
        fade_in_part: AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        yield fade_out_part
        yield await anext(fade_in_part)
        feeder = asyncio.ensure_future(anext(fade_in_part))
        try:
            await blocked.wait()
            # Wait for the feeder to enter the incoming decoder's blocked read.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not feeder.done()
        finally:
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            release.set()

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _early_mix)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    output = bytearray()
    async with asyncio.timeout(3):
        async for chunk in stream:
            output.extend(chunk)
    assert not cancelled
    assert opened == ["item-1", "item-2"]
    assert bytes(output) == first_chunk * 40 + second_chunk * 20
