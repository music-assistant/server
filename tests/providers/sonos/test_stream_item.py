"""
Tests for a stream that a Sonos speaker plays as the one item of its cloud queue.

A lossless live source, or the lossless stream of a universal group the speaker is a member of,
is no item of a queue of ours: it is served as the only item of a cloud queue under the
speaker's own id. The speaker does not come back to a stream it lost, gave up on or was paused
in, so the stream is loaded again while the source is still selected, or while the group still
plays it to the speaker.
"""

import json
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from aiosonos.exceptions import FailedCommand
from music_assistant_models.enums import MediaType

from music_assistant.controllers.player_queues.constants import (
    LOST_FLOW_RESTART_LIMIT,
    LOST_FLOW_RESTART_WINDOW,
)
from tests.providers.sonos.test_cloud_queue import _error_report, _make_cloud_queue
from tests.providers.sonos.test_stream_route import (
    BASE_URL,
    GROUP_ID,
    GROUP_STREAM_URL,
    _group_stream_media,
    _join_group,
    _live_source_media,
    _make_speaker,
    _media,
)

SOURCE_URL = f"{BASE_URL}/source/source-session/line_in/sonos_player.wav"
RELOAD_TASK_ID = "sonos_reload_stream_item_sonos_player"


class _Speaker:
    """A speaker that plays a lossless live source, with what the tests look at."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, playback_quality: str | None = None
    ) -> None:
        """
        Create the speaker, play the live source on it and keep the reloads it schedules.

        :param monkeypatch: The fixture that sets the flow mode of the speaker.
        :param playback_quality: The playback quality level picked for the speaker, None for
            its default.
        """
        self.player, self.group = _make_speaker(monkeypatch, playback_quality)
        self.media = _live_source_media()
        self.mass = cast("MagicMock", self.player.mass)
        # the source is selected on its player, under the session the media names
        self.session = SimpleNamespace(playback_session_id="source-session", paused=False)
        self.mass.players.get_audio_source_session.side_effect = lambda player_id: (
            self.session if player_id == "line_in" else None
        )
        self.locked: list[str] = []

        @asynccontextmanager
        async def _lock(player_id: str) -> AsyncIterator[None]:
            self.locked.append(player_id)
            yield

        self.mass.players.get_group_and_player_lock = _lock
        self.reloads: list[Coroutine[Any, Any, None]] = []

        def _create_task(coro: Coroutine[Any, Any, None], **kwargs: Any) -> None:
            assert kwargs["task_id"] == RELOAD_TASK_ID
            self.reloads.append(coro)

        self.mass.create_task = MagicMock(side_effect=_create_task)
        self.player.reported_playback_errors = deque(maxlen=16)
        self.player._attr_current_media = None
        monkeypatch.setattr(self.player, "update_state", MagicMock())
        monkeypatch.setattr(self.player, "update_attributes", MagicMock())

    async def play(self) -> None:
        """Play the live source on the speaker."""
        await self.player.play_media(self.media)

    @property
    def wire_id(self) -> str:
        """Return the id the stream item of the current load is served under."""
        return cast("str", self.player.wire_item_id("stream"))

    async def read_window(self, reason: str | None, item_id: str | None = None) -> Any:
        """
        Let the speaker read its cloud queue, and return the answer.

        :param reason: The reason the speaker gives for the request.
        :param item_id: The item it asks about, the stream item of the current load if omitted.
        """
        request = MagicMock()
        request.query = {"itemId": item_id or self.wire_id, "reason": reason}
        response = await _make_cloud_queue()._handle_sonos_queue_itemwindow(self.player, request)
        return json.loads(response.text or "{}")

    async def report(self, report_type: str, item_id: str | None = None) -> None:
        """
        Let the speaker report a failure of the stream item in its timePlayed report.

        :param report_type: The type of the report: update or final.
        :param item_id: The item reported on, the stream item of the current load if omitted.
        """
        request = MagicMock()
        item = {**_error_report(report_type), "id": item_id or self.wire_id}
        request.json = AsyncMock(return_value={"items": [item]})
        await _make_cloud_queue()._handle_sonos_queue_time_played(self.player, request)

    def playback_error(self, reason: str = "ERROR_BUFFERING") -> None:
        """Let the speaker send a playback error for the stream item over its connection."""
        self.player._on_playback_error(
            MagicMock(
                data={
                    "errorCode": "ERROR_PLAYBACK_FAILED",
                    "reason": reason,
                    "itemId": self.wire_id,
                }
            )
        )

    def reports_state(self, state: str, was_playing: bool) -> bool:
        """
        Let the speaker report a playback state on the stream item of the current load.

        :param state: The state the speaker reports: PLAYING, BUFFERING or PAUSED.
        :param was_playing: Whether the speaker read as playing before this report.
        :return: Whether the speaker waits for its stream to be loaded anew.
        """
        self.group.playback_item_id = self.wire_id
        self.group.playback_state = SonosPlayBackState(f"PLAYBACK_STATE_{state}")
        return self.player._awaits_flow_resume(self.group, was_playing)

    async def run_reloads(self) -> None:
        """Run the reloads scheduled so far."""
        reloads, self.reloads = self.reloads, []
        for reload in reloads:
            await reload


class _GroupMember(_Speaker):
    """A speaker that plays the lossless stream of a universal group it is a member of."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, playback_quality: str | None = None
    ) -> None:
        """
        Create the speaker as a member of a universal group that plays.

        :param monkeypatch: The fixture that sets the flow mode of the speaker.
        :param playback_quality: The playback quality level picked for the speaker, None for
            its default.
        """
        super().__init__(monkeypatch, playback_quality)
        self.media = _group_stream_media()
        self.group_protocol = _join_group(self.player)


async def _playing(monkeypatch: pytest.MonkeyPatch) -> _Speaker:
    """Return a speaker that plays a lossless live source."""
    speaker = _Speaker(monkeypatch)
    await speaker.play()
    return speaker


async def _playing_group(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None = None
) -> _GroupMember:
    """Return a speaker that plays the lossless stream of a universal group it is a member of."""
    speaker = _GroupMember(monkeypatch, playback_quality)
    await speaker.play()
    return speaker


async def test_the_stream_item_is_the_live_source_without_an_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one item is the WAV stream of the source: without a duration, a seek or a next item."""
    speaker = await _playing(monkeypatch)

    body = await speaker.read_window("load")

    assert (body["includesBeginningOfQueue"], body["includesEndOfQueue"]) == (True, True)
    [item] = body["items"]
    assert item["id"] == speaker.wire_id
    assert item["track"]["mediaUrl"] == SOURCE_URL
    assert item["track"]["contentType"] == "audio/wav"
    assert item["track"]["durationMillis"] == 0
    assert item["track"]["name"] == "Line-in"
    assert "policies" not in item
    assert speaker.reloads == []


async def test_a_stream_the_speaker_ran_out_of_is_loaded_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that was cut, stalled or reached 4 GB is not asked for again by the speaker."""
    speaker = await _playing(monkeypatch)
    first_id = speaker.wire_id

    body = await speaker.read_window("queueCompleted")

    # the speaker plays what it holds of the stream meanwhile
    assert [x["id"] for x in body["items"]] == [first_id]
    assert len(speaker.reloads) == 1
    await speaker.run_reloads()
    assert speaker.locked == ["line_in"]
    assert speaker.group.play_cloud_queue.await_count == 2
    assert speaker.wire_id != first_id
    assert speaker.group.play_cloud_queue.await_args.kwargs["item_id"] == speaker.wire_id
    assert speaker.player._stream_media is speaker.media


@pytest.mark.parametrize("report", ["playback_error", "final_report"])
async def test_a_stream_the_speaker_gave_up_on_is_loaded_again(
    monkeypatch: pytest.MonkeyPatch, report: str
) -> None:
    """The speaker ends the item after it ran dry, and does not come back to it by itself."""
    speaker = await _playing(monkeypatch)

    if report == "playback_error":
        speaker.playback_error()
    else:
        await speaker.report("final")

    assert len(speaker.reloads) == 1
    await speaker.run_reloads()
    assert speaker.group.play_cloud_queue.await_count == 2


async def test_a_failure_the_speaker_plays_on_after_loads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker that reports a failure in an update still plays the stream."""
    speaker = await _playing(monkeypatch)

    await speaker.report("update")

    assert speaker.reloads == []


async def test_the_final_report_of_a_failure_the_speaker_played_on_after_loads_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The speaker reports that failure again in its final report, under the same report id."""
    speaker = await _playing(monkeypatch)

    await speaker.report("update")
    await speaker.report("final")

    assert len(speaker.reloads) == 1


async def test_one_load_is_loaded_again_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The speaker reports the end of one stream in several ways, which is one reload."""
    speaker = await _playing(monkeypatch)

    await speaker.read_window("queueCompleted")
    speaker.playback_error()
    await speaker.report("final")

    assert len(speaker.reloads) == 1
    assert len(speaker.player._stream_restart_times) == 1


async def test_a_report_on_a_replaced_load_loads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A speaker reports on the load it gave up on seconds after it plays the new one."""
    speaker = await _playing(monkeypatch)
    replaced = speaker.wire_id
    await speaker.play()

    await speaker.read_window("queueCompleted", replaced)
    await speaker.report("final", replaced)

    assert speaker.reloads == []


async def test_a_stream_lost_often_of_late_is_not_loaded_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A speaker that keeps losing the stream is left where it stopped, as a queue is."""
    speaker = await _playing(monkeypatch)
    speaker.player._stream_restart_times = [time.monotonic()] * LOST_FLOW_RESTART_LIMIT

    with caplog.at_level(logging.WARNING):
        await speaker.read_window("queueCompleted")

    assert speaker.reloads == []
    assert "Not loading the stream" in caplog.text


async def test_reloads_from_before_the_window_do_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the reloads of the last minutes count against the limit."""
    speaker = await _playing(monkeypatch)
    long_ago = time.monotonic() - LOST_FLOW_RESTART_WINDOW - 1
    speaker.player._stream_restart_times = [long_ago] * LOST_FLOW_RESTART_LIMIT

    await speaker.read_window("queueCompleted")

    assert len(speaker.reloads) == 1
    assert len(speaker.player._stream_restart_times) == 1


@pytest.mark.parametrize("change", ["deselected", "selected_anew", "paused"])
async def test_a_source_that_ended_or_paused_is_not_loaded_again(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The speaker plays out what it holds of a stream that is not wanted any more."""
    speaker = await _playing(monkeypatch)
    if change == "deselected":
        speaker.mass.players.get_audio_source_session.side_effect = lambda _player_id: None
    elif change == "selected_anew":
        speaker.session.playback_session_id = "another-session"
    else:
        speaker.session.paused = True

    await speaker.read_window("queueCompleted")
    await speaker.report("final")

    assert speaker.reloads == []


@pytest.mark.parametrize("change", ["stopped", "loaded_anew", "deselected"])
async def test_the_reload_leaves_a_stream_that_changed_meanwhile(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A command that held the lock first, or the source going away, wins from the reload."""
    speaker = await _playing(monkeypatch)
    await speaker.read_window("queueCompleted")
    if change == "stopped":
        speaker.group.stop = AsyncMock()
        await speaker.player.stop()
    elif change == "loaded_anew":
        await speaker.play()
    else:
        speaker.mass.players.get_audio_source_session.side_effect = lambda _player_id: None
    loads = speaker.group.play_cloud_queue.await_count

    await speaker.run_reloads()

    assert speaker.group.play_cloud_queue.await_count == loads


@pytest.mark.parametrize("reason", ["skipNext", "skipPrev", "load", "refresh", None])
async def test_another_read_of_the_cloud_queue_loads_nothing(
    monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    """A skip at the speaker has no other item to go to; it is not passed on either."""
    speaker = await _playing(monkeypatch)
    queues = cast("Any", speaker.mass.player_queues)
    queues.next, queues.previous = MagicMock(), MagicMock()

    await speaker.read_window(reason)

    assert speaker.reloads == []
    queues.next.assert_not_called()
    queues.previous.assert_not_called()
    speaker.mass.players.cmd_next_track.assert_not_called()


@pytest.mark.parametrize("plays_again_as", ["BUFFERING", "PLAYING"])
async def test_a_speaker_that_plays_again_after_its_own_pause_has_the_stream_loaded_again(
    monkeypatch: pytest.MonkeyPatch, plays_again_as: str
) -> None:
    """A pause at the speaker ends the stream: its own play has it loaded anew, once."""
    speaker = await _playing(monkeypatch)

    assert speaker.reports_state("PLAYING", was_playing=False) is False
    assert speaker.reports_state("PAUSED", was_playing=True) is True
    assert speaker.reloads == []
    # the speaker asks for the stream again, which it can not go on in
    assert speaker.reports_state(plays_again_as, was_playing=False) is True
    assert speaker.reports_state("PLAYING", was_playing=False) is True

    assert len(speaker.reloads) == 1
    # a resume is no lost stream, so it takes nothing from the limit
    assert speaker.player._stream_restart_times == []
    await speaker.run_reloads()
    assert speaker.group.play_cloud_queue.await_count == 2
    # the new load is a stream the speaker plays as any other
    assert speaker.reports_state("PLAYING", was_playing=False) is False


@pytest.mark.parametrize("report", ["failure", "ran_out"])
async def test_a_stream_paused_at_the_speaker_is_no_lost_stream(
    monkeypatch: pytest.MonkeyPatch, report: str
) -> None:
    """What a speaker reports on a pause in the stream does not count as a lost stream."""
    speaker = await _playing(monkeypatch)
    speaker.reports_state("PAUSED", was_playing=True)

    if report == "failure":
        await speaker.report("final")
    else:
        await speaker.read_window("queueCompleted")

    assert speaker.reloads == []


async def test_a_stop_forgets_the_stream_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped speaker describes no stream to a speaker that still reads its cloud queue."""
    speaker = await _playing(monkeypatch)
    speaker.group.stop = AsyncMock()

    await speaker.player.stop()

    window = await speaker.player.build_cloud_queue_window(None)
    assert window.items == []
    await speaker.read_window("queueCompleted")
    assert speaker.reloads == []


async def test_a_load_the_speaker_refused_describes_no_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker that never got the queue is not told about its item either."""
    speaker = _Speaker(monkeypatch)
    speaker.group.play_cloud_queue = AsyncMock(side_effect=FailedCommand("ERROR_X"))

    with pytest.raises(FailedCommand):
        await speaker.play()

    assert speaker.player._stream_media is None
    window = await speaker.player.build_cloud_queue_window(None)
    assert window.items == []


async def test_a_queue_loaded_after_the_stream_item_is_a_cloud_queue_of_tracks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream item goes when the speaker is given its queue to play again."""
    speaker = await _playing(monkeypatch)

    await speaker.player.play_media(_media(MediaType.TRACK))

    assert speaker.player._stream_media is None
    window = await speaker.player.build_cloud_queue_window(speaker.player.wire_item_id("item0"))
    assert [x.queue_item_id for x in window.items] == ["item0"]


@pytest.mark.parametrize(
    ("playback_quality", "extension"), [(None, "wav"), ("lossless_compressed", "flac")]
)
async def test_the_stream_item_of_a_group_member_is_the_group_stream_in_its_own_codec(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None, extension: str
) -> None:
    """The one item is the stream of the group in the speaker's lossless codec, without an end."""
    speaker = await _playing_group(monkeypatch, playback_quality)

    body = await speaker.read_window("load")

    assert (body["includesBeginningOfQueue"], body["includesEndOfQueue"]) == (True, True)
    [item] = body["items"]
    assert item["id"] == speaker.wire_id
    assert item["track"]["mediaUrl"] == f"{GROUP_STREAM_URL}.{extension}?player_id=sonos_member"
    assert item["track"]["contentType"] == f"audio/{extension}"
    assert item["track"]["durationMillis"] == 0
    assert item["track"]["name"] == "Group"
    assert "policies" not in item
    assert speaker.reloads == []


async def test_a_group_stream_the_speaker_ran_out_of_is_loaded_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the group still plays its stream to the speaker, a lost stream is loaded again."""
    speaker = await _playing_group(monkeypatch)
    first_id = speaker.wire_id

    await speaker.read_window("queueCompleted")

    assert len(speaker.reloads) == 1
    speaker.group_protocol.plays_shared_stream.assert_called_with(speaker.media)
    await speaker.run_reloads()
    # under the lock of the group, which stops it or plays it anew
    assert speaker.locked == [GROUP_ID]
    assert speaker.group.play_cloud_queue.await_count == 2
    assert speaker.wire_id != first_id
    assert speaker.player._stream_media is speaker.media


@pytest.mark.parametrize("change", ["not_played_to_the_speaker", "group_gone"])
async def test_a_group_stream_that_is_not_played_to_the_speaker_is_not_loaded_again(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The speaker plays out what it holds once the group stopped, left it out or plays anew."""
    speaker = await _playing_group(monkeypatch)
    if change == "not_played_to_the_speaker":
        speaker.group_protocol.plays_shared_stream.return_value = False
    else:
        speaker.mass.players.get_player.return_value = None

    await speaker.read_window("queueCompleted")
    await speaker.report("final")

    assert speaker.reloads == []


async def test_the_reload_leaves_a_group_stream_that_ended_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group that stopped while the reload waited for its lock is not played again."""
    speaker = await _playing_group(monkeypatch)
    await speaker.read_window("queueCompleted")
    speaker.group_protocol.plays_shared_stream.return_value = False

    await speaker.run_reloads()

    assert speaker.group.play_cloud_queue.await_count == 1


@pytest.mark.parametrize("plays", [True, False])
async def test_a_group_member_that_plays_again_after_its_own_pause_has_the_stream_loaded_again(
    monkeypatch: pytest.MonkeyPatch, plays: bool
) -> None:
    """Its own play has the stream loaded anew, while the group still plays it to the speaker."""
    speaker = await _playing_group(monkeypatch)
    speaker.reports_state("PAUSED", was_playing=True)
    speaker.group_protocol.plays_shared_stream.return_value = plays

    speaker.reports_state("PLAYING", was_playing=False)
    await speaker.run_reloads()

    assert speaker.group.play_cloud_queue.await_count == (2 if plays else 1)
