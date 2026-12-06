"""Tests for the flow stream's transition: incoming prefetch and crossfade reporting."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlaybackState,
    RepeatMode,
)
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams import audio as audio_module
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade

TEST_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=8000,
    bit_depth=16,
    channels=2,
)
# deliberately not a whole second and not frame-aligned, so any assumption about
# chunk boundaries in the transition path shows up as wrong audio
CHUNK_SIZE = TEST_PCM_FORMAT.pcm_sample_size // 3 + 2
STANDARD_CROSSFADE_DURATION = 8


def _buffer(*, duration_available: float = 45.0, eof: bool = True) -> AudioBuffer:
    """Build a valid, fully resident buffer."""
    audio_buffer = MagicMock(spec=AudioBuffer)
    audio_buffer.has_error = False
    audio_buffer.cancelled = False
    audio_buffer.eof = eof
    audio_buffer.max_size_seconds = 300
    audio_buffer.is_valid.return_value = True
    audio_buffer.duration_available = duration_available
    audio_buffer.ready = asyncio.Event()
    audio_buffer.ready.set()
    return audio_buffer


def _queue_item(item_id: str, name: str, duration: int = 300) -> SimpleNamespace:
    """Build a flow-streamable track with a prepared buffer."""
    streamdetails = SimpleNamespace(
        audio_format=TEST_PCM_FORMAT,
        buffer=_buffer(),
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri=f"test://{item_id}",
        seek_position=0,
        seconds_streamed=0,
        duration=300,
        is_realtime=False,
        volume_normalization_mode=None,
    )
    streamdetails.duration = duration
    return SimpleNamespace(
        queue_id="queue-1",
        queue_item_id=item_id,
        available=True,
        sort_index=0,
        name=name,
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=streamdetails,
        duration=duration,
        extra_attributes={},
    )


def _flow_audio(
    monkeypatch: pytest.MonkeyPatch,
    *,
    next_item: SimpleNamespace | None,
    load_next: Any,
    crossfade_mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE,
    crossfade_allowed: bool = True,
    build_result: object | None = None,
) -> tuple[StreamsAudio, SimpleNamespace, MagicMock]:
    """Build a StreamsAudio wired for a two-track flow stream."""
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    mass = MagicMock()
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", flow_mode_stream_log=[]
    )
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=load_next)
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_next_item.return_value = next_item
    mass.streams.get_crossfade_mode.return_value = crossfade_mode
    # these items are ours to mix, so no source claims their boundaries
    mass.streams.get_source_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = STANDARD_CROSSFADE_DURATION
    mass.streams.audio_processing.update_item_context = MagicMock()
    player = MagicMock()
    player.config.get_value.return_value = "fixed_48000"
    player.get_supported_sample_rates.return_value = []
    mass.players.get_player.return_value = player

    audio = StreamsAudio(cast("Any", mass))
    audio.setup()
    audio.crossfade_allowed = MagicMock(return_value=crossfade_allowed)  # type: ignore[method-assign]
    monkeypatch.setattr(
        audio.smart_fades_mixer,
        "build",
        AsyncMock(
            return_value=build_result
            or SimpleNamespace(
                timing_info=SimpleNamespace(
                    fadein_trimmed_duration=0.0,
                    crossfade_duration=float(STANDARD_CROSSFADE_DURATION),
                    pre_crossfade_duration=0.0,
                )
            )
        ),
    )

    async def _concat_mix(
        _smart_fade: object,
        *,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        # a lossless stand-in for the mixer, so the emitted total stays checkable
        yield fade_out_part
        if isinstance(fade_in_part, bytes):
            yield fade_in_part
        else:
            async for fade_in_chunk in fade_in_part:
                yield fade_in_chunk

    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _concat_mix)
    return audio, queue, mass


def _install_item_streams(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    seconds_per_item: dict[str, int],
) -> tuple[list[str], dict[str, int], dict[str, dict[str, int]]]:
    """
    Serve each queue item unaligned chunks.

    Returns the order in which streams were opened, how much of each item was read, and
    a snapshot of that reading taken the moment each item's stream ran out.
    """
    opened: list[str] = []
    consumed: dict[str, int] = dict.fromkeys(seconds_per_item, 0)
    exhausted_at: dict[str, dict[str, int]] = {}

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        item_id = queue_item.queue_item_id
        opened.append(item_id)
        total = TEST_PCM_FORMAT.pcm_sample_size * seconds_per_item[item_id]
        sent = 0
        while sent < total:
            size = min(CHUNK_SIZE, total - sent)
            sent += size
            consumed[item_id] += size
            # audible PCM: the holdback reads zero-filled bytes as trailing silence
            yield (b"\x10\x20" * (size // 2 + 1))[:size]
            await asyncio.sleep(0)
        exhausted_at[item_id] = dict(consumed)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    return opened, consumed, exhausted_at


def _reported(mass: MagicMock) -> list[tuple[str, CrossfadeMode]]:
    """Return the crossfade modes published for each queue item, in order."""
    return [
        (call.kwargs["queue_item_id"], call.kwargs["queue_processing"].crossfade_mode)
        for call in mass.streams.audio_processing.update_item_context.call_args_list
    ]


async def _drain(stream: AsyncGenerator[bytes]) -> int:
    """Consume a flow stream, yielding to the loop like a real consumer does."""
    total = 0
    async for chunk in stream:
        total += len(chunk)
        await asyncio.sleep(0)
    return total


def _install_counting_mix(monkeypatch: pytest.MonkeyPatch, audio: StreamsAudio) -> list[None]:
    """Replace the mixer with the lossless concat stand-in, recording each invocation."""
    calls: list[None] = []

    async def _counting_mix(
        _smart_fade: object,
        *,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        calls.append(None)
        yield fade_out_part
        if isinstance(fade_in_part, bytes):
            yield fade_in_part
        else:
            async for fade_in_chunk in fade_in_part:
                yield fade_in_chunk

    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _counting_mix)
    return calls


@pytest.mark.parametrize("repeat_mode", [RepeatMode.ONE, RepeatMode.ALL])
async def test_flow_repeat_preload_preserves_progress_and_duration(
    monkeypatch: pytest.MonkeyPatch, repeat_mode: RepeatMode
) -> None:
    """Preloading a playing item cannot change its flow offset or full duration."""
    item = _queue_item("item-1", "Book", duration=120)
    item.streamdetails.seek_position = 59
    audio, _queue, mass = _flow_audio(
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
    controller = PlayerQueuesController.__new__(PlayerQueuesController)
    controller.mass = mass
    controller.logger = MagicMock()
    controller._queue_data = {queue.queue_id: data}
    mass.player_queues.queue_data.return_value = data
    mass.player_queues.get.return_value = queue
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    second_item.streamdetails.seek_position = 10
    audio, queue, mass = _flow_audio(
        monkeypatch, next_item=None, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, _exhausted = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    second_item.streamdetails.seek_position = 10
    audio, queue, mass = _flow_audio(
        monkeypatch, next_item=None, load_next=[second_item, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 2})
    mix_calls = _install_counting_mix(monkeypatch, audio)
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, _mass = _flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    other_item = _queue_item("item-3", "Other")
    audio, queue, _mass = _flow_audio(
        monkeypatch, next_item=other_item, load_next=[second_item, QueueEmpty]
    )
    opened, consumed, _exhausted_at = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, mass = _flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert _reported(mass) == [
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, mass = _flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    mass.player_queues.prepare_next_audio_buffer.return_value = None
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    mass.player_queues.prepare_next_audio_buffer.assert_called_once_with("queue-1", "item-1")


async def test_flow_reports_no_crossfade_when_the_transition_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transition that never happens is not reported as a crossfade."""
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, mass = _flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        crossfade_allowed=False,
    )
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert _reported(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
    ]


async def test_flow_reports_a_smart_fade_that_degraded_to_standard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A smart fade the mixer could not plan is reported as the standard one it became."""
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    degraded = StandardCrossFade(logger=MagicMock(), crossfade_duration=STANDARD_CROSSFADE_DURATION)
    overlap_size = TEST_PCM_FORMAT.pcm_sample_size * STANDARD_CROSSFADE_DURATION
    degraded.build(overlap_size, overlap_size, TEST_PCM_FORMAT)
    audio, queue, mass = _flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        build_result=degraded,
    )
    _install_item_streams(monkeypatch, audio, {"item-1": 60, "item-2": 60})

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    assert _reported(mass) == [
        ("item-1", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.DISABLED),
        ("item-2", CrossfadeMode.STANDARD_CROSSFADE),
        ("item-1", CrossfadeMode.STANDARD_CROSSFADE),
    ]


async def test_flow_reopens_the_incoming_track_when_the_prefetch_broke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefetch whose source failed is dropped so the track gets a fresh attempt."""
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, _mass = _flow_audio(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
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

    audio, queue, _mass = _flow_audio(monkeypatch, next_item=second_item, load_next=_load_next)
    opened, _consumed, _exhausted_at = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second", duration=20)
    audio, queue, _mass = _flow_audio(
        monkeypatch,
        next_item=second_item,
        load_next=[second_item, QueueEmpty],
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
    )
    _opened, _consumed, exhausted_at = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    second_item.streamdetails.duration = None
    audio, queue, _mass = _flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = _install_item_streams(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, _mass = _flow_audio(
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    # resuming with only 10 seconds of the track left
    second_item.streamdetails.seek_position = 290
    audio, queue, _mass = _flow_audio(
        monkeypatch, next_item=second_item, load_next=[second_item, QueueEmpty]
    )
    opened, _consumed, exhausted_at = _install_item_streams(
        monkeypatch, audio, {"item-1": 40, "item-2": 10}
    )

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # half of the 10s that remain, so the source is never read to its end in the background
    assert exhausted_at["item-1"]["item-2"] <= TEST_PCM_FORMAT.pcm_sample_size * 5 + CHUNK_SIZE
    assert opened.count("item-2") == 1


async def test_prefetch_handover_gives_up_on_a_stalled_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that stopped delivering must not hold the handover open."""
    monkeypatch.setattr(audio_module, "PREFETCH_HANDOVER_TIMEOUT", 0.1)
    prefetcher = audio_module._IncomingFadePrefetcher(
        cast("Any", MagicMock()), TEST_PCM_FORMAT, "session-1"
    )
    stalled = asyncio.Event()

    async def _stalled_stream() -> AsyncGenerator[bytes]:
        # the source went quiet: the collector blocks here, never seeing a new target
        await stalled.wait()
        yield b""

    streamdetails = SimpleNamespace(stream_error=False)
    queue_item = SimpleNamespace(queue_item_id="item-2", streamdetails=streamdetails)
    stream = _stalled_stream()
    prefetcher._queue_item_id = "item-2"
    prefetcher._streamdetails = cast("Any", streamdetails)
    prefetcher._seek_position = 0
    prefetcher._stream = stream
    prefetcher._chunks = deque()
    prefetcher._target = TEST_PCM_FORMAT.pcm_sample_size * 45
    prefetcher._task = asyncio.create_task(prefetcher._collect(stream, prefetcher._chunks))

    # the flow stream opens the track itself rather than waiting on a dead prefetch;
    # the timeout keeps a regression here a failure instead of a hung test run
    async with asyncio.timeout(10):
        assert await prefetcher.take(cast("Any", queue_item), 0) is None


async def test_enable_crossfade_mid_session_applies_after_current_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning crossfade on mid-session skips the current track and fades the next one."""
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    third_item = _queue_item("item-3", "Third")
    audio, queue, mass = _flow_audio(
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
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 40, "item-3": 40})
    mix_calls = _install_counting_mix(monkeypatch, audio)

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    await _drain(stream)

    # item-1's tail was never held back, so 1->2 cannot fade; only 2->3 does
    assert len(mix_calls) == 1
    assert _reported(mass) == [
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
    first_item = _queue_item("item-1", "First")
    second_item = _queue_item("item-2", "Second")
    audio, queue, mass = _flow_audio(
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
    _install_item_streams(monkeypatch, audio, {"item-1": 40, "item-2": 20})
    mix_calls = _install_counting_mix(monkeypatch, audio)

    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), TEST_PCM_FORMAT, session_id="session-1"
    )
    emitted = await _drain(stream)

    # item-1's held-back tail is flushed unfaded rather than blended or dropped
    assert len(mix_calls) == 0
    assert _reported(mass) == [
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
    first_item = _queue_item("item-1", "First", duration=20)
    second_item = _queue_item("item-2", "Second", duration=20)
    audio, queue, _mass = _flow_audio(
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
