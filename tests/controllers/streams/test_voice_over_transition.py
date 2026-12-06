"""Tests for the flow stream's voice over: a declared tail overlap into the next track."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

from music_assistant_models.enums import CrossfadeMode, MediaType
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.streamdetails import TailOverlap

from music_assistant.controllers.streams import audio as audio_module
from music_assistant.controllers.streams.constants import MIN_VOICE_OVER_DURATION, VOICE_OVER_RAMP
from tests.controllers.streams.transition_rig import (
    CLIP_SECONDS,
    OVERLAP,
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    TRACK_SECONDS,
    drain_flow_stream,
    reported_crossfade_modes,
    track_without_overlap,
    voice_over_clip,
    voice_over_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import pytest

    from music_assistant.controllers.streams.audio import StreamsAudio


def _install_item_streams(monkeypatch: pytest.MonkeyPatch, audio: StreamsAudio) -> None:
    """Serve each queue item for the length of its declared duration."""

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        seconds = queue_item.streamdetails.duration - int(queue_item.streamdetails.seek_position)
        marker = 0x10 if queue_item.queue_item_id == "item-1" else 0x40
        for _ in range(seconds):
            yield bytes([marker]) * SAMPLE_SIZE
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)


def _flow(audio: StreamsAudio, queue: SimpleNamespace, start: SimpleNamespace) -> Any:
    """Open the flow stream for the queue, starting at the given item."""
    return audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", start), TEST_PCM_FORMAT, session_id="session-1"
    )


async def test_clip_plays_over_the_start_of_the_declared_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clip's declared tail is held back and mixed over the track, credited to the clip."""
    clip = voice_over_clip()
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    audio, queue, mass = voice_over_flow_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(_flow(audio, queue, clip))

    build = cast("Any", audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    kwargs = build.await_args.kwargs
    assert kwargs["mode"] == CrossfadeMode.VOICE_OVER
    assert len(kwargs["fade_out_data"]) == OVERLAP * SAMPLE_SIZE
    assert kwargs["fade_in_bytes_len"] == int((OVERLAP + VOICE_OVER_RAMP) * SAMPLE_SIZE)
    # the overlap is heard once: the clip's tail is summed into the track's start
    assert len(output) == (CLIP_SECONDS + TRACK_SECONDS - OVERLAP) * SAMPLE_SIZE
    flow_log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    assert flow_log[0].seconds_streamed == CLIP_SECONDS
    assert track.streamdetails.seek_position == OVERLAP
    assert reported_crossfade_modes(mass)[-2:] == [
        ("item-2", CrossfadeMode.VOICE_OVER),
        ("item-1", CrossfadeMode.VOICE_OVER),
    ]


async def test_clip_tail_plays_plainly_when_another_item_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared overlap never plays into an item it was not planned against."""
    clip = voice_over_clip()
    other = track_without_overlap("item-3", "Other")
    other.streamdetails.duration = TRACK_SECONDS
    audio, queue, _mass = voice_over_flow_audio(
        monkeypatch, next_item=other, load_next=[other, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(_flow(audio, queue, clip))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([0x10]) * CLIP_SECONDS * SAMPLE_SIZE + (
        bytes([0x40]) * TRACK_SECONDS * SAMPLE_SIZE
    )


async def test_clip_tail_plays_plainly_when_the_loaded_item_is_not_the_declared_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue that changed after the tail was held back gets the held tail plainly."""
    clip = voice_over_clip()
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    other = track_without_overlap("item-3", "Other")
    other.streamdetails.duration = TRACK_SECONDS
    # the declared track is next while the tail is held back; another one is loaded
    audio, queue, _mass = voice_over_flow_audio(
        monkeypatch, next_item=track, load_next=[other, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(_flow(audio, queue, clip))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([0x10]) * CLIP_SECONDS * SAMPLE_SIZE + (
        bytes([0x40]) * TRACK_SECONDS * SAMPLE_SIZE
    )
    assert other.streamdetails.seek_position == 0


async def test_an_overlap_below_the_floor_is_a_plain_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared overlap too short to be heard holds nothing back and mixes nothing."""
    clip = voice_over_clip()
    clip.streamdetails.tail_overlap = TailOverlap(
        duration=MIN_VOICE_OVER_DURATION - 0.2, next_queue_item_id="item-2"
    )
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    audio, queue, _mass = voice_over_flow_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(_flow(audio, queue, clip))

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert output == bytes([0x10]) * CLIP_SECONDS * SAMPLE_SIZE + (
        bytes([0x40]) * TRACK_SECONDS * SAMPLE_SIZE
    )
    assert track.streamdetails.seek_position == 0


def _prefetcher(next_item: SimpleNamespace) -> tuple[Any, list[str]]:
    """Build a prefetcher whose queue has the given next item, logging the streams it opens."""
    audio = MagicMock()
    audio.mass.player_queues.get_next_item.return_value = next_item
    opened: list[str] = []

    def _item_stream(queue_item: SimpleNamespace, **_kwargs: object) -> AsyncGenerator[bytes]:
        opened.append(queue_item.queue_item_id)

        async def _stream() -> AsyncGenerator[bytes]:
            for _ in range(TRACK_SECONDS):
                yield bytes([0x40]) * SAMPLE_SIZE
                await asyncio.sleep(0)

        return _stream()

    audio.get_queue_item_stream.side_effect = _item_stream
    prefetcher = audio_module._IncomingFadePrefetcher(audio, TEST_PCM_FORMAT, "session-1")
    return prefetcher, opened


async def test_prefetch_gathers_the_declared_overlap_and_ramp() -> None:
    """The incoming prefetch covers the declared overlap plus the ramp back to full level."""
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    prefetcher, opened = _prefetcher(track)
    queue = SimpleNamespace(queue_id="queue-1")

    prefetcher.ensure_started(
        cast("Any", queue), cast("Any", voice_over_clip()), CrossfadeMode.VOICE_OVER, 8
    )

    assert opened == ["item-2"]
    assert prefetcher._target == int(SAMPLE_SIZE * (OVERLAP + VOICE_OVER_RAMP))
    await prefetcher.close()


async def test_no_prefetch_when_the_next_item_is_not_the_declared_one() -> None:
    """A declared overlap never prefetches an item it was not planned against."""
    other = track_without_overlap("item-3", "Other")
    other.streamdetails.duration = TRACK_SECONDS
    prefetcher, opened = _prefetcher(other)
    queue = SimpleNamespace(queue_id="queue-1")

    prefetcher.ensure_started(
        cast("Any", queue), cast("Any", voice_over_clip()), CrossfadeMode.VOICE_OVER, 8
    )

    assert opened == []
    assert prefetcher._task is None


async def test_clip_plays_over_the_track_with_crossfade_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The voice over is the clip's own transition, not the queue's crossfade."""
    clip = voice_over_clip()
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    audio, queue, _mass = voice_over_flow_audio(
        monkeypatch,
        next_item=track,
        load_next=[track, QueueEmpty],
        crossfade_mode=CrossfadeMode.DISABLED,
    )
    _install_item_streams(monkeypatch, audio)

    output = await drain_flow_stream(_flow(audio, queue, clip))

    build = cast("Any", audio.smart_fades_mixer.build)
    build.assert_awaited_once()
    assert build.await_args.kwargs["mode"] == CrossfadeMode.VOICE_OVER
    assert len(output) == (CLIP_SECONDS + TRACK_SECONDS - OVERLAP) * SAMPLE_SIZE
    assert track.streamdetails.seek_position == OVERLAP


async def test_track_after_the_voice_over_crossfades_as_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The boundary after the voice over is the queue's own crossfade."""
    clip = voice_over_clip()
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    third = track_without_overlap("item-3", "Third")
    third.streamdetails.duration = TRACK_SECONDS
    audio, queue, mass = voice_over_flow_audio(
        monkeypatch, next_item=track, load_next=[track, third, QueueEmpty]
    )
    mass.player_queues.get_next_item.side_effect = lambda _queue_id, item_id: (
        track if item_id == "item-1" else third
    )
    _install_item_streams(monkeypatch, audio)

    await drain_flow_stream(_flow(audio, queue, clip))

    build = cast("Any", audio.smart_fades_mixer.build)
    assert [call.kwargs["mode"] for call in build.await_args_list] == [
        CrossfadeMode.VOICE_OVER,
        CrossfadeMode.STANDARD_CROSSFADE,
    ]


async def test_a_track_that_declares_its_own_overlap_is_still_crossfaded_into(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declaration covers the item's own tail only; the boundary before it is the queue's."""
    first = track_without_overlap("item-0", "First")
    first.streamdetails.duration = TRACK_SECONDS
    declaring = voice_over_clip(next_queue_item_id="item-2")
    declaring.media_type = MediaType.TRACK
    declaring.streamdetails.duration = TRACK_SECONDS
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    audio, queue, mass = voice_over_flow_audio(
        monkeypatch, next_item=declaring, load_next=[declaring, track, QueueEmpty]
    )
    mass.player_queues.get_next_item.side_effect = lambda _queue_id, item_id: (
        declaring if item_id == "item-0" else track
    )
    _install_item_streams(monkeypatch, audio)

    await drain_flow_stream(_flow(audio, queue, first))

    build = cast("Any", audio.smart_fades_mixer.build)
    assert [call.kwargs["mode"] for call in build.await_args_list] == [
        CrossfadeMode.STANDARD_CROSSFADE,
        CrossfadeMode.VOICE_OVER,
    ]


async def test_clip_cuts_to_the_track_when_its_audio_is_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track that shows up with less than the floor of the tail left gets a plain cut."""
    clip = voice_over_clip()
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    track.streamdetails.buffer.ready.clear()
    audio, queue, _mass = voice_over_flow_audio(
        monkeypatch, next_item=track, load_next=[track, QueueEmpty]
    )
    _install_item_streams(monkeypatch, audio)
    # the play-out paces itself at playback speed; this test is about what is left of it
    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _no_wait)

    output = bytearray()
    async for chunk in _flow(audio, queue, clip):
        output.extend(chunk)
        # the track's audio turns up with only half a second of the tail left
        if len(output) >= (CLIP_SECONDS - 0.5) * SAMPLE_SIZE:
            track.streamdetails.buffer.ready.set()

    cast("Any", audio.smart_fades_mixer.build).assert_not_awaited()
    assert bytes(output) == bytes([0x10]) * CLIP_SECONDS * SAMPLE_SIZE + (
        bytes([0x40]) * TRACK_SECONDS * SAMPLE_SIZE
    )
