"""
Tests that a Sendspin session leaves a crossfade to a source that delivers just-in-time.

A real playback session runs against a real PushStream on a manual clock that stands still
unless a test moves it, so the lead of the session is the audio it committed. Whether the
source of the track is short of a crossfade is the streams controller's answer, which the test
sets.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiosendspin.server.push_stream import DEFAULT_INITIAL_DELAY_US

from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import _FADE_BANK_MIN_LEAD_US
from tests.providers.sendspin.test_stream_start_queue import SLICE_US, _Start, _wait_for

if TYPE_CHECKING:
    from typing import Any

# 20 seconds of audio, far more than the lead the session keeps while its source falls short.
SOURCE_SLICES = 200


def _source_short_of_crossfade(monkeypatch: pytest.MonkeyPatch, start: _Start) -> MagicMock:
    """
    Return the streams controller's check, which the test steers, for the session to ask.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param start: The session that streams the track.
    """
    mass: Any = start.harness.session.player.mass
    monkeypatch.setattr(playback, "_FADE_BANK_POLL_S", 0.001)
    check: MagicMock = mass.streams.audio.source_short_of_crossfade
    return check


async def _play(start: _Start, media: MagicMock) -> None:
    """Start the session on a source that holds SOURCE_SLICES slices."""
    start.harness.allow_source(SOURCE_SLICES)
    await start.harness.session.start(media)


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


async def test_session_leaves_a_crossfade_to_a_source_that_delivers_just_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past its minimum lead, the session reads on only while the source is a crossfade ahead."""
    start = _Start(monkeypatch)
    check = _source_short_of_crossfade(monkeypatch, start)
    check.return_value = True
    media = MagicMock(source_id="queue-1", queue_item_id="item-1")
    try:
        await _play(start, media)
        # before its first commit the session counts what it queued as its lead, and that
        # commit is scheduled the initial delay ahead
        assert (
            await _settled_lead_us(start)
            <= _FADE_BANK_MIN_LEAD_US + SLICE_US + DEFAULT_INITIAL_DELAY_US
        )
        check.assert_called_with("queue-1", "item-1")

        # the players play the lead down: the session tops it up, and no further
        start.clock.advance_us(2_000_000)
        assert await _settled_lead_us(start) <= _FADE_BANK_MIN_LEAD_US + SLICE_US

        check.return_value = False
        await _wait_for(
            lambda: start.harness.source_reads > SOURCE_SLICES,
            lambda: f"the session read {start.harness.source_reads} of {SOURCE_SLICES} slices",
        )
    finally:
        await start.harness.close()


@pytest.mark.parametrize(
    ("source_id", "short_of_crossfade"),
    [
        pytest.param("queue-1", False, id="source-a-crossfade-ahead"),
        pytest.param(None, True, id="not-from-a-queue"),
    ],
)
async def test_session_reads_ahead_when_no_crossfade_waits_on_the_source(
    monkeypatch: pytest.MonkeyPatch, source_id: str | None, short_of_crossfade: bool
) -> None:
    """The session reads as far ahead as its source lets it, when no crossfade needs the source."""
    start = _Start(monkeypatch)
    _source_short_of_crossfade(monkeypatch, start).return_value = short_of_crossfade
    try:
        await _play(start, MagicMock(source_id=source_id, queue_item_id="item-1"))

        await _wait_for(
            lambda: start.harness.source_reads > SOURCE_SLICES,
            lambda: f"the session read {start.harness.source_reads} of {SOURCE_SLICES} slices",
        )
    finally:
        await start.harness.close()
