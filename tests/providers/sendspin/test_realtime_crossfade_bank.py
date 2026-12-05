"""
Tests that a Sendspin session leaves a crossfade to a source that delivers just-in-time.

A real playback session runs against a real PushStream on a manual clock that stands still
unless a test moves it, so the lead of the session is the audio it committed. The source of
the track is a stand-in buffer whose lead beyond the reader the test sets.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiosendspin.server.push_stream import DEFAULT_INITIAL_DELAY_US
from music_assistant_models.enums import CrossfadeMode, MediaType

from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import _FADE_BANK_MIN_LEAD_US
from tests.providers.sendspin.test_stream_start_queue import SLICE_US, _Start, _wait_for

if TYPE_CHECKING:
    from typing import Any

# 20 seconds of audio, far more than the lead the session keeps while its source falls short.
SOURCE_SLICES = 200
CROSSFADE_S = 8


def _realtime_track(
    monkeypatch: pytest.MonkeyPatch,
    start: _Start,
    *,
    crossfade_mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE,
    media_type: MediaType = MediaType.TRACK,
    is_realtime: bool = True,
    eof: bool = False,
    flow_mode: bool = True,
) -> SimpleNamespace:
    """
    Let the session stream a track whose source buffer is returned for the test to steer.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param start: The session to stream the track.
    :param crossfade_mode: The crossfade mode of the queue.
    :param media_type: The media type of the item.
    :param is_realtime: Whether the source hands its audio over just-in-time.
    :param eof: Whether the source delivered all of its audio.
    :param flow_mode: Whether the queue streams its items in one flow stream.
    """
    source_buffer = SimpleNamespace(eof=eof, seconds_ahead=0)
    streamdetails = SimpleNamespace(
        media_type=media_type, is_realtime=is_realtime, buffer=source_buffer
    )
    mass: Any = start.harness.session.player.mass
    queue = mass.player_queues.queue_data_or_none.return_value.queue
    queue.flow_mode = flow_mode
    queue.index_in_buffer = 0
    track = MagicMock(media_type=media_type, streamdetails=streamdetails)
    # a flow stream reads the item at the buffer index, a per-item stream the item it streams
    other_track = MagicMock(media_type=media_type, streamdetails=SimpleNamespace(is_realtime=False))
    mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: (
        track if (item_id == 0) == flow_mode else other_track
    )
    mass.streams.get_crossfade_mode.return_value = crossfade_mode
    monkeypatch.setattr(playback, "get_standard_crossfade_duration", lambda _mass: CROSSFADE_S)
    monkeypatch.setattr(playback, "_FADE_BANK_POLL_S", 0.001)
    return source_buffer


async def _play(start: _Start) -> None:
    """Start the session on a source that holds SOURCE_SLICES slices."""
    start.harness.allow_source(SOURCE_SLICES)
    await start.harness.session.start(MagicMock())


def _lead_us(start: _Start) -> int:
    """Return how far the audio committed so far runs ahead of the clock."""
    if not start.commit_starts_us:
        return 0
    committed_end_us = start.commit_starts_us[-1] + start.commit_durations_us[-1]
    return committed_end_us - start.clock.now_us()


async def _settled_lead_us(start: _Start) -> int:
    """Wait until the session holds its lead past the minimum, and return that lead."""
    await _wait_for(
        lambda: _lead_us(start) > _FADE_BANK_MIN_LEAD_US,
        lambda: f"the session reached a lead of only {_lead_us(start) / 1000:.0f} ms",
    )
    # what the session still produces now runs past the minimum
    await asyncio.sleep(0.05)
    return _lead_us(start)


@pytest.mark.parametrize("flow_mode", [True, False], ids=["flow-stream", "per-item-stream"])
async def test_session_leaves_a_crossfade_to_a_source_that_delivers_just_in_time(
    monkeypatch: pytest.MonkeyPatch, flow_mode: bool
) -> None:
    """Past its minimum lead, the session reads on only while the source is a crossfade ahead."""
    start = _Start(monkeypatch)
    source_buffer = _realtime_track(monkeypatch, start, flow_mode=flow_mode)
    try:
        await _play(start)
        # before its first commit the session counts what it queued as its lead, and that
        # commit is scheduled the initial delay ahead
        assert (
            await _settled_lead_us(start)
            <= _FADE_BANK_MIN_LEAD_US + SLICE_US + DEFAULT_INITIAL_DELAY_US
        )

        # the players play the lead down: the session tops it up, and no further
        start.clock.advance_us(2_000_000)
        assert await _settled_lead_us(start) <= _FADE_BANK_MIN_LEAD_US + SLICE_US

        source_buffer.seconds_ahead = CROSSFADE_S
        await _wait_for(
            lambda: start.harness.source_reads > SOURCE_SLICES,
            lambda: f"the session read {start.harness.source_reads} of {SOURCE_SLICES} slices",
        )
    finally:
        await start.harness.close()


@pytest.mark.parametrize(
    "track",
    [
        pytest.param({"crossfade_mode": CrossfadeMode.DISABLED}, id="queue-without-crossfade"),
        pytest.param({"eof": True}, id="source-delivered-all"),
        pytest.param({"is_realtime": False}, id="buffered-source"),
        pytest.param({"media_type": MediaType.PODCAST_EPISODE}, id="not-a-track"),
    ],
)
async def test_session_reads_ahead_when_no_crossfade_waits_on_the_source(
    monkeypatch: pytest.MonkeyPatch, track: dict[str, Any]
) -> None:
    """The session reads as far ahead as its source lets it, when no crossfade needs the source."""
    start = _Start(monkeypatch)
    _realtime_track(monkeypatch, start, **track)
    try:
        await _play(start)

        await _wait_for(
            lambda: start.harness.source_reads > SOURCE_SLICES,
            lambda: f"the session read {start.harness.source_reads} of {SOURCE_SLICES} slices",
        )
    finally:
        await start.harness.close()
