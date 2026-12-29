"""
Tests for handing playback progress reports to the scrobbler plugins.

The playback tracker sends current-track reports to scrobblers immediately, independently
from the MEDIA_ITEM_PLAYED event that external clients consume.
"""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, Mock

from music_assistant_models.enums import (
    EventType,
    MediaType,
    PlaybackState,
    ProviderFeature,
    ProviderType,
)
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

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


def test_the_event_and_the_hook_receive_the_same_report() -> None:
    """
    A progress report reaches the event bus, the scrobbler plugins and the streaming provider.

    The play counts for the user who enqueued the item, not for the queue's owner.
    """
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
    item = SimpleNamespace(
        queue_item_id="qi-1",
        media_item=track,
        streamdetails=None,
        duration=200,
        media_type=MediaType.TRACK,
        name="Track",
        extra_attributes={},
        userid="user-1",
    )
    logger = MagicMock()
    logger.isEnabledFor.return_value = False
    tracker = SimpleNamespace(
        _queue_data={
            QUEUE_ID: SimpleNamespace(
                userid="owner-1",
                enqueued_media_items=[],
                credited_albums=set(),
                served_item_ids={"qi-1": None},
            )
        },
        get_item=Mock(return_value=item),
        _apply_probed_duration=Mock(),
        _should_mark_played=Mock(return_value=True),
        _is_user_initiated_play=Mock(return_value=True),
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
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.PLAYING)
    state = CompareState(
        queue_id=QUEUE_ID,
        state=PlaybackState.PLAYING,
        current_item_id="qi-1",
        current_item=cast("Any", item),
        next_item_id=None,
        elapsed_time=60,
        last_playing_elapsed_time=60,
        stream_title=None,
        codec_type=None,
        output_player_ids=None,
    )

    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), state, state
    )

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

    # A new current item is sent to scrobblers immediately without recording a play.
    tracker.mass.signal_event.reset_mock()
    tracker.mass.music.mark_item_played.reset_mock()
    tracker._report_to_scrobblers.reset_mock()
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), state, state, record_play=False
    )

    tracker.mass.signal_event.assert_not_called()
    tracker.mass.music.mark_item_played.assert_not_called()
    tracker._report_to_scrobblers.assert_called_once()
    assert tracker._report_to_scrobblers.call_args.args[0].is_playing

    # A track that failed to stream must not be announced as now playing.
    tracker._report_to_scrobblers.reset_mock()
    item.streamdetails = SimpleNamespace(stream_error=True, duration=None)
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), state, state, record_play=False
    )
    tracker._report_to_scrobblers.assert_not_called()

    # A short track can meet the completion threshold at position zero; don't send
    # that report through the early path where scrobbler plugins could scrobble it.
    item.streamdetails = None
    item.duration = 8
    state["elapsed_time"] = 0
    state["last_playing_elapsed_time"] = 0
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), state, state, record_play=False
    )
    tracker._report_to_scrobblers.assert_not_called()


def test_stop_before_threshold_notifies_scrobblers() -> None:
    """Stopping or clearing a queue before 5s still sends an is_playing=False report."""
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
    item = SimpleNamespace(
        queue_item_id="qi-1",
        media_item=track,
        streamdetails=None,
        duration=180,
        media_type=MediaType.TRACK,
        name="Track",
        extra_attributes={},
        userid="user-1",
    )
    logger = MagicMock()
    logger.isEnabledFor.return_value = False
    tracker = SimpleNamespace(
        _queue_data={
            QUEUE_ID: SimpleNamespace(
                userid="owner-1",
                enqueued_media_items=[],
                credited_albums=set(),
                served_item_ids={"qi-1": None},
                started_session_id=None,
                halted_by_command=True,
            )
        },
        get_item=Mock(return_value=item),
        _apply_probed_duration=Mock(),
        _should_mark_played=Mock(return_value=True),
        _is_user_initiated_play=Mock(return_value=True),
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
    for name in ("_pick_item_to_report", "_judge_play", "_record_play"):
        setattr(tracker, name, partial(getattr(PlaybackTrackerMixin, name), tracker))
    queue = SimpleNamespace(queue_id=QUEUE_ID, display_name="Q", state=PlaybackState.IDLE)
    prev_playing = CompareState(
        queue_id=QUEUE_ID,
        state=PlaybackState.PLAYING,
        current_item_id="qi-1",
        current_item=cast("Any", item),
        next_item_id=None,
        elapsed_time=2,
        last_playing_elapsed_time=2,
        stream_title=None,
        codec_type=None,
        output_player_ids=None,
    )
    stopped_state = CompareState({**prev_playing, "state": PlaybackState.IDLE})

    # Stopping before 5s elapsed notifies scrobblers without recording a play.
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), prev_playing, stopped_state
    )
    tracker.mass.signal_event.assert_not_called()
    tracker.mass.music.mark_item_played.assert_not_called()
    tracker._report_to_scrobblers.assert_called_once()
    stop_report = tracker._report_to_scrobblers.call_args.args[0]
    assert not stop_report.is_playing
    assert not stop_report.fully_played

    # Clearing the queue while playing (< 5s elapsed) also notifies scrobblers.
    cleared_state = CompareState({**stopped_state, "current_item_id": None, "current_item": None})
    tracker._report_to_scrobblers.reset_mock()
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), prev_playing, cleared_state
    )
    tracker._report_to_scrobblers.assert_called_once()
    assert not tracker._report_to_scrobblers.call_args.args[0].is_playing

    # A stream error on stop must not emit a stop report either.
    item.streamdetails = SimpleNamespace(stream_error=True, duration=None)
    tracker._report_to_scrobblers.reset_mock()
    PlaybackTrackerMixin._handle_playback_progress_report(
        cast("Any", tracker), cast("Any", queue), prev_playing, stopped_state
    )
    tracker._report_to_scrobblers.assert_not_called()
