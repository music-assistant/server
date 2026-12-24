"""Tests for the code a session without a 5.1 or 7.1 member runs for each commit."""

from __future__ import annotations

import sys
from collections import Counter
from typing import TYPE_CHECKING

import pytest

from tests.providers.sendspin.test_dsp_channel_alignment import LEADER_ID, _SessionHarness

if TYPE_CHECKING:
    from types import CodeType

_SESSION_FILES = ("providers/sendspin/playback.py", "providers/sendspin/announce_overlay.py")
# a tool id of sys.monitoring that no debugger, coverage or profiler takes
_TOOL_ID = 4
_WARM_UP_COMMITS = 6
_COMMITS = 10

_SESSION = "SendspinPlaybackSession."
_RUN = f"{_SESSION}_run_playback.<locals>."
# how often a commit of a stereo session calls each function of the session
_CALLS_PER_COMMIT = {
    f"{_SESSION}_duration_us": 1,
    f"{_SESSION}_fanout_history_chunk_to_join_processors": 1,
    f"{_SESSION}_inject_ready_join_historical": 1,
    f"{_SESSION}_live_transform_pipelines": 1,
    f"{_SESSION}_next_item_start_us": 1,
    f"{_SESSION}_next_item_start_us.<locals>.<genexpr>": 1,
    f"{_SESSION}_playing_item": 2,
    f"{_SESSION}_playing_timeline_start_us_locked": 1,
    f"{_SESSION}_prune_history_locked": 1,
    f"{_SESSION}_queued_move_start_us_locked": 1,
    f"{_SESSION}_refresh_member_mappings": 1,
    f"{_RUN}_commit_pending_chunks.<locals>.<genexpr>": 1,
    f"{_RUN}_queue_chunk": 1,
    f"{_RUN}_report_timeline": 1,
    f"{_RUN}_report_timeline.<locals>.<genexpr>": 1,
    f"{_SESSION}_snapshot_active_pipelines": 2,
    f"{_SESSION}_snapshot_active_pipelines.<locals>.<genexpr>": 2,
    f"{_SESSION}_start_pending_announcement": 1,
    f"{_SESSION}_started_items": 4,
    f"{_SESSION}_transform_member_chunks": 1,
    f"{_SESSION}_transform_member_chunks.<locals>.<genexpr>": 1,
    f"{_SESSION}_upcoming_item_start": 1,
    f"{_SESSION}upcoming_item": 1,
    f"{_SESSION}upcoming_item.<locals>.<genexpr>": 1,
    "_PendingQueue._put": 1,
    "_PendingQueue.full": 3,
}
# what a commit calls on top of that for a player with DSP
_DSP_CALLS_PER_COMMIT = {
    f"{_SESSION}_read_member_chunk": 1,
    f"{_SESSION}_transform_member_chunk": 1,
    "_BufferedFfmpegProcessor._buffer_output": 1,
    "_BufferedFfmpegProcessor._target_bytes_for_duration_us": 1,
    "_BufferedFfmpegProcessor.mark_played_until": 1,
    "_BufferedFfmpegProcessor.push": 1,
    "_BufferedFfmpegProcessor.read_duration_us": 1,
}


async def _session_calls(dsp: bool, commits: int) -> Counter[str]:
    """
    Return how often each function of the session ran during a number of commits.

    :param dsp: Whether the player of the session has DSP.
    :param commits: The number of commits to count over, after the session started.
    """
    calls: Counter[str] = Counter()
    monitoring = sys.monitoring

    def _on_start(code: CodeType, _offset: int) -> object:
        if not code.co_filename.endswith(_SESSION_FILES):
            return monitoring.DISABLE
        calls[code.co_qualname] += 1
        return None

    with pytest.MonkeyPatch.context() as monkeypatch:
        harness = _SessionHarness(monkeypatch, {LEADER_ID} if dsp else set())
        await harness.start()
        try:
            await harness.commit(_WARM_UP_COMMITS)
            monitoring.use_tool_id(_TOOL_ID, "sendspin_session_calls")
            try:
                monitoring.register_callback(_TOOL_ID, monitoring.events.PY_START, _on_start)
                monitoring.set_events(_TOOL_ID, monitoring.events.PY_START)
                await harness.commit(commits)
            finally:
                monitoring.set_events(_TOOL_ID, 0)
                monitoring.register_callback(_TOOL_ID, monitoring.events.PY_START, None)
                monitoring.free_tool_id(_TOOL_ID)
        finally:
            await harness.close()
    return calls


@pytest.mark.parametrize("dsp", [False, True])
async def test_a_stereo_session_runs_no_code_for_layouts_per_commit(dsp: bool) -> None:
    """
    A session without a 5.1 or 7.1 member calls only these functions for a commit.

    What a session does for a member with a layout stays off this path, with DSP too: a
    function that is called here for each chunk or commit shows up in the count.
    """
    # the calls of the commits alone: the same run twice, one of them that many commits longer
    shorter = await _session_calls(dsp, _COMMITS)
    longer = await _session_calls(dsp, 2 * _COMMITS)

    per_commit = {
        name: (longer[name] - shorter[name]) / _COMMITS
        for name in longer.keys() | shorter.keys()
        if longer[name] != shorter[name]
    }

    assert per_commit == _CALLS_PER_COMMIT | (_DSP_CALLS_PER_COMMIT if dsp else {})
