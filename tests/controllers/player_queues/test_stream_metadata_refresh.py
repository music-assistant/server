"""A playing stream's now-playing info refreshes on its own clock and is published when it changes."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock

from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    PlayerType,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Radio
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
)
from tests.common import use_real_create_task

if TYPE_CHECKING:
    import pytest

QUEUE_ID = "player-1"
UPDATE_INTERVAL = 15


def _controller() -> tuple[
    PlayerQueuesController, StreamDetails, Any, list[StreamMetadata | None], Mock
]:
    """Return a queue playing a radio station, its stream details and its provider callback."""
    # what the provider answers on the next refresh
    answer: list[StreamMetadata | None] = [None]

    async def set_answer(streamdetails: StreamDetails, _elapsed_time: int) -> None:
        streamdetails.stream_metadata = answer[0]

    callback = AsyncMock(side_effect=set_answer)

    streamdetails = StreamDetails(
        provider="prov",
        item_id="station",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HLS,
        path="http://example.invalid/stream",
        duration=0,
        data={STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True},
        stream_metadata_update_callback=callback,
        stream_metadata_update_interval=UPDATE_INTERVAL,
    )
    item = QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="station",
        name="Station",
        duration=0,
        media_item=Radio(
            item_id="station",
            provider="prov",
            name="Station",
            provider_mappings={
                ProviderMapping(item_id="station", provider_domain="prov", provider_instance="prov")
            },
        ),
        streamdetails=streamdetails,
    )
    ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.logger = MagicMock()
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="P",
        available=True,
        items=1,
        current_index=0,
        current_item=item,
    )
    ctrl._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue, items=[item])}
    signal_update = Mock()
    ctrl.signal_update = signal_update  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    use_real_create_task(ctrl.mass)
    return ctrl, streamdetails, callback, answer, signal_update


def _player(elapsed: float, state: PlaybackState = PlaybackState.PLAYING) -> Any:
    """Return a player that plays the station at a fixed position."""
    return SimpleNamespace(
        player_id=QUEUE_ID,
        type=PlayerType.PLAYER,
        extra_data={},
        resolve_output_protocol=lambda: SimpleNamespace(
            paused_position_reliable=False,
            current_media=SimpleNamespace(source_id=QUEUE_ID, queue_item_id="station", uri=None),
        ),
        name="P",
        available=True,
        playback_state=state,
        fake_paused=False,
        active_source=QUEUE_ID,
        corrected_elapsed_time=elapsed,
        elapsed_time=elapsed,
        elapsed_time_last_updated=time.time(),
        group_members=[],
    )


def _settle(ctrl: PlayerQueuesController) -> None:
    """Let one update settle the queue state, so the next one compares against it."""
    ctrl._update_queue_from_player(_player(5))


async def test_provider_is_asked_again_while_the_queue_state_stands_still(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that reports no moving position must not starve the metadata refresh."""
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    ctrl, streamdetails, callback, answer, _signal_update = _controller()
    answer[0] = StreamMetadata(title="First")
    _settle(ctrl)
    assert callback.call_count == 1
    # the queue update that carries the new title's stream_title has passed; from here on
    # the queue state stands still: same position, same item, same title
    ctrl._update_queue_from_player(_player(5))
    assert callback.call_count == 1

    # the station changes song, but nothing else about the queue does
    answer[0] = StreamMetadata(title="Second")
    now += UPDATE_INTERVAL + 1
    ctrl._update_queue_from_player(_player(5))

    assert callback.call_count == 2
    assert streamdetails.stream_metadata is not None
    assert streamdetails.stream_metadata.title == "Second"


async def test_a_changed_answer_is_published_to_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue is told when the provider's answer changes what clients show."""
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    ctrl, _streamdetails, callback, answer, signal_update = _controller()
    answer[0] = StreamMetadata(title="First")
    _settle(ctrl)
    assert callback.call_count == 1
    assert signal_update.call_args_list == [((QUEUE_ID,), {})]

    # the same answer fetched again is no change, so it is not published again
    ctrl._update_queue_from_player(_player(5))
    signal_update.reset_mock()
    now += UPDATE_INTERVAL + 1
    ctrl._update_queue_from_player(_player(5))
    assert callback.call_count == 2
    signal_update.assert_not_called()

    # a new song is published
    answer[0] = StreamMetadata(title="Second", artist="Someone")
    now += UPDATE_INTERVAL + 1
    ctrl._update_queue_from_player(_player(5))
    assert callback.call_count == 3
    assert signal_update.call_args_list == [((QUEUE_ID,), {})]


async def test_no_refresh_while_the_queue_is_not_playing() -> None:
    """A stream that is not playing is not polled for now-playing info."""
    ctrl, _streamdetails, callback, _answer, _signal_update = _controller()
    for _ in range(2):
        ctrl._update_queue_from_player(_player(0, PlaybackState.IDLE))
    callback.assert_not_called()
