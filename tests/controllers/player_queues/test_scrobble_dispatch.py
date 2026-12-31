"""
Tests for handing playback progress reports to the scrobbler plugins.

The playback tracker sends reports to the scrobblers on its own schedule: a report that counts
as a play, and the now-playing updates for a track that starts or stops playing, independently
from the MEDIA_ITEM_PLAYED event that external clients consume.
"""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import (
    EventType,
    MediaType,
    PlaybackState,
    ProviderFeature,
    ProviderType,
)
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

from music_assistant.constants import ATTR_SHOWN_AS
from music_assistant.controllers.player_queues.helpers import CompareState
from music_assistant.controllers.player_queues.playback_tracker import PlaybackTrackerMixin
from music_assistant.models.plugin import PluginProvider
from tests.common import use_queue_id_binding

QUEUE_ID = "queue-1"


class _RecordingScrobbler(PluginProvider):
    """Scrobbler plugin stand-in that records the reports handed to its hook."""

    def __init__(self, fails: bool = False, unloading: bool = False) -> None:
        """
        Initialize the stand-in.

        :param fails: Raise from the hook, like a scrobbler whose service is unreachable.
        :param unloading: Present the plugin as being unloaded.
        """
        self.reports: list[MediaItemPlaybackProgressReport] = []
        self.fails = fails
        self.unloading = unloading

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Record the report, or raise when this stand-in is set up to fail."""
        if self.fails:
            raise RuntimeError("scrobbler is unreachable")
        self.reports.append(report)


def _report(uri: str = "library://track/1") -> MediaItemPlaybackProgressReport:
    """Build a playback progress report for a played track."""
    return MediaItemPlaybackProgressReport(
        uri=uri,
        media_type=MediaType.TRACK,
        name="Track",
        duration=200,
        seconds_played=200,
        fully_played=True,
        is_playing=False,
        userid="user-1",
        player_id=QUEUE_ID,
    )


def _tracker(
    scrobblers: list[Any], tasks: list[asyncio.Task[None]], closing: bool = False
) -> SimpleNamespace:
    """
    Build a tracker stand-in whose provider lookup returns the given scrobblers.

    The hook coroutines run as eagerly started tasks, as they do on the server, and are
    collected in ``tasks``.
    """
    return SimpleNamespace(
        mass=SimpleNamespace(
            closing=closing,
            get_providers_supporting_feature=Mock(return_value=scrobblers),
            create_task=Mock(
                side_effect=lambda coro: tasks.append(
                    asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True)
                )
            ),
        )
    )


async def test_every_scrobbler_gets_the_same_report() -> None:
    """Each scrobbler plugin is handed the report in its own task."""
    scrobblers = [_RecordingScrobbler(), _RecordingScrobbler()]
    tasks: list[asyncio.Task[None]] = []
    tracker = _tracker(cast("list[Any]", scrobblers), tasks)
    report = _report()

    PlaybackTrackerMixin._report_to_scrobblers(cast("Any", tracker), report)
    await asyncio.gather(*tasks)

    tracker.mass.get_providers_supporting_feature.assert_called_once_with(
        ProviderFeature.SCROBBLE, priority=(ProviderType.PLUGIN,)
    )
    assert len(tasks) == 2
    for scrobbler in scrobblers:
        assert scrobbler.reports == [report]
        assert scrobbler.reports[0] is report


async def test_a_failing_scrobbler_does_not_stop_the_others() -> None:
    """A scrobbler raising from its hook fails its own task and nothing else."""
    failing = _RecordingScrobbler(fails=True)
    working = _RecordingScrobbler()
    tasks: list[asyncio.Task[None]] = []
    tracker = _tracker([failing, working], tasks)
    report = _report()

    PlaybackTrackerMixin._report_to_scrobblers(cast("Any", tracker), report)
    await asyncio.gather(*tasks, return_exceptions=True)

    assert isinstance(tasks[0].exception(), RuntimeError)
    assert failing.reports == []
    assert working.reports == [report]


async def test_a_scrobbler_being_unloaded_is_skipped() -> None:
    """A plugin on its way out is still registered, but gets no more reports."""
    unloading = _RecordingScrobbler(unloading=True)
    working = _RecordingScrobbler()
    tasks: list[asyncio.Task[None]] = []
    tracker = _tracker([unloading, working], tasks)
    report = _report()

    PlaybackTrackerMixin._report_to_scrobblers(cast("Any", tracker), report)
    await asyncio.gather(*tasks)

    assert unloading.reports == []
    assert working.reports == [report]


async def test_nothing_is_reported_while_the_server_is_closing() -> None:
    """The reports a stopping player produces on shutdown do not reach the plugins."""
    scrobbler = _RecordingScrobbler()
    tasks: list[asyncio.Task[None]] = []
    tracker = _tracker([scrobbler], tasks, closing=True)

    PlaybackTrackerMixin._report_to_scrobblers(cast("Any", tracker), _report())

    assert tasks == []
    tracker.mass.get_providers_supporting_feature.assert_not_called()


def _item(duration: int = 200) -> SimpleNamespace:
    """Build a queue item holding a track, with nothing loaded for it yet."""
    track = Track(
        item_id="1",
        provider="library",
        name="Track",
        provider_mappings={
            ProviderMapping(
                item_id="1",
                provider_domain="filesystem_local",
                provider_instance="filesystem_local--abcd",
            )
        },
    )
    return SimpleNamespace(
        queue_item_id="qi-1",
        media_item=track,
        streamdetails=None,
        duration=duration,
        media_type=MediaType.TRACK,
        name="Track",
        extra_attributes={},
        userid="user-1",
    )


def _report_tracker(
    item: SimpleNamespace,
    *,
    started_session_id: str | None = None,
    halted_by_command: bool = False,
) -> SimpleNamespace:
    """
    Build a tracker stand-in that runs the steps of a progress report.

    Recording a play and reporting to the scrobblers, the event bus and the provider that
    streamed the item are mocked, so a test only sees what the report decided.
    """
    logger = MagicMock()
    logger.isEnabledFor.return_value = False
    tracker = SimpleNamespace(
        _queue_data={
            QUEUE_ID: SimpleNamespace(
                userid="owner-1",
                enqueued_media_items=[],
                credited_albums=set(),
                served_item_ids={"qi-1": None},
                started_session_id=started_session_id,
                halted_by_command=halted_by_command,
            )
        },
        get_item=Mock(return_value=item),
        _apply_probed_duration=Mock(),
        _should_mark_played=Mock(return_value=True),
        _is_user_initiated_play=Mock(return_value=True),
        _claim_album_credit=Mock(return_value=None),
        _report_to_scrobblers=Mock(),
        _report_to_streaming_provider=Mock(),
        logger=logger,
        mass=SimpleNamespace(
            signal_event=Mock(),
            metadata=MagicMock(),
            create_task=Mock(),
            music=SimpleNamespace(mark_item_played=Mock()),
        ),
    )
    use_queue_id_binding(tracker)
    # the progress report runs its steps as methods of the tracker
    for name in ("_pick_item_to_report", "_judge_play", "_record_play"):
        setattr(tracker, name, partial(getattr(PlaybackTrackerMixin, name), tracker))
    return tracker


def _state(item: SimpleNamespace, state: PlaybackState, elapsed: int = 60) -> CompareState:
    """Build the queue state a progress report compares against, for the item at a position."""
    return CompareState(
        queue_id=QUEUE_ID,
        state=state,
        current_item_id="qi-1",
        current_item=cast("Any", item),
        next_item_id=None,
        elapsed_time=elapsed,
        last_playing_elapsed_time=elapsed,
        stream_title=None,
        codec_type=None,
        output_player_ids=None,
    )


def _run_report(
    tracker: SimpleNamespace,
    queue: SimpleNamespace,
    prev_state: CompareState,
    new_state: CompareState,
    *,
    record_play: bool = True,
) -> None:
    """Run a progress report of the tracker stand-in."""
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), prev_state, new_state, record_play=record_play
    )


def test_the_event_and_the_hook_receive_the_same_report() -> None:
    """
    A report that counts as a play reaches the event bus, the scrobbler plugins and the provider.

    The play counts for the user who enqueued the item, not for the queue's owner.
    """
    item = _item()
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    state = _state(item, PlaybackState.PLAYING)

    _run_report(tracker, queue, state, state)

    event_type, kwargs = (
        tracker.mass.signal_event.call_args.args[0],
        tracker.mass.signal_event.call_args.kwargs,
    )
    assert event_type is EventType.MEDIA_ITEM_PLAYED
    assert kwargs["object_id"] == "library://track/1"
    report = kwargs["data"]
    assert isinstance(report, MediaItemPlaybackProgressReport)
    assert report.userid == "user-1"
    assert tracker.mass.music.mark_item_played.call_args.kwargs["userid"] == "user-1"
    assert report.player_id == QUEUE_ID
    tracker._report_to_scrobblers.assert_called_once_with(report)
    tracker._report_to_streaming_provider.assert_called_once_with(
        item, report, PlaybackState.PLAYING
    )


def test_a_new_current_item_is_announced_without_counting_a_play() -> None:
    """A new current item reaches the scrobblers at once, recording no play and sending none."""
    item = _item()
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    state = _state(item, PlaybackState.PLAYING)

    _run_report(tracker, queue, state, state, record_play=False)

    tracker.mass.signal_event.assert_not_called()
    tracker.mass.music.mark_item_played.assert_not_called()
    tracker._report_to_scrobblers.assert_called_once()
    assert tracker._report_to_scrobblers.call_args.args[0].is_playing


def test_a_track_that_failed_to_stream_is_not_announced() -> None:
    """An item with a stream error is not announced to the scrobblers as now playing."""
    item = _item()
    item.streamdetails = SimpleNamespace(stream_error=True, duration=None)
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    state = _state(item, PlaybackState.PLAYING)

    _run_report(tracker, queue, state, state, record_play=False)

    tracker._report_to_scrobblers.assert_not_called()


def test_a_short_track_is_not_announced_before_its_threshold() -> None:
    """A short track that meets its completion threshold at position zero is not scrobbled."""
    item = _item(duration=8)
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    state = _state(item, PlaybackState.PLAYING, elapsed=0)

    _run_report(tracker, queue, state, state, record_play=False)

    tracker._report_to_scrobblers.assert_not_called()


def test_stopping_before_the_threshold_is_announced() -> None:
    """Stopping before 5s elapsed still sends an is_playing=False report to the scrobblers."""
    item = _item(duration=180)
    tracker = _report_tracker(item, started_session_id=None, halted_by_command=True)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.IDLE)
    playing = _state(item, PlaybackState.PLAYING, elapsed=2)
    stopped = CompareState({**playing, "state": PlaybackState.IDLE})

    _run_report(tracker, queue, playing, stopped)

    tracker.mass.signal_event.assert_not_called()
    tracker.mass.music.mark_item_played.assert_not_called()
    tracker._report_to_scrobblers.assert_called_once()
    stop_report = tracker._report_to_scrobblers.call_args.args[0]
    assert not stop_report.is_playing
    assert not stop_report.fully_played


def test_clearing_the_queue_is_announced_as_stopped() -> None:
    """Clearing the queue while it plays sends an is_playing=False report to the scrobblers."""
    item = _item(duration=180)
    tracker = _report_tracker(item, started_session_id=None, halted_by_command=True)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.IDLE)
    playing = _state(item, PlaybackState.PLAYING, elapsed=2)
    cleared = CompareState(
        {**playing, "state": PlaybackState.IDLE, "current_item_id": None, "current_item": None}
    )

    _run_report(tracker, queue, playing, cleared)

    tracker._report_to_scrobblers.assert_called_once()
    assert not tracker._report_to_scrobblers.call_args.args[0].is_playing


def test_a_stream_error_is_announced_as_stopped() -> None:
    """
    An item whose stream failed is sent as no longer playing when its playback ends.

    The track is not announced as playing, but a display already showing it is still told
    it stopped, so it does not keep showing a track that failed to stream.
    """
    item = _item(duration=180)
    item.streamdetails = SimpleNamespace(stream_error=True, duration=None)
    tracker = _report_tracker(item, started_session_id=None, halted_by_command=True)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.IDLE)
    playing = _state(item, PlaybackState.PLAYING, elapsed=2)
    stopped = CompareState({**playing, "state": PlaybackState.IDLE})

    _run_report(tracker, queue, playing, stopped)

    tracker.mass.signal_event.assert_not_called()
    tracker.mass.music.mark_item_played.assert_not_called()
    tracker._report_to_scrobblers.assert_called_once()
    stop_report = tracker._report_to_scrobblers.call_args.args[0]
    assert not stop_report.is_playing
    assert not stop_report.fully_played


def test_a_pause_is_announced_as_no_longer_playing() -> None:
    """A pause sends an is_playing=False report, so a display stops showing it as playing."""
    item = _item(duration=180)
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PAUSED)
    playing = _state(item, PlaybackState.PLAYING, elapsed=2)
    paused = CompareState({**playing, "state": PlaybackState.PAUSED})

    _run_report(tracker, queue, playing, paused)

    tracker._report_to_scrobblers.assert_called_once()
    assert not tracker._report_to_scrobblers.call_args.args[0].is_playing


def test_resuming_from_a_pause_is_announced_as_playing() -> None:
    """Playing on from a pause sends an is_playing=True report for the current track."""
    item = _item(duration=180)
    tracker = _report_tracker(item)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    paused = _state(item, PlaybackState.PAUSED, elapsed=30)
    playing = CompareState({**paused, "state": PlaybackState.PLAYING})

    _run_report(tracker, queue, paused, playing)

    tracker._report_to_scrobblers.assert_called_once()
    assert tracker._report_to_scrobblers.call_args.args[0].is_playing


@pytest.mark.parametrize(
    ("new_playback_state", "elapsed", "record_play", "reaches_scrobblers"),
    [
        pytest.param(PlaybackState.PLAYING, 0, False, False, id="starts"),
        pytest.param(PlaybackState.PLAYING, 60, True, False, id="periodic"),
        pytest.param(PlaybackState.IDLE, 2, True, False, id="stops-early"),
        pytest.param(PlaybackState.PLAYING, 195, True, False, id="fully-played-still-playing"),
        pytest.param(PlaybackState.IDLE, 195, True, True, id="fully-played-ended"),
    ],
)
def test_a_hidden_item_is_only_reported_once_it_ended_fully_played(
    new_playback_state: PlaybackState,
    elapsed: int,
    record_play: bool,
    reaches_scrobblers: bool,
) -> None:
    """The scrobblers hear of a hidden item only once it stopped playing and is fully played."""
    item = _item()
    item.extra_attributes[ATTR_SHOWN_AS] = "Music Quiz"
    tracker = _report_tracker(item, halted_by_command=True)
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=new_playback_state)
    playing = _state(item, PlaybackState.PLAYING, elapsed=elapsed)
    new_state = CompareState({**playing, "state": new_playback_state})

    _run_report(tracker, queue, playing, new_state, record_play=record_play)

    reports = [call.args[0] for call in tracker._report_to_scrobblers.call_args_list]
    assert [report.fully_played for report in reports] == ([True] if reaches_scrobblers else [])
    tracker._report_to_streaming_provider.assert_called_once()
