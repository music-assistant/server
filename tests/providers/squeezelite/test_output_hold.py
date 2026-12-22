"""
Tests for the output hold of a squeezelite Sendspin bridge.

A steady lateness is the player's output buffer. These tests use the bridge rig
for a session, and a plain run of reports for the decision itself.
"""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from music_assistant.providers.squeezelite.bridge_sync import MAX_START_JUMP_MS, START_TOLERANCE_MS
from music_assistant.providers.squeezelite.sendspin_bridge import (
    ALIGN_TIMEOUT_US,
    MAX_OFF_TIMELINE_US,
    MAX_OUTPUT_DELAY_ADJUSTMENTS,
    MAX_OUTPUT_DELAY_US,
    OUTPUT_DELAY_FILL_US,
    OUTPUT_DELAY_MEASURE_US,
    OUTPUT_DELAY_MIN_REPORTS,
    OUTPUT_DELAY_MIN_US,
    OUTPUT_DELAY_REPORT_GAP_US,
    OUTPUT_DELAY_REVEAL_US,
    OUTPUT_DELAY_STABLE_MS,
    OUTPUT_DELAY_STABLE_US,
    OUTPUT_DELAY_TOLERANCE_US,
    _is_commanded_lead,
    _stable_hold_us,
)
from tests.providers.squeezelite.test_sendspin_bridge import (
    MODULE,
    PLAYER_ID,
    SECOND,
    _Rig,
    _settle,
)


@pytest.fixture
def hold_reports() -> deque[tuple[int, float]]:
    """Return an empty run of timeline reports, ``(server time, error in ms)``."""
    return deque()


@pytest.fixture
async def rig() -> AsyncGenerator[_Rig]:
    """Return a bridge of a player that is not registered with Sendspin yet."""
    rig = _Rig()
    rig.protocol.player_artwork_url = MagicMock(side_effect=lambda url: url)
    yield rig
    await rig.close()


@pytest.fixture(autouse=True)
def _timing() -> Any:
    """Take real time out of the bridge, as the bridge tests do."""
    with (
        patch(f"{MODULE}.WRITE_INTERVAL", 0),
        patch(f"{MODULE}.STATUS_POLL_INTERVAL", 60),
        patch(f"{MODULE}.STATUS_POLL_INTERVAL_FAST", 60),
    ):
        yield


def test_a_hold_needs_the_stable_interval(hold_reports: deque[tuple[int, float]]) -> None:
    """Four reports inside the interval are not yet a hold. The report that spans it is."""
    step = 250_000
    for index in range(OUTPUT_DELAY_MIN_REPORTS):
        assert _stable_hold_us(hold_reports, index * step, 2160.0) is None
    hold_us = _stable_hold_us(hold_reports, OUTPUT_DELAY_MIN_REPORTS * step, 2160.0)
    assert hold_us == pytest.approx(2_160_000, abs=1_000)


def test_a_step_larger_than_the_stable_band_is_not_a_hold(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """A stall moves. It does not become the start offset."""
    for index in range(8):
        error_ms = index * (OUTPUT_DELAY_STABLE_MS + 1)
        assert _stable_hold_us(hold_reports, index * 250_000, error_ms) is None


def test_a_delay_that_grows_by_less_than_the_band_is_not_a_hold(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """Fifty milliseconds a report stays under the band, and the interval does not."""
    hold_us = None
    for index in range(40):
        # Past the start jump, so the average alone would be saved.
        hold_us = _stable_hold_us(hold_reports, index * 50_000, 2_000.0 + index * 50.0)
    assert hold_us is None


def test_a_climb_that_levels_off_is_the_hold_once_the_climb_has_aged_out(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """The climb stays in the window until the level delay has spanned the interval."""
    for index in range(8):
        assert _stable_hold_us(hold_reports, index * 50_000, 1_800.0 + index * 50.0) is None
    base_us = 8 * 50_000
    hold_us = None
    for index in range(20):
        hold_us = _stable_hold_us(hold_reports, base_us + index * 50_000, 2_160.0)
    assert hold_us == pytest.approx(2_160_000, abs=1_000)


def test_an_early_run_is_not_a_hold(hold_reports: deque[tuple[int, float]]) -> None:
    """A player that stays early was told to start too soon. That is not a buffer."""
    hold_us = None
    for index in range(6):
        hold_us = _stable_hold_us(hold_reports, index * 250_000, -500.0)
    assert hold_us is None


def test_a_lateness_shorter_than_the_minimum_hold_is_not_a_hold(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """A lateness the next start does not treat as a hold is not stored."""
    short_ms = OUTPUT_DELAY_MIN_US / 1000 - 10
    hold_us = None
    for index in range(6):
        hold_us = _stable_hold_us(hold_reports, index * 250_000, short_ms)
    assert hold_us is None


def test_the_minimum_lateness_is_a_hold(hold_reports: deque[tuple[int, float]]) -> None:
    """The shortest lateness the next start treats as a hold is stored."""
    hold_ms = OUTPUT_DELAY_MIN_US / 1000
    hold_us = None
    for index in range(6):
        hold_us = _stable_hold_us(hold_reports, index * 250_000, hold_ms)
    assert hold_us == OUTPUT_DELAY_MIN_US


def test_a_lateness_inside_the_start_jump_is_a_hold(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """A lateness the start jump can correct is the buffer once it has stayed put."""
    hold_us = None
    for index in range(6):
        hold_us = _stable_hold_us(hold_reports, index * 250_000, 500.0)
    assert hold_us == pytest.approx(500_000, abs=1_000)


def test_a_hold_is_capped(hold_reports: deque[tuple[int, float]]) -> None:
    """A measured hold cannot tell the player to start more than the cap earlier."""
    hold_us = None
    for index in range(6):
        hold_us = _stable_hold_us(hold_reports, index * 250_000, 9_000.0)
    assert hold_us == MAX_OUTPUT_DELAY_US


def test_a_hold_stays_once_reports_are_older_than_the_interval(
    hold_reports: deque[tuple[int, float]],
) -> None:
    """The sample that opens the interval is kept, so a long run is still a hold."""
    hold_us = None
    last_us = 0
    for index in range(20):
        last_us = index * 250_000
        hold_us = _stable_hold_us(hold_reports, last_us, 2160.0)
    assert hold_us == pytest.approx(2_160_000, abs=1_000)
    assert last_us - hold_reports[0][0] >= OUTPUT_DELAY_STABLE_US


def test_the_commanded_lead_is_the_fill_and_not_a_further_early_start() -> None:
    """Early by the hold is the buffer filling. Earlier than that, plus the tolerance, is not."""
    offset_us = 2_170_000
    assert _is_commanded_lead(-offset_us, offset_us, held=True)
    assert _is_commanded_lead(-OUTPUT_DELAY_MIN_US, offset_us, held=True)
    assert _is_commanded_lead(-OUTPUT_DELAY_MIN_US, OUTPUT_DELAY_MIN_US, held=True)
    # The measurement can put a hold at the band a couple of milliseconds inside it.
    assert _is_commanded_lead(
        -OUTPUT_DELAY_MIN_US + OUTPUT_DELAY_MEASURE_US, OUTPUT_DELAY_MIN_US, held=True
    )
    assert not _is_commanded_lead(
        -OUTPUT_DELAY_MIN_US + OUTPUT_DELAY_MEASURE_US, offset_us, held=True
    )
    assert not _is_commanded_lead(-offset_us - OUTPUT_DELAY_TOLERANCE_US, offset_us, held=True)
    assert not _is_commanded_lead(-OUTPUT_DELAY_MIN_US + 1, offset_us, held=True)
    assert not _is_commanded_lead(
        -OUTPUT_DELAY_MIN_US + OUTPUT_DELAY_MEASURE_US + 1, OUTPUT_DELAY_MIN_US, held=True
    )
    assert not _is_commanded_lead(-offset_us, OUTPUT_DELAY_MIN_US - 1, held=True)
    # An offset learned from a late start is reduced, not treated as a filling buffer.
    assert not _is_commanded_lead(-250_000, 200_000, held=False)


async def test_a_start_the_jump_corrects_is_not_stored(rig: _Rig) -> None:
    """A late start inside the jump is corrected in the silence. It is not an output hold."""
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(max(0, session.command_us - rig.now_us))
    for _ in range(30):
        rig.play(session, 0.05, late_ms=500, every_us=50_000)
        rig.drain(session)
    await _settle()

    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert session.loop.pending_jump == 0
    assert session.loop.frames_consumed > session.loop.frames_sent
    assert session.loop.start_error_ms == pytest.approx(500, abs=5)


async def test_a_lateness_inside_the_jump_is_the_output_hold(rig: _Rig) -> None:
    """A lateness that stays after the start was measured is the output buffer."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0, late_ms=0)
    await _settle()
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    rig.play(session, 2.5, late_ms=500)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(500_000, abs=1_000)
    assert rig.bridge._quick_failures == 0


async def test_a_fill_inside_the_jump_inserts_no_silence(rig: _Rig) -> None:
    """An output hold below the jump looks early while the buffer fills. No silence is inserted."""
    offset_us = 1_500_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 250_000)

    rig.play(session, 1.0, late_ms=-1500, every_us=50_000)
    await _settle()
    rig.drain(session)

    assert rig.session is session
    assert session.loop.pending_jump == 0
    assert session.loop.frames_consumed == session.loop.frames_sent
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)


async def test_a_start_that_is_far_off_restarts_the_stream(rig: _Rig) -> None:
    """A lateness past the start jump is the output hold: the next start is told earlier."""
    late_ms = int(MAX_START_JUMP_MS) + 500
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000 + 3_000_000)

    rig.play(session, 1.5, late_ms=late_ms)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.client.play_url.await_count == 2
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(late_ms * 1000, abs=1_000)
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.bridge._quick_failures == 0


async def test_a_stall_after_the_player_held_its_timeline_restarts_the_stream(rig: _Rig) -> None:
    """A lateness that shows up after the player was on its timeline is a stall."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 10)
    await _settle()
    assert rig.session is session
    # A status poll during those ten seconds keeps the clock sample current.
    rig.map_clock()

    rig.play(session, 0.5, late_ms=3000)
    await _settle()
    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000, late_ms=3000)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.bridge._quick_failures == 0
    assert rig.client.play_url.await_count == 2


async def test_a_fill_that_reads_on_the_timeline_is_still_the_output_hold(rig: _Rig) -> None:
    """The buffer reads on time until it is full. The lateness that follows is the hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, (OUTPUT_DELAY_REVEAL_US - 1_000_000) / 1_000_000)
    await _settle()
    assert rig.session is session
    assert rig.bridge._heard_timeline is False
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    rig.play(session, 1.25, late_ms=2160)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(2_160_000, abs=1_000)
    assert rig.bridge._quick_failures == 0


async def test_one_report_on_the_timeline_does_not_close_the_output_hold(rig: _Rig) -> None:
    """A single report on the timeline is not the player having settled there."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 0.25)
    await _settle()
    assert rig.session is session

    rig.play(session, 1.25, late_ms=3000)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(3_000_000, abs=1_000)
    assert rig.bridge._quick_failures == 0


async def test_a_player_that_stays_early_has_its_stream_restarted(rig: _Rig) -> None:
    """An early reading with no output hold is not a buffer: the stream is restarted."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 10)
    await _settle()
    assert rig.session is session

    rig.play(session, 4.25, late_ms=-3000)
    await _settle()
    assert rig.session is session
    rig.map_clock()

    rig.play(session, 0.25, late_ms=-3000)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.client.play_url.await_count == 2


async def test_a_fill_report_does_not_wipe_the_output_hold(rig: _Rig) -> None:
    """An early report after the player has settled is still the buffer filling."""
    offset_us = 2_170_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    rig.clock.advance_us(session.command_us - rig.now_us + 250_000)
    # Inside the fill, and after the sync loop has started returning reports.
    end_us = session.start_us + OUTPUT_DELAY_FILL_US - 250_000
    fill_s = (end_us - rig.now_us) / 1_000_000

    rig.play(session, fill_s, late_ms=-2170)
    await _settle()

    settled_us = session.start_us + OUTPUT_DELAY_FILL_US - OUTPUT_DELAY_STABLE_US
    timer_during_fill = session.off_timeline_since_us
    assert rig.now_us >= settled_us
    assert rig.now_us < session.start_us + OUTPUT_DELAY_FILL_US
    assert rig.session is session
    assert timer_during_fill is None
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.bridge._quick_failures == 0

    rig.play(session, 0.5, late_ms=-2170)
    await _settle()

    timer_after_fill = session.off_timeline_since_us
    assert rig.now_us >= session.start_us + OUTPUT_DELAY_FILL_US
    assert rig.session is session
    assert timer_after_fill is not None
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)


async def test_a_start_offset_that_is_too_large_is_reduced(rig: _Rig) -> None:
    """A player that stays early after its buffer filled was told to start too soon."""
    offset_us = 2_170_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + OUTPUT_DELAY_FILL_US + 250_000)
    rig.map_clock()

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=-2170)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.bridge._quick_failures == 1


async def test_an_ordinary_offset_that_starts_early_is_reduced(rig: _Rig) -> None:
    """An offset learned from a late start is reduced when the next start is that early."""
    rig.knows_start_offset(200_000)
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)

    # Early by most of the offset, and still after the instant the player was told to start.
    rig.play(session, 1.5, late_ms=-180)
    await _settle()

    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 19_500
    assert rig.client.play_url.await_count == 1
    assert session.loop is not None
    assert session.loop.pending_jump < 0


async def test_an_early_start_past_the_jump_restarts_the_stream(rig: _Rig) -> None:
    """A player that starts early by more than the jump did not show an output hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000 + 3_000_000)

    rig.play(session, 0.75, late_ms=-(int(MAX_START_JUMP_MS) + 500))
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.bridge._quick_failures == 1
    assert not rig.bridge._delay_reports


async def test_a_hold_is_added_to_the_offset_and_capped(rig: _Rig) -> None:
    """The measured lateness is what the stored offset has not yet covered."""
    rig.knows_start_offset(MAX_OUTPUT_DELAY_US - 1_000_000)
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)

    rig.play(session, 1.25, late_ms=3000)
    await _settle()

    assert rig.session is not session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == MAX_OUTPUT_DELAY_US
    assert rig.bridge._quick_failures == 0


async def test_a_hold_past_the_budget_restarts_the_stream(rig: _Rig) -> None:
    """One stream applies the hold twice. A third steady lateness is a failed stream."""
    session = await rig.start_playing()
    rig.bridge._delay_adjustments = MAX_OUTPUT_DELAY_ADJUSTMENTS
    # Past the reported lateness, so the elapsed time is of this stream.
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)

    rig.play(session, 1.25, late_ms=3000)
    await _settle()
    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000, late_ms=3000)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.bridge._quick_failures == 1


async def test_a_stuck_playhead_on_the_fast_poll_is_not_a_hold(rig: _Rig) -> None:
    """Fifty milliseconds a report is a player that has stopped. It is not stored."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0)
    await _settle()
    frozen_ms = (rig.now_us - session.start_us) // 1000

    for _ in range(90):
        rig.clock.advance_us(50_000)
        rig.bridge.handle_slim_event(rig.status(elapsed_ms=frozen_ms))
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)


async def test_a_buffer_that_shows_after_the_fill_and_inside_the_jump_is_a_hold(rig: _Rig) -> None:
    """The buffer reads on time, then late by less than the jump. That lateness is the hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.5)
    await _settle()
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.bridge._heard_timeline is False

    rig.play(session, 2.0, late_ms=1800)
    await _settle()

    assert rig.session is not session
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(1_800_000, abs=1_000)
    assert rig.bridge._quick_failures == 0


async def test_a_short_stall_after_the_reveal_is_not_a_hold(rig: _Rig) -> None:
    """A lateness of half a second after the player held its timeline is a stall."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 6)
    await _settle()
    assert rig.session is session
    assert rig.bridge._heard_timeline is True
    rig.map_clock()

    rig.play(session, 0.5, late_ms=500)
    await _settle()
    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000, late_ms=500)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)


async def test_a_lateness_that_jitters_inside_the_band_is_a_hold(rig: _Rig) -> None:
    """Thirty milliseconds either way is one lateness. It is stored."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0)
    for index in range(12):
        rig.play(session, 0.25, late_ms=1570 if index % 2 == 0 else 1630)
    await _settle()

    assert rig.session is not session
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(1_600_000, abs=40_000)


async def test_one_spike_does_not_become_the_hold(rig: _Rig) -> None:
    """A single report well clear of the lateness starts the interval again."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0)
    rig.play(session, 0.5, late_ms=1600)
    rig.play(session, 0.25, late_ms=2000)
    rig.play(session, 2.0, late_ms=1600)
    await _settle()

    assert rig.session is not session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(1_600_000, abs=1_000)


async def test_a_short_hold_that_stays_early_is_cleared(rig: _Rig) -> None:
    """A hold below the jump that is still early after the fill was too large."""
    offset_us = 1_500_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + OUTPUT_DELAY_FILL_US + 250_000)
    rig.map_clock()

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=-1500)
    await _settle()

    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.bridge._quick_failures == 1


async def test_a_hold_at_the_jump_inserts_no_silence(rig: _Rig) -> None:
    """Two seconds early is the top of the jump. The fill still inserts no silence."""
    offset_us = int(MAX_START_JUMP_MS * 1000)
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 250_000)

    rig.play(session, 1.0, late_ms=-int(MAX_START_JUMP_MS), every_us=50_000)
    await _settle()
    rig.drain(session)

    assert rig.session is session
    assert session.loop.pending_jump == 0
    assert session.loop.frames_consumed == session.loop.frames_sent
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us


async def test_a_short_hold_that_lands_on_time_keeps_its_offset(rig: _Rig) -> None:
    """The fill is early by the hold. Once the buffer has filled, the player is on time."""
    offset_us = 1_500_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 200_000)
    until_reveal_s = (session.start_us + 1_000_000 - rig.now_us) / 1_000_000

    rig.play(session, until_reveal_s, late_ms=-1500, every_us=50_000)
    rig.play(session, 1.5, late_ms=0, every_us=50_000)
    await _settle()
    rig.drain(session)

    assert rig.session is session
    assert session.loop.pending_jump == 0
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.bridge._quick_failures == 0


async def test_a_reading_before_the_command_does_not_move_the_hold(rig: _Rig) -> None:
    """A report that puts the start before the command is not a position of this stream."""
    offset_us = 1_500_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 50_000)

    rig.play(session, 0.4, late_ms=-1600, every_us=50_000)
    await _settle()

    assert rig.session is session
    assert session.loop.start_error_ms is None
    assert session.loop.pending_jump == 0
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us


async def test_a_lateness_inside_the_timeline_band_is_not_a_hold(rig: _Rig) -> None:
    """Ninety milliseconds late is what the sync loop follows. It is not a buffer."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0)
    rig.play(session, 2.5, late_ms=90)
    await _settle()

    assert rig.session is session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)


async def test_a_lateness_just_past_the_timeline_band_is_a_hold(rig: _Rig) -> None:
    """A lateness the timeline check will not follow, and that stays put, is the buffer."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 4_000_000)
    rig.play(session, 1.0)
    rig.play(session, 2.5, late_ms=120)
    await _settle()

    assert rig.session is not session
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(120_000, abs=1_000)


async def test_an_early_start_before_the_command_keeps_the_hold(rig: _Rig) -> None:
    """Further before the command than the start tolerance is not the buffer filling."""
    offset_us = 2_170_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    rig.clock.advance_us(session.command_us - rig.now_us + 250_000)
    early_ms = -(offset_us // 1_000 + START_TOLERANCE_MS + 200)
    span_s = (session.start_us + ALIGN_TIMEOUT_US + 500_000 - rig.now_us) / 1_000_000

    rig.play(session, span_s, late_ms=early_ms, every_us=50_000)
    await _settle()

    # The restart is at the moment the report is accepted, not after the off-timeline timer.
    assert rig.now_us < session.start_us + ALIGN_TIMEOUT_US + MAX_OFF_TIMELINE_US
    assert session.loop is not None
    assert session.loop.start_error_ms == pytest.approx(early_ms, abs=1)
    assert rig.session is not session
    assert session.ended
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)


async def test_a_small_hold_that_starts_before_the_command_is_reduced(rig: _Rig) -> None:
    """A short hold does not swallow an early start that is well before its command."""
    offset_us = 120_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    rig.clock.advance_us(session.command_us - rig.now_us + 250_000)
    early_ms = -(offset_us // 1_000 + START_TOLERANCE_MS + 160)
    span_s = (session.start_us + ALIGN_TIMEOUT_US + 500_000 - rig.now_us) / 1_000_000

    rig.play(session, span_s, late_ms=early_ms, every_us=50_000)
    await _settle()

    assert rig.session is session
    assert session.loop is not None
    assert session.loop.start_error_ms == pytest.approx(early_ms, abs=1)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)


async def test_a_hold_at_the_timeline_band_inserts_no_silence(rig: _Rig) -> None:
    """A hold at the band measures a fraction inside it. That reading inserts no silence."""
    offset_us = OUTPUT_DELAY_MIN_US
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 200_000)
    end_us = session.start_us + OUTPUT_DELAY_FILL_US - OUTPUT_DELAY_STABLE_US + 200_000
    until_s = (end_us - rig.now_us) / 1_000_000

    rig.play(session, until_s, late_ms=-(offset_us // 1_000), every_us=50_000)
    await _settle()
    rig.drain(session)

    # The start was measured inside the band. The jump for that reading was dropped.
    assert session.loop.start_error_ms == pytest.approx(-(offset_us / 1_000), abs=1)
    assert rig.now_us >= session.start_us + OUTPUT_DELAY_FILL_US - OUTPUT_DELAY_STABLE_US
    assert rig.session is session
    assert session.loop.pending_jump == 0
    assert abs(session.loop.frames_consumed - session.loop.frames_sent) < session.frames(50_000)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)


async def test_a_buffer_that_shows_inside_the_step_window_is_a_hold(rig: _Rig) -> None:
    """On time, then late before the step window closes. That lateness is the hold, not a jump."""
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.start_us - rig.now_us + 200_000)
    rig.play(session, 0.8, late_ms=0, every_us=50_000)
    await _settle()
    # Still inside the window in which a step becomes the start error. The lateness
    # stays below the time since the start, so the player can report it.
    assert session.loop.start_error_ms == pytest.approx(0, abs=5)
    assert session.loop.start_final is False
    assert rig.now_us - session.start_us < 1_500_000

    rig.play(session, 2.0, late_ms=800, every_us=50_000)
    await _settle()

    # The step took the start error. Its jump was dropped, so the audio was not skipped.
    assert session.loop.start_error_ms == pytest.approx(800, abs=5)
    assert session.start_error_taken
    assert rig.session is not session
    assert session.loop.pending_jump == 0
    assert session.loop.frames_consumed == session.loop.frames_sent
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(800_000, abs=1_000)
    assert rig.bridge._quick_failures == 0


async def test_a_hold_just_past_the_timeline_band_inserts_no_silence(rig: _Rig) -> None:
    """The next start of that hold is early by it. The fill inserts no silence and keeps it."""
    offset_us = 120_000
    rig.knows_start_offset(offset_us, output_hold=True)
    session = await rig.start_playing()
    assert session.loop is not None
    rig.clock.advance_us(session.command_us - rig.now_us + 200_000)
    end_us = session.start_us + OUTPUT_DELAY_FILL_US - 50_000
    until_s = (end_us - rig.now_us) / 1_000_000

    rig.play(session, until_s, late_ms=-120, every_us=50_000)
    await _settle()
    rig.drain(session)

    settled_us = session.start_us + OUTPUT_DELAY_FILL_US - OUTPUT_DELAY_STABLE_US
    assert rig.now_us >= settled_us
    assert rig.now_us < session.start_us + OUTPUT_DELAY_FILL_US
    assert rig.session is session
    assert session.off_timeline_since_us is None
    assert session.loop.pending_jump == 0
    assert abs(session.loop.frames_consumed - session.loop.frames_sent) < session.frames(50_000)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == offset_us
    assert rig.manager.has_output_hold(PLAYER_ID)


async def test_the_stream_is_paced_from_the_commanded_start(rig: _Rig) -> None:
    """The player reads from the command, which the hold puts before the timeline."""
    offset_us = 2_170_000
    rig.knows_start_offset(offset_us)
    session = await rig.start_playing(frames=10 * SECOND)
    assert session.loop is not None
    assert not session.aligning
    assert session.command_us == session.start_us - offset_us

    rig.clock.advance_us(session.command_us - rig.now_us)
    rig.drain(session)
    sent = session.loop.frames_sent
    played_us = 2_000_000
    assert session.command_us + played_us < session.start_us

    rig.clock.advance_us(played_us)
    rig.drain(session)

    assert session.loop.frames_sent - sent == SECOND * played_us // 1_000_000


async def test_a_lateness_after_the_reports_stopped_is_not_a_hold(rig: _Rig) -> None:
    """A player that stopped answering, then reads late, stalled. The lateness is not a hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    await _settle()
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0

    # play() advances 250 ms before the next report. One millisecond past the wait.
    rig.clock.advance_us(OUTPUT_DELAY_REPORT_GAP_US + 1_000 - 250_000)
    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=2160)
    await _settle()

    # The stall is not stored. The stream restarts, and the next start is not told earlier.
    assert rig.session is not session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.session is not None
    assert rig.session.command_us == rig.session.start_us


async def test_a_gap_inside_the_report_wait_still_allows_the_hold(rig: _Rig) -> None:
    """One missed reply is still the buffer. The lateness after it is stored."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    await _settle()

    rig.clock.advance_us(OUTPUT_DELAY_REPORT_GAP_US - 250_000)
    rig.play(session, 2.0, late_ms=2160)
    await _settle()

    assert rig.session is not session
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(2_160_000, abs=1_000)


async def test_a_climb_that_levels_is_not_the_output_hold(rig: _Rig) -> None:
    """A lateness that grows while the reports continue is a stall, even after it levels."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    await _settle()

    for late_ms in (400, 800, 1200, 1600, 2000):
        rig.play(session, 0.25, late_ms=late_ms)
    rig.play(session, 2.0, late_ms=2160)
    await _settle()

    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=2160)
    await _settle()

    assert rig.session is not session
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.session is not None
    assert rig.session.command_us == rig.session.start_us


async def test_a_stall_while_the_player_settles_is_not_a_hold(rig: _Rig) -> None:
    """The sync loop ignores reports for a second. A stall in that second is still a stall."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 200_000)
    # These reports arrive, and the loop returns no timeline error for them yet.
    rig.play(session, 0.5)
    await _settle()
    assert rig.bridge._last_timeline_error_ms is None

    rig.clock.advance_us(OUTPUT_DELAY_REPORT_GAP_US + 1)
    rig.play(session, 2.0, late_ms=1200)
    await _settle()

    assert not rig.manager.has_output_hold(PLAYER_ID)
    # A late start can still be learned. That offset is not the output hold.
    assert rig.manager.get_start_offset_us(PLAYER_ID) < 1_200_000

    rig.play(rig.session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=1200)
    await _settle()

    assert rig.session is not session
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.session is not None
    # The next start may use the ordinary offset. It is not told the stall earlier.
    assert rig.session.start_us - rig.session.command_us < 1_200_000


async def test_one_move_past_the_stable_band_can_still_be_the_hold(rig: _Rig) -> None:
    """A buffer can settle on the next report. One move of 81 ms is still the hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    rig.play(session, 0.25, late_ms=1600)
    rig.play(session, 2.0, late_ms=1600 + int(OUTPUT_DELAY_STABLE_MS) + 1)
    await _settle()

    settled_ms = 1600 + int(OUTPUT_DELAY_STABLE_MS) + 1
    assert rig.session is not session
    assert rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == pytest.approx(settled_ms * 1000, abs=1_000)


async def test_two_moves_past_the_stable_band_are_a_climb(rig: _Rig) -> None:
    """Two moves of 81 ms are a climb. The level that follows is not stored."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    step_ms = int(OUTPUT_DELAY_STABLE_MS) + 1
    rig.play(session, 0.25, late_ms=1600)
    rig.play(session, 0.25, late_ms=1600 + step_ms)
    rig.play(session, 2.0, late_ms=1600 + 2 * step_ms)
    await _settle()

    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=1600 + 2 * step_ms)
    await _settle()

    assert rig.session is not session
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.session is not None
    assert rig.session.command_us == rig.session.start_us


async def test_a_playhead_that_freezes_during_settle_is_not_a_hold(rig: _Rig) -> None:
    """Reports continue while the playhead stays put. The climb is a stall, not a hold."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us)
    rig.play(session, 0.25)
    frozen_ms = (rig.now_us - session.start_us) // 1000
    assert rig.bridge._last_timeline_error_ms is None

    for _ in range(20):
        rig.clock.advance_us(250_000)
        rig.bridge.handle_slim_event(rig.status(elapsed_ms=frozen_ms))
    await _settle()

    assert rig.session is not session
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert rig.session is not None
    assert rig.session.command_us == rig.session.start_us


async def test_a_slow_climb_that_levels_is_not_the_output_hold(rig: _Rig) -> None:
    """Fifty milliseconds a report stays inside the stable band, and still leaves the plateau."""
    session = await rig.start_playing()
    rig.clock.advance_us(session.start_us - rig.now_us + 1_000_000)
    rig.play(session, 1.0)
    for late_ms in (1600, 1650, 1700, 1750):
        rig.play(session, 0.25, late_ms=late_ms)
    rig.play(session, 2.0, late_ms=1750)
    await _settle()

    assert rig.manager.get_start_offset_us(PLAYER_ID) == 0
    assert not rig.manager.has_output_hold(PLAYER_ID)

    rig.play(session, MAX_OFF_TIMELINE_US / 1_000_000 + 0.5, late_ms=1750)
    await _settle()

    assert rig.session is not session
    assert not rig.manager.has_output_hold(PLAYER_ID)
    assert rig.session is not None
    assert rig.session.command_us == rig.session.start_us


async def test_missing_audio_is_not_replaced_from_the_command(rig: _Rig) -> None:
    """Silence stands in for audio from the audible start, not from the earlier command."""
    offset_us = 2_170_000
    rig.knows_start_offset(offset_us)
    session = await rig.start_playing(frames=10 * SECOND)
    assert session.loop is not None
    assert not session.aligning
    session.chunks.clear()
    session.pending_us = 0

    rig.clock.advance_us(session.start_us - rig.now_us - 100_000)
    sent = session.loop.frames_sent
    rig.drain(session)

    assert session.loop.frames_sent - sent < session.frames(offset_us // 2)
