"""Tests for pacing a track that follows DSP changes from when the track before runs out."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import PacingProfile
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.helpers.audio import realtime_pcm_pacer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

QUEUE_ID = "q1"
# 16000 bytes per second
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)


def _make_controller(clock: list[float] | None = None) -> StreamsController:
    """
    Build a bare controller carrying only the record of live track ends.

    :param clock: The time the controller reads, in place of the event loop's.
    """
    controller = StreamsController.__new__(StreamsController)
    controller.mass = MagicMock(loop=asyncio.get_running_loop())
    if clock is not None:
        controller.mass.loop = MagicMock(time=lambda: clock[0])
    controller._live_item_stream_ends = {}
    return controller


async def _one_second() -> AsyncGenerator[bytes]:
    """Yield one second of silence, produced at once."""
    for _ in range(10):
        yield b"\x00" * 1600


async def _play(controller: StreamsController, session_id: str) -> None:
    """Hand a one second track over in full, within the head start so nothing waits."""
    async for _ in controller._pace_live_item_stream(
        _one_second(), PCM_FORMAT, QUEUE_ID, session_id, "item-1", PacingProfile.BUFFERED
    ):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(("next_session", "chained"), [("s1", True), ("s2", False)])
async def test_the_next_track_of_a_session_starts_when_the_one_before_runs_out(
    next_session: str, chained: bool
) -> None:
    """The next track of the session paces from the end of the track before, another not."""
    clock = [100.0]
    controller = _make_controller(clock)
    pacer_starts: list[float] = []

    def _pacer(*args: Any) -> AsyncGenerator[bytes]:
        pacer_starts.append(args[4])
        return realtime_pcm_pacer(*args)

    with (
        patch(
            "music_assistant.controllers.streams.controller.output_pace",
            return_value=(1.0, 5.0, 2.0),
        ),
        patch("music_assistant.controllers.streams.controller.realtime_pcm_pacer", _pacer),
    ):
        await _play(controller, "s1")
        first_end = controller._live_item_stream_ends[QUEUE_ID].time
        assert first_end == pytest.approx(101.0)
        clock[0] = 100.5

        await _play(controller, next_session)

    ended = controller._live_item_stream_ends[QUEUE_ID]
    assert ended.session_id == next_session
    assert pacer_starts[1] == (first_end if chained else 100.5)
    assert ended.time == pytest.approx(102.0 if chained else 101.5)
    assert ended.seconds == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_a_track_the_player_left_early_records_nothing() -> None:
    """Only a track handed over in full tells when the player runs out of audio."""
    controller = _make_controller()
    with patch(
        "music_assistant.controllers.streams.controller.output_pace", return_value=(1.0, 5.0, 2.0)
    ):
        stream = controller._pace_live_item_stream(
            _one_second(), PCM_FORMAT, QUEUE_ID, "s1", "item-1", PacingProfile.BUFFERED
        )
        await anext(stream)
        await stream.aclose()

    assert QUEUE_ID not in controller._live_item_stream_ends


@pytest.mark.asyncio
async def test_a_live_track_is_handed_over_no_faster_than_it_plays() -> None:
    """Past its head start a track that follows DSP changes takes as long as it plays."""
    controller = _make_controller()
    loop = asyncio.get_running_loop()

    async def _two_seconds() -> AsyncGenerator[bytes]:
        for _ in range(20):
            yield b"\x00" * 1600

    with patch(
        "music_assistant.controllers.streams.controller.output_pace", return_value=(1.0, 0.5, 2.0)
    ):
        start = loop.time()
        async for _ in controller._pace_live_item_stream(
            _two_seconds(), PCM_FORMAT, QUEUE_ID, "s1", "item-1", PacingProfile.BUFFERED
        ):
            pass

    # 1.5 s of the track lie past the head start
    assert loop.time() - start > 1.0
