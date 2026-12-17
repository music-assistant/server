"""The queue asks the provider for new radio metadata when the listener reaches a new title."""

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
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.controllers.streams.inband_titles import record_inband_title
from tests.common import use_real_create_task

if TYPE_CHECKING:
    import pytest

QUEUE_ID = "player-1"
NEXT_SONG = "Daft Punk - One More Time"
# where the reader found the next song: a burst when the stream opened put it far ahead
NEXT_SONG_POSITION = 27


def _controller() -> tuple[PlayerQueuesController, StreamDetails, AsyncMock]:
    """Return a queue playing a radio station whose next song was read ahead, and its callback."""
    callback = AsyncMock()
    streamdetails = StreamDetails(
        provider="prov",
        item_id="station",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.ICY,
        path="http://example.invalid/stream",
        duration=0,
        data={STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True},
        stream_metadata_update_callback=callback,
        stream_metadata_update_interval=30,
        buffer=Mock(spec=AudioBuffer, first_buffered_chunk=0, seconds_available=NEXT_SONG_POSITION),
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
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    use_real_create_task(ctrl.mass)
    return ctrl, streamdetails, callback


def _player(elapsed: float) -> Any:
    """Return a player that plays the station at this position."""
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
        playback_state=PlaybackState.PLAYING,
        fake_paused=False,
        active_source=QUEUE_ID,
        corrected_elapsed_time=elapsed,
        elapsed_time=elapsed,
        elapsed_time_last_updated=time.time(),
        group_members=[],
    )


async def test_provider_is_asked_when_the_listener_reaches_the_next_song(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next song shows when it is heard, not when the reader found it, nor 30 s later."""
    # a queue that plays adds the time since its last update to its position: with the
    # clock stopped, the position is the one the player reports, however slow the test runs
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    ctrl, streamdetails, callback = _controller()
    ctrl._update_queue_from_player(_player(5))
    assert callback.call_count == 1
    record_inband_title(streamdetails, NEXT_SONG)

    ctrl._update_queue_from_player(_player(NEXT_SONG_POSITION - 1))
    assert streamdetails.data is not None
    assert STREAMDETAILS_INBAND_TITLE_KEY not in streamdetails.data
    assert callback.call_count == 1

    ctrl._update_queue_from_player(_player(NEXT_SONG_POSITION))

    assert streamdetails.data[STREAMDETAILS_INBAND_TITLE_KEY] == NEXT_SONG
    assert callback.call_count == 2
