"""Tests for native WiiM playback and queue reconciliation."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from logging import getLogger
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.enums import EventType, MediaType, RepeatMode
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.wiim.native_queue import NativeQueueManager
from music_assistant.providers.wiim.playqueue_client import PlayQueueClient

if TYPE_CHECKING:
    from music_assistant.providers.wiim.player import WiimPlayer

QUEUE_ID = "queue"
SESSION_ID = "session"


def _track(number: int) -> PlayerMedia:
    return PlayerMedia(
        uri=f"library://track/{number}",
        queue_item_id=str(number),
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
        media_type=MediaType.TRACK,
        duration=180,
        title=f"Track {number}",
        artist="Artist",
        album="Album",
    )


def _url(media: PlayerMedia) -> str:
    return f"http://192.0.2.2/single/{media.queue_item_id}.wav"


def _queue_item(media: PlayerMedia) -> SimpleNamespace:
    return SimpleNamespace(
        queue_item_id=media.queue_item_id,
        available=True,
        media_type=media.media_type,
        duration=media.duration,
        media=media,
    )


@dataclass
class FakePlayQueue:
    """A stateful fake device with the observed one-based PlayQueue semantics."""

    urls: list[str] = field(default_factory=list)
    index: int = 1
    actions: list[str] = field(default_factory=list)
    reject_bulk: bool = False
    reject_create: bool = False
    reject_edit: bool = False
    skip_on_insert: bool = False

    def request(self, action: str, **args: str | int) -> dict[str, str]:
        """Apply a supported SOAP action to the fake playlist."""
        self.actions.append(action)
        if action == "CreateQueue":
            urls = PlayQueueClient.queue_urls(str(args["QueueContext"]))
            if self.reject_create or (self.reject_bulk and len(urls) > 1):
                raise PlayerCommandFailed("CreateQueue rejected")
            self.urls = urls
            self.index = 1
        elif action == "PlayQueueWithIndex":
            self.index = int(args["Index"])
        elif action == "GetQueueIndex":
            return {"CurrentIndex": str(self.index), "TrackNums": str(len(self.urls))}
        elif action == "BrowseQueue":
            return {
                "QueueContext": PlayQueueClient.playlist_context(
                    [(url, "<meta/>") for url in self.urls]
                )
            }
        elif action == "AppendTracksInQueueEx":
            if self.reject_edit:
                raise PlayerCommandFailed("Append rejected")
            urls = PlayQueueClient.queue_urls(str(args["QueueContext"]))
            if args["Direction"] == 1:
                self.urls[self.index : self.index] = urls
                if self.skip_on_insert:
                    self.index += 1
                    self.skip_on_insert = False
            else:
                self.urls.extend(urls)
        elif action == "RemoveTracksInQueue":
            self.urls.pop(int(args["RangStart"]) - 1)
        elif action == "MoveTracksInQueue":
            self.urls.insert(int(args["ToIndex"]) - 1, self.urls.pop(int(args["IndexList"]) - 1))
        else:
            pytest.fail(f"Unexpected SOAP action: {action}")
        return {}


class QueueHarness:
    """Supply the MA queue, player and stream URL boundaries to the real manager."""

    def __init__(self) -> None:
        """Create an ordinary standalone playback session with 60 tracks."""
        self.tracks = [_track(i) for i in range(60)]
        self.device = FakePlayQueue()
        self.queue = SimpleNamespace(
            repeat_mode=RepeatMode.OFF, crossfade_enabled=False, flow_mode=False
        )
        self.data = SimpleNamespace(session_id=SESSION_ID, sleep_timer_target=None)
        self.unsubscribe = Mock()
        self.subscribe = Mock(return_value=self.unsubscribe)
        self.queues = SimpleNamespace(
            get=Mock(return_value=self.queue),
            queue_data_or_none=Mock(return_value=self.data),
            index_by_id=self.index_by_id,
            items=self.items,
            player_media_from_queue_item=AsyncMock(side_effect=lambda item: item.media),
        )
        self.streams = SimpleNamespace(
            resolve_stream_url=AsyncMock(side_effect=lambda _pid, media: _url(media)),
            stream_url_serves_as_file=Mock(return_value=False),
        )
        self.player = Mock()
        self.player.logger = getLogger(__name__)
        self.player.mass = SimpleNamespace(
            subscribe=self.subscribe, player_queues=self.queues, streams=self.streams
        )
        self.player.native_ip = "192.0.2.1"
        self.player.protocol_id = "wiim-test"
        self.player._description_url = "http://192.0.2.1/description.xml"
        self.player._native_queue_enabled.return_value = True
        self.player._native_groups.members_of.return_value = []
        self.player._native_groups.role_of.return_value = "standalone"
        self.manager = NativeQueueManager(cast("WiimPlayer", self.player))

    def index_by_id(self, _queue_id: str, item_id: str) -> int | None:
        """Find the MA queue item by ID."""
        return next(
            (i for i, media in enumerate(self.tracks) if media.queue_item_id == item_id), None
        )

    def items(self, _queue_id: str, *, limit: int, offset: int) -> list[SimpleNamespace]:
        """Return a snapshot of the requested MA queue window."""
        return [_queue_item(media) for media in self.tracks[offset : offset + limit]]

    async def start(self) -> bool:
        """Start playback using the first track in the MA queue."""
        media = self.tracks[0]
        return await self.manager.start(media, _url(media), "<meta/>")

    def notify(self, queue_id: str = QUEUE_ID) -> None:
        """Emit a queue update through the registered subscription callback."""
        callback, event = self.subscribe.call_args.args
        assert event == EventType.QUEUE_ITEMS_UPDATED
        callback(SimpleNamespace(object_id=queue_id))

    async def wait_for_edits(self) -> None:
        """Wait for the debounced worker, including any scheduled retry pass."""
        worker = self.manager._worker
        assert worker is not None
        await asyncio.wait_for(asyncio.shield(worker), timeout=5)


@pytest.fixture
async def harness() -> AsyncIterator[QueueHarness]:
    """Create the real manager with mocked MA and device dependencies."""
    harness = QueueHarness()
    with (
        patch.object(PlayQueueClient, "request", side_effect=harness.device.request),
        patch(
            "music_assistant.providers.wiim.native_queue.create_didl_metadata",
            return_value="<meta/>",
        ),
    ):
        harness.manager.attach()
        try:
            yield harness
        finally:
            await harness.manager.detach()


@pytest.mark.asyncio
async def test_start_and_lookahead(harness: QueueHarness) -> None:
    """Populate at most 50 tracks and only resolve URLs for upcoming entries."""
    assert await harness.start()
    assert harness.device.urls == [_url(media) for media in harness.tracks[:50]]
    assert harness.device.actions == ["CreateQueue", "PlayQueueWithIndex"]
    assert harness.streams.resolve_stream_url.await_count == 49
    media = harness.manager.current_media()
    assert media is not None
    assert media.queue_item_id == "0"


@pytest.mark.asyncio
async def test_position_and_tail_append(harness: QueueHarness) -> None:
    """Follow physical skips and append only at the native queue tail."""
    assert await harness.start()
    harness.device.index = 4
    await harness.manager.sync_position()
    media = harness.manager.current_media()
    assert media is not None
    assert media.queue_item_id == "3"
    assert harness.player._attr_elapsed_time == 0
    next_media = harness.tracks[4]
    assert await harness.manager.enqueue(next_media, _url(next_media), "<meta/>")
    assert len(harness.device.urls) == 50
    harness.device.index = 50
    next_media = harness.tracks[50]
    assert await harness.manager.enqueue(next_media, _url(next_media), "<meta/>")
    assert await harness.manager.enqueue(next_media, _url(next_media), "<meta/>")
    assert len(harness.device.urls) == 51
    assert harness.device.actions.count("AppendTracksInQueueEx") == 1


@pytest.mark.asyncio
async def test_opt_out_and_reset(harness: QueueHarness) -> None:
    """Leave standard playback in control when disabled or reset."""
    harness.player._native_queue_enabled.return_value = False
    assert not await harness.start()
    assert not harness.device.actions
    harness.player._native_queue_enabled.return_value = True
    assert await harness.start()
    await harness.manager.reset()
    assert not harness.manager.active
    assert harness.manager.current_media() is None
    media = harness.tracks[1]
    assert not await harness.manager.enqueue(media, _url(media), "<meta/>")


@pytest.mark.asyncio
async def test_native_start_fallback(harness: QueueHarness) -> None:
    """Retry a rejected bulk queue with one track, then fall back on total failure."""
    harness.device.reject_bulk = True
    assert await harness.start()
    assert harness.device.urls == [_url(harness.tracks[0])]
    assert harness.device.actions.count("CreateQueue") == 2
    harness.device.reject_create = True
    assert not await harness.start()
    assert not harness.manager.active


@pytest.mark.parametrize("operation", ["insert", "append", "remove", "reorder"])
@pytest.mark.asyncio
async def test_reconcile_queue_edit(harness: QueueHarness, operation: str) -> None:
    """Reconcile future entries without restarting playback or altering its history."""
    del harness.tracks[8:]
    assert await harness.start()
    harness.device.index = 3
    await harness.manager.sync_position()
    prefix = harness.device.urls[:3]
    if operation == "insert":
        harness.tracks.insert(3, _track(99))
        action = "AppendTracksInQueueEx"
    elif operation == "append":
        harness.tracks.append(_track(99))
        action = "AppendTracksInQueueEx"
    elif operation == "remove":
        harness.tracks.pop(4)
        action = "RemoveTracksInQueue"
    else:
        harness.tracks[3:6] = reversed(harness.tracks[3:6])
        action = "MoveTracksInQueue"
    harness.notify()
    await harness.wait_for_edits()
    assert harness.device.urls == [_url(media) for media in harness.tracks]
    assert harness.device.urls[:3] == prefix
    assert harness.device.index == 3
    assert action in harness.device.actions
    assert harness.device.actions.count("CreateQueue") == 1
    assert harness.device.actions.count("PlayQueueWithIndex") == 1
    media = harness.manager.current_media()
    assert media is not None
    assert media.queue_item_id == "2"


@pytest.mark.asyncio
async def test_unrelated_and_stale_events(harness: QueueHarness) -> None:
    """Ignore unrelated queues and events belonging to an expired playback session."""
    assert await harness.start()
    harness.notify("another-queue")
    assert harness.manager._worker is None
    harness.data.session_id = "new-session"
    harness.tracks.insert(1, _track(99))
    original_actions = harness.device.actions.copy()
    harness.notify()
    await harness.wait_for_edits()
    assert harness.device.actions == original_actions


@pytest.mark.asyncio
async def test_remote_skip_during_reconciliation(harness: QueueHarness) -> None:
    """Refresh the playback index before further edits if the remote skips mid-edit."""
    del harness.tracks[6:]
    assert await harness.start()
    harness.device.skip_on_insert = True
    harness.tracks.insert(1, _track(99))
    harness.tracks[3], harness.tracks[4] = harness.tracks[4], harness.tracks[3]
    harness.notify()
    await harness.wait_for_edits()
    assert harness.device.urls == [_url(media) for media in harness.tracks]
    media = harness.manager.current_media()
    assert media is not None
    assert media.queue_item_id == "99"
    assert harness.device.actions.count("CreateQueue") == 1


@pytest.mark.asyncio
async def test_rejected_edit_does_not_restart(harness: QueueHarness) -> None:
    """Suspend failed reconciliation while preserving known playback state."""
    del harness.tracks[5:]
    assert await harness.start()
    original = harness.device.urls.copy()
    harness.device.reject_edit = True
    harness.tracks.insert(1, _track(99))
    harness.notify()
    await harness.wait_for_edits()
    assert harness.device.urls == original
    media = harness.manager.current_media()
    assert media is not None
    assert media.queue_item_id == "0"
    assert harness.device.actions.count("CreateQueue") == 1
    actions = harness.device.actions.copy()
    harness.notify()
    assert harness.device.actions == actions
    assert not harness.manager._dirty


@pytest.mark.asyncio
async def test_external_queue_change_invalidates_cache(harness: QueueHarness) -> None:
    """Do not mutate an externally modified device playlist using stale indices."""
    assert await harness.start()
    harness.device.urls[2] = "http://192.0.2.2/other.wav"
    harness.notify()
    await harness.wait_for_edits()
    assert harness.manager.current_media() is None
    assert "RemoveTracksInQueue" not in harness.device.actions
    assert "MoveTracksInQueue" not in harness.device.actions
    assert "AppendTracksInQueueEx" not in harness.device.actions


@pytest.mark.asyncio
async def test_detach_unsubscribes(harness: QueueHarness) -> None:
    """Register once and unsubscribe when detaching the manager."""
    harness.manager.attach()
    harness.subscribe.assert_called_once()
    assert await harness.start()
    await harness.manager.detach()
    harness.unsubscribe.assert_called_once()
    assert not harness.manager.active


@pytest.mark.parametrize("flag", ["crossfade_enabled", "flow_mode"])
@pytest.mark.asyncio
async def test_special_playback_uses_single_track(harness: QueueHarness, flag: str) -> None:
    """Do not prepopulate future tracks for crossfade or flow-mode queues."""
    setattr(harness.queue, flag, True)
    assert await harness.start()
    assert harness.device.urls == [_url(harness.tracks[0])]
    harness.streams.resolve_stream_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_detach_discards_pending_edit(harness: QueueHarness) -> None:
    """Do not mutate the device after the queue manager has detached."""
    assert await harness.start()
    original = harness.device.actions.copy()
    harness.tracks.insert(1, _track(99))
    harness.notify()
    await harness.manager.detach()
    assert harness.device.actions == original
    assert not harness.manager.active
