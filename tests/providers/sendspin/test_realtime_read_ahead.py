"""
Tests how far a Sendspin session reads ahead of a source that delivers just-in-time.

A real playback session runs against a real PushStream on a manual clock that stands still
unless a test moves it, so the lead of the session is the audio it committed.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiosendspin.server.push_stream import DEFAULT_INITIAL_DELAY_US
from music_assistant_models.enums import CrossfadeMode, MediaType

from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.bridge_role import BridgePlayerRole
from music_assistant.providers.sendspin.playback import (
    _PRODUCER_BUFFER_LIMIT_US,
    _REALTIME_START_LEAD_US,
)
from tests.providers.sendspin.test_stream_start_queue import SLICE_US, _Start, _wait_for

# 50 seconds of audio, more than the session reads ahead of any source.
SOURCE_SLICES = 500
# A hold and ramp short enough to move the clock through without playing out what was sent.
HOLD_US = 1_000_000
RAMP_US = 2_000_000
# The lead a bridged player that buffers a lot needs, more than the start lead.
BRIDGE_REPLACE_LEAD_US = 8_000_000
# A start lead and a longer lead a speaker needs, scaled down so the session gets there fast.
SHORT_START_LEAD_US = 500_000
SPEAKER_LEAD_US = 1_000_000
# How long the source hands out nothing, as at the cold start of its next track.
SOURCE_STALL_US = 600_000


async def _start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_realtime: bool,
    crossfade_mode: CrossfadeMode,
    media_type: MediaType = MediaType.TRACK,
    clients: list[Any] | None = None,
    scheduling_role: BridgePlayerRole | None = None,
) -> _Start:
    """
    Start a session on a source that holds SOURCE_SLICES slices, on a queue that fades so.

    :param clients: The clients of the group, None for a group whose speakers need no lead.
    :param scheduling_role: A speaker whose lead the push stream schedules new audio at.
    """
    start = _Start(monkeypatch)
    session = start.harness.session
    if clients is not None:
        monkeypatch.setattr(session.player.api.group, "clients", clients)
    if scheduling_role is not None:
        push_stream = start.harness.push_stream
        # the push stream of the harness has no clients: give it the floor it keeps for this one
        monkeypatch.setattr(
            push_stream,
            "_min_send_ahead_us",
            lambda _audio_roles=None: push_stream._role_send_ahead_us(scheduling_role),
        )
    mass: Any = session.player.mass
    queue = mass.player_queues.get.return_value
    mass.streams.get_crossfade_mode.side_effect = lambda q: (
        crossfade_mode if q is queue else CrossfadeMode.DISABLED
    )
    monkeypatch.setattr(playback, "_REALTIME_LEAD_HOLD_US", HOLD_US)
    monkeypatch.setattr(playback, "_REALTIME_LEAD_RAMP_US", RAMP_US)
    monkeypatch.setattr(
        session,
        "_get_item_streamdetails",
        MagicMock(return_value=SimpleNamespace(is_realtime=is_realtime, media_type=media_type)),
    )
    start.harness.allow_source(SOURCE_SLICES)
    await session.start(MagicMock(source_id="queue-1", queue_item_id="item-1"))
    return start


def _lead_us(start: _Start) -> int:
    """Return how far the audio committed so far runs ahead of the clock."""
    if not start.commit_starts_us:
        return 0
    committed_end_us = start.commit_starts_us[-1] + start.commit_durations_us[-1]
    return committed_end_us - start.clock.now_us()


async def _settled_lead_us(start: _Start, minimum_us: int) -> int:
    """Wait until the session reached a lead past the minimum, and return the lead it holds."""
    await _wait_for(
        lambda: _lead_us(start) > minimum_us,
        lambda: f"the session reached a lead of only {_lead_us(start) / 1000:.0f} ms",
    )
    # what the session still produces now runs past the minimum
    await asyncio.sleep(0.05)
    return _lead_us(start)


async def test_send_ahead_of_a_just_in_time_source_grows_over_the_ramp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session reads 5 s ahead of a realtime source during the hold, and 30 s after the ramp."""
    start = await _start(
        monkeypatch, is_realtime=True, crossfade_mode=CrossfadeMode.STANDARD_CROSSFADE
    )
    try:
        # before its first commit the session counts what it queued as its lead, and that
        # commit is scheduled the initial delay ahead
        lead_us = await _settled_lead_us(start, _REALTIME_START_LEAD_US - SLICE_US)
        assert lead_us <= _REALTIME_START_LEAD_US + SLICE_US + DEFAULT_INITIAL_DELAY_US

        # the players play the lead down: the session tops it up, and no further
        start.clock.advance_us(HOLD_US)
        lead_us = await _settled_lead_us(start, _REALTIME_START_LEAD_US - SLICE_US)
        assert lead_us <= _REALTIME_START_LEAD_US + SLICE_US

        start.clock.advance_us(RAMP_US // 2)
        halfway_us = (_REALTIME_START_LEAD_US + _PRODUCER_BUFFER_LIMIT_US) // 2
        lead_us = await _settled_lead_us(start, halfway_us - SLICE_US)
        assert lead_us <= halfway_us + SLICE_US

        start.clock.advance_us(RAMP_US // 2)
        lead_us = await _settled_lead_us(start, _PRODUCER_BUFFER_LIMIT_US - SLICE_US)
        assert lead_us <= _PRODUCER_BUFFER_LIMIT_US + SLICE_US
    finally:
        await start.harness.close()


async def test_send_ahead_of_a_just_in_time_source_covers_the_lead_its_speakers_need(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """During the hold the session reads as far ahead as a speaker needs, when that is over 5 s."""
    role = BridgePlayerRole(client=MagicMock())
    role.setup_audio_requirements()
    role.set_timing(required_lead_time_ms=2500, min_buffer_ms=1000)
    # the bridged player plays on what it was handed, closer than this
    role.take_timed_clears(MagicMock(), lambda: BRIDGE_REPLACE_LEAD_US // 1000)
    start = await _start(
        monkeypatch,
        is_realtime=True,
        crossfade_mode=CrossfadeMode.STANDARD_CROSSFADE,
        clients=[SimpleNamespace(client_id="bridge-1", active_roles=[role])],
    )
    try:
        lead_us = await _settled_lead_us(start, BRIDGE_REPLACE_LEAD_US - SLICE_US)
        assert lead_us <= BRIDGE_REPLACE_LEAD_US + SLICE_US + DEFAULT_INITIAL_DELAY_US

        start.clock.advance_us(HOLD_US)
        lead_us = await _settled_lead_us(start, BRIDGE_REPLACE_LEAD_US - SLICE_US)
        assert lead_us <= BRIDGE_REPLACE_LEAD_US + SLICE_US
    finally:
        await start.harness.close()


@pytest.mark.parametrize(
    ("is_realtime", "crossfade_mode", "media_type"),
    [
        pytest.param(
            False, CrossfadeMode.STANDARD_CROSSFADE, MediaType.TRACK, id="buffered-source"
        ),
        pytest.param(True, CrossfadeMode.DISABLED, MediaType.TRACK, id="queue-without-crossfade"),
        pytest.param(True, CrossfadeMode.STANDARD_CROSSFADE, MediaType.RADIO, id="radio"),
    ],
)
async def test_session_reads_ahead_from_the_start_when_no_fade_waits_on_the_source(
    monkeypatch: pytest.MonkeyPatch,
    is_realtime: bool,
    crossfade_mode: CrossfadeMode,
    media_type: MediaType,
) -> None:
    """Without a fade that needs the source ahead, the session reads ahead as far as it can."""
    start = await _start(
        monkeypatch, is_realtime=is_realtime, crossfade_mode=crossfade_mode, media_type=media_type
    )
    try:
        await _wait_for(
            lambda: start.harness.source_reads > SOURCE_SLICES,
            lambda: f"the session read {start.harness.source_reads} of {SOURCE_SLICES} slices",
        )
        assert _lead_us(start) > _PRODUCER_BUFFER_LIMIT_US
    finally:
        await start.harness.close()


async def test_a_stalled_source_leaves_no_gap_when_a_speaker_needs_more_than_the_start_lead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A source that hands out nothing for a while moves no play timeline, whatever lead is needed.

    The push stream schedules new audio the lead its speakers need ahead and moves the timeline
    of every player on when audio comes later. The session reads further ahead than that, so a
    stall of the source, such as the cold start of its next track, costs only what it read ahead.
    """
    monkeypatch.setattr(playback, "_REALTIME_START_LEAD_US", SHORT_START_LEAD_US)
    role = BridgePlayerRole(client=MagicMock())
    role.setup_audio_requirements()
    role.set_timing(required_lead_time_ms=SPEAKER_LEAD_US // 1000, min_buffer_ms=0)
    start = await _start(
        monkeypatch,
        is_realtime=True,
        crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        clients=[SimpleNamespace(client_id="bridge-1", active_roles=[role])],
        scheduling_role=role,
    )
    # the session holds its lead for the whole test
    monkeypatch.setattr(playback, "_REALTIME_LEAD_HOLD_US", 3_600_000_000)

    async def _play(duration_us: int) -> None:
        """Play on one slice at a time, letting the session top up what it reads ahead."""
        for _ in range(duration_us // SLICE_US):
            start.clock.advance_us(SLICE_US)
            await _settled_lead_us(start, SPEAKER_LEAD_US - SLICE_US)

    try:
        await _settled_lead_us(start, SPEAKER_LEAD_US)
        # play the first commit's lead out, so the session holds only what it reads ahead
        start.clock.advance_us(SPEAKER_LEAD_US)
        await _play(5 * SLICE_US)

        start.harness.allow_source(start.harness.source_reads - 1)
        start.clock.advance_us(SOURCE_STALL_US)
        await asyncio.sleep(0.05)
        start.harness.allow_source(None)
        await _play(5 * SLICE_US)

        assert sum(start.moves_us()) == 0
    finally:
        await start.harness.close()
