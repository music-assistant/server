"""Tests for the crossfade boundary: its size and mode rules, and a stream whose mix fails."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails, TailOverlap

from music_assistant.constants import MIN_CROSSFADE_DURATION
from music_assistant.controllers.streams.audio import (
    StreamsAudio,
    applied_crossfade_mode,
    fade_in_share_seconds,
    fade_out_share_size,
    fade_window_seconds,
    frame_aligned_pcm_size,
    held_tail_seconds,
    min_fade_out_size,
    pcm_frame_size,
    tail_crossfade_mode,
)
from music_assistant.controllers.streams.constants import MIN_VOICE_OVER_DURATION
from music_assistant.controllers.streams.smart_fades.fades import (
    SmartCrossFade,
    StandardCrossFade,
    VoiceOverFade,
)
from music_assistant.controllers.streams.smart_fades.helpers import (
    ENDING_FADE_TAIL_DURATION,
    SMART_CROSSFADE_DURATION,
)
from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo

PCM_16_STEREO = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=2
)
PCM_24_STEREO = AudioFormat(
    content_type=ContentType.PCM_S24LE, sample_rate=44100, bit_depth=24, channels=2
)


@pytest.mark.parametrize(
    ("pcm_format", "expected"),
    [
        (PCM_16_STEREO, 4),
        (PCM_24_STEREO, 6),
        (
            AudioFormat(
                content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=1
            ),
            4,
        ),
    ],
)
def test_pcm_frame_size(pcm_format: AudioFormat, expected: int) -> None:
    """A frame is one sample of every channel."""
    assert pcm_frame_size(pcm_format) == expected


@pytest.mark.parametrize(
    ("seconds", "pcm_format", "expected"),
    [
        (8, PCM_16_STEREO, 8 * 32000),
        (0, PCM_16_STEREO, 0),
        # 0.100012 s of 24 bit stereo is 26463.2 bytes: down to the stereo frame below
        (0.100012, PCM_24_STEREO, 26460),
        # less than one frame is nothing
        (0.00001, PCM_24_STEREO, 0),
    ],
)
def test_frame_aligned_pcm_size(seconds: float, pcm_format: AudioFormat, expected: int) -> None:
    """A duration is its PCM size rounded down to whole frames."""
    size = frame_aligned_pcm_size(seconds, pcm_format)

    assert size == expected
    assert size % (pcm_format.bit_depth // 8 * pcm_format.channels) == 0


@pytest.mark.parametrize(
    ("crossfade_mode", "with_analysis", "expected"),
    [
        (CrossfadeMode.SMART_CROSSFADE, True, SMART_CROSSFADE_DURATION),
        (CrossfadeMode.SMART_CROSSFADE, False, ENDING_FADE_TAIL_DURATION),
        (CrossfadeMode.STANDARD_CROSSFADE, True, 8),
        (CrossfadeMode.STANDARD_CROSSFADE, False, 8),
        # a mode without a window of its own takes the standard one
        (CrossfadeMode.VOICE_OVER, True, 8),
    ],
)
def test_fade_window_seconds(
    crossfade_mode: CrossfadeMode, with_analysis: bool, expected: float
) -> None:
    """A smart fade has a window of its own; every other mode takes the standard one."""
    assert fade_window_seconds(crossfade_mode, 8, with_analysis=with_analysis) == expected


@pytest.mark.parametrize(
    ("crossfade_mode", "standard_duration", "item_duration", "expected"),
    [
        (CrossfadeMode.SMART_CROSSFADE, 8, 300, SMART_CROSSFADE_DURATION),
        (CrossfadeMode.STANDARD_CROSSFADE, 8, 300, 8),
        # a mode without a window of its own takes the standard one
        (CrossfadeMode.VOICE_OVER, 8, 300, 8),
        # at most half the item, whole seconds
        (CrossfadeMode.SMART_CROSSFADE, 8, 61, 30),
        (CrossfadeMode.STANDARD_CROSSFADE, 8, 16, 8),
        (CrossfadeMode.STANDARD_CROSSFADE, 8, 13, 6),
        # an unknown duration does not cap the window
        (CrossfadeMode.SMART_CROSSFADE, 8, None, SMART_CROSSFADE_DURATION),
        (CrossfadeMode.STANDARD_CROSSFADE, 8, 0, 8),
        # too short to carry a fade
        (CrossfadeMode.STANDARD_CROSSFADE, MIN_CROSSFADE_DURATION - 1, 300, 0),
        (CrossfadeMode.STANDARD_CROSSFADE, 8, 2 * MIN_CROSSFADE_DURATION - 1, 0),
        (CrossfadeMode.STANDARD_CROSSFADE, MIN_CROSSFADE_DURATION, 300, MIN_CROSSFADE_DURATION),
    ],
)
def test_held_tail_seconds_without_a_declared_overlap(
    crossfade_mode: CrossfadeMode,
    standard_duration: int,
    item_duration: float | None,
    expected: float,
) -> None:
    """Without a declared overlap the tail is the mode's window, capped at half the item."""
    held = held_tail_seconds(
        None, crossfade_mode, standard_duration, item_duration, with_analysis=True
    )

    assert held == expected


@pytest.mark.parametrize(
    ("item_duration", "expected"), [(300, ENDING_FADE_TAIL_DURATION), (31, 15)]
)
def test_held_tail_seconds_of_a_smart_fade_without_analysis(
    item_duration: float, expected: float
) -> None:
    """A smart fade that only follows the ending of a track holds back less of it."""
    held = held_tail_seconds(
        None, CrossfadeMode.SMART_CROSSFADE, 8, item_duration, with_analysis=False
    )

    assert held == expected


@pytest.mark.parametrize(
    ("overlap_seconds", "expected"),
    [
        (4.5, 4.5),
        # a voice-over is held exactly, however short against a crossfade's minimum
        (MIN_VOICE_OVER_DURATION, MIN_VOICE_OVER_DURATION),
        (MIN_VOICE_OVER_DURATION - 0.2, 0),
        # and however long against half the item or the mode's window
        (200.0, 200.0),
    ],
)
def test_held_tail_seconds_with_a_declared_overlap(overlap_seconds: float, expected: float) -> None:
    """A declared overlap is held back exactly, unless it is too short for a voice-over."""
    overlap = TailOverlap(duration=overlap_seconds, next_queue_item_id="item-2")

    held = held_tail_seconds(overlap, CrossfadeMode.VOICE_OVER, 8, 300, with_analysis=True)

    assert held == expected


def test_min_fade_out_size() -> None:
    """A voice-over needs less held tail than a crossfade."""
    second = PCM_16_STEREO.pcm_sample_size

    assert min_fade_out_size(CrossfadeMode.VOICE_OVER, PCM_16_STEREO) == int(
        second * MIN_VOICE_OVER_DURATION
    )
    for mode in (CrossfadeMode.STANDARD_CROSSFADE, CrossfadeMode.SMART_CROSSFADE):
        assert min_fade_out_size(mode, PCM_16_STEREO) == second * MIN_CROSSFADE_DURATION
    assert min_fade_out_size(CrossfadeMode.VOICE_OVER, PCM_16_STEREO) < min_fade_out_size(
        CrossfadeMode.STANDARD_CROSSFADE, PCM_16_STEREO
    )


@pytest.mark.parametrize(
    "requested_mode",
    [CrossfadeMode.SMART_CROSSFADE, CrossfadeMode.STANDARD_CROSSFADE, CrossfadeMode.VOICE_OVER],
)
def test_applied_crossfade_mode_of_a_standard_fade(requested_mode: CrossfadeMode) -> None:
    """A standard fade is applied as one, whatever mode it was built for."""
    smart_fade = MagicMock(spec=StandardCrossFade)

    assert applied_crossfade_mode(smart_fade, requested_mode) == CrossfadeMode.STANDARD_CROSSFADE


@pytest.mark.parametrize(
    ("fade_class", "requested_mode"),
    [
        (SmartCrossFade, CrossfadeMode.SMART_CROSSFADE),
        (VoiceOverFade, CrossfadeMode.VOICE_OVER),
    ],
)
def test_applied_crossfade_mode_of_another_fade(
    fade_class: type, requested_mode: CrossfadeMode
) -> None:
    """Any other fade applies the mode it was built for."""
    assert applied_crossfade_mode(MagicMock(spec=fade_class), requested_mode) == requested_mode


@pytest.mark.parametrize(
    ("timing", "pcm_format", "expected"),
    [
        # the pre-fade part and the overlap; the trimmed intro and the rest are the next track's
        (
            CrossfadeTimingInfo(
                pre_crossfade_duration=1.5,
                crossfade_duration=8.0,
                fadein_trimmed_duration=2.0,
                post_crossfade_duration=3.0,
            ),
            PCM_16_STEREO,
            int(9.5 * 32000),
        ),
        (CrossfadeTimingInfo(crossfade_duration=8.0), PCM_16_STEREO, 8 * 32000),
        (CrossfadeTimingInfo(), PCM_16_STEREO, 0),
        # 0.100012 s of 24 bit stereo is 26463.2 bytes: down to whole frames
        (
            CrossfadeTimingInfo(pre_crossfade_duration=0.000012, crossfade_duration=0.1),
            PCM_24_STEREO,
            26460,
        ),
    ],
)
def test_fade_out_share_size(
    timing: CrossfadeTimingInfo, pcm_format: AudioFormat, expected: int
) -> None:
    """The outgoing track's share of a mix is its pre-fade part and the overlap, in frames."""
    assert fade_out_share_size(timing, pcm_format) == expected


@pytest.mark.parametrize(
    ("timing", "expected"),
    [
        # the trimmed intro and the overlap; the pre-fade part is the outgoing track's
        (
            CrossfadeTimingInfo(
                pre_crossfade_duration=1.5,
                crossfade_duration=8.0,
                fadein_trimmed_duration=2.0,
                post_crossfade_duration=3.0,
            ),
            10.0,
        ),
        (CrossfadeTimingInfo(crossfade_duration=8.0), 8.0),
        (CrossfadeTimingInfo(), 0.0),
    ],
)
def test_fade_in_share_seconds(timing: CrossfadeTimingInfo, expected: float) -> None:
    """The incoming track's share of a mix is its trimmed intro and the overlap."""
    assert fade_in_share_seconds(timing) == expected


def _queue_item(media_type: MediaType, tail_overlap: TailOverlap | None = None) -> QueueItem:
    """
    Return a queue item with its stream details resolved.

    :param media_type: The type of the item.
    :param tail_overlap: The overlap its tail declares into the next item, if any.
    """
    item = QueueItem(queue_id="queue-1", queue_item_id="item-1", name="Item", duration=180)
    item.streamdetails = StreamDetails(
        provider="local--1",
        item_id="1",
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=media_type,
        tail_overlap=tail_overlap,
    )
    return item


@pytest.mark.parametrize("queue_mode", list(CrossfadeMode))
def test_tail_crossfade_mode_of_a_track(queue_mode: CrossfadeMode) -> None:
    """The end of a track mixes into the next item as the queue is set."""
    assert tail_crossfade_mode(queue_mode, _queue_item(MediaType.TRACK)) == queue_mode


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.PODCAST_EPISODE])
@pytest.mark.parametrize("queue_mode", list(CrossfadeMode))
def test_tail_crossfade_mode_of_an_item_that_is_not_a_track(
    queue_mode: CrossfadeMode, media_type: MediaType
) -> None:
    """The end of an item that is not a track is not mixed, whatever the queue's setting."""
    assert tail_crossfade_mode(queue_mode, _queue_item(media_type)) == CrossfadeMode.DISABLED


@pytest.mark.parametrize("media_type", [MediaType.TRACK, MediaType.PODCAST_EPISODE])
@pytest.mark.parametrize("queue_mode", list(CrossfadeMode))
def test_tail_crossfade_mode_of_a_declared_overlap(
    queue_mode: CrossfadeMode, media_type: MediaType
) -> None:
    """A declared overlap plays over the next item, whatever the item and the queue's setting."""
    overlap = TailOverlap(duration=5, next_queue_item_id="item-2")

    assert tail_crossfade_mode(queue_mode, _queue_item(media_type, overlap)) == (
        CrossfadeMode.VOICE_OVER
    )


def _second(index: int) -> bytes:
    """Return one second of PCM that differs from every other second, so order shows."""
    return bytes([index + 1]) * PCM_16_STEREO.pcm_sample_size


def _fade_stream_rig(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[StreamsAudio, SimpleNamespace, SimpleNamespace, list[object]]:
    """
    Build a stream per track of 16 seconds that fades into the next track.

    Returns the audio controller, the current item, the next item and the items whose
    stream was opened; the mixer is left for the test to patch.

    :param monkeypatch: Pytest's monkeypatch fixture.
    """
    current_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="current",
        name="Current",
        streamdetails=SimpleNamespace(
            duration=16,
            seek_position=0,
            seconds_streamed=0,
            uri="test://current",
            buffer=SimpleNamespace(eof=True, cancelled=False, has_error=False),
            is_realtime=False,
        ),
        extra_attributes={},
    )
    ready = asyncio.Event()
    ready.set()
    next_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="next",
        name="Next",
        streamdetails=SimpleNamespace(
            audio_format=PCM_16_STEREO,
            buffer=SimpleNamespace(
                eof=True,
                has_error=False,
                duration_available=16,
                ready=ready,
                is_valid=lambda: True,
            ),
            duration=16,
            seek_position=0,
            uri="test://next",
            is_realtime=False,
        ),
        extra_attributes={},
        available=True,
    )
    mass = MagicMock()
    mass.player_queues.get.return_value = SimpleNamespace(
        queue_id="queue-1", display_name="Queue", index_in_buffer=0
    )
    mass.player_queues.load_next_queue_item = AsyncMock(return_value=next_item)
    mass.player_queues.prepare_next_audio_buffer.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()
    audio.select_pcm_format = AsyncMock(return_value=PCM_16_STEREO)  # type: ignore[method-assign]
    audio.crossfade_allowed = MagicMock(return_value=True)  # type: ignore[method-assign]
    opened: list[object] = []

    async def _item_stream(
        queue_item: object, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        opened.append(queue_item)
        for index in range(16):
            yield _second(index)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    return audio, current_item, next_item, opened


def _fade_stream(audio: StreamsAudio, current_item: SimpleNamespace) -> AsyncGenerator[bytes]:
    """Return the stream of the current item with a standard crossfade of 8 seconds."""
    return audio.get_queue_item_stream_with_smartfade(
        cast("Any", SimpleNamespace(protocol_id="player-1", name="Player")),
        cast("Any", current_item),
        PCM_16_STEREO,
        crossfade_mode=CrossfadeMode.STANDARD_CROSSFADE,
        standard_crossfade_duration=8,
    )


def _standard_fade() -> SimpleNamespace:
    """Return a built fade of 8 seconds of overlap."""
    return SimpleNamespace(
        timing_info=CrossfadeTimingInfo(crossfade_duration=8.0, post_crossfade_duration=0.0)
    )


async def _failing_mix(smart_fade: object, **_kwargs: object) -> AsyncGenerator[bytes]:
    if smart_fade is not None:
        raise RuntimeError("mixer failed")
    yield b""  # pragma: no cover


async def _read_into(stream: AsyncGenerator[bytes], output: bytearray) -> None:
    """Read a stream to its end, keeping what it yields."""
    async for chunk in stream:
        output.extend(chunk)


@pytest.mark.parametrize("failing_step", ["build", "mix"])
async def test_item_stream_plays_its_tail_plainly_when_the_mix_fails(
    monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    """A mix that fails before it wrote anything leaves the track whole and hands nothing on."""
    audio, current_item, _next_item, opened = _fade_stream_rig(monkeypatch)
    if failing_step == "build":
        build = AsyncMock(side_effect=RuntimeError("mixer failed"))
    else:
        build = AsyncMock(return_value=_standard_fade())
        monkeypatch.setattr(audio.smart_fades_mixer, "mix", _failing_mix)
    monkeypatch.setattr(audio.smart_fades_mixer, "build", build)

    output = b"".join([chunk async for chunk in _fade_stream(audio, current_item)])

    build.assert_awaited_once()
    # every second of the track, once and in order: the held tail played after the body
    assert output == b"".join(_second(index) for index in range(16))
    # the next track's request plays it from its start, nothing waits for a mix
    assert "queue-1" not in audio._crossfade_handover
    assert "queue-1" not in audio._crossfade_pending
    assert opened == [current_item]
    assert current_item.streamdetails.seconds_streamed == 16


async def test_item_stream_ends_when_the_mix_fails_after_it_wrote_part_of_the_fade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mix that fails after part of it played ends the stream instead of repeating the tail."""
    audio, current_item, _next_item, _opened = _fade_stream_rig(monkeypatch)
    monkeypatch.setattr(audio.smart_fades_mixer, "build", AsyncMock(return_value=_standard_fade()))

    async def _mix_failing_midway(
        *_args: object, fade_out_part: bytes, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        yield fade_out_part[: PCM_16_STEREO.pcm_sample_size]
        raise RuntimeError("mixer failed")

    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _mix_failing_midway)
    output = bytearray()

    with pytest.raises(RuntimeError, match="mixer failed"):
        await _read_into(_fade_stream(audio, current_item), output)

    # the body before the held tail, then the one second the mix wrote
    assert bytes(output) == b"".join(_second(index) for index in range(9))
    assert "queue-1" not in audio._crossfade_handover
    assert "queue-1" not in audio._crossfade_pending
