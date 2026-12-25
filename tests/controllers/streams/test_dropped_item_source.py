"""Tests for handing the stream slot of a track a player gave up on to the track it asks for next."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.models.music_provider import MusicProvider
from tests.common import bare_queue_controller, pass_live_dsp_through
from tests.controllers.streams.route_rig import real_streams_controller

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# a wait of these tests ends only once nothing else can run, however busy the machine is
pytestmark = pytest.mark.usefixtures("virtual_clock", "encoder_bypassed")

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
LIMITED = "limited--1"
UNLIMITED = "local--1"
# audio chunks every streamed track has
CHUNKS = 3
# the names the stream route's controller leaves a mock in these tests, and why
ROUTE_STUBS = {
    "get_crossfade_mode": "the queue has no crossfade",
    "serves_as_file": "the speaker gets a stream, not a file",
    "_queue_stream_requests.mark_served_to_end": "not exercised by these tests yet",
    "_update_audio_processing_context": "not exercised by these tests yet",
}


class _Connection:
    """A player connection whose writes the test lets through or breaks off one at a time."""

    def __init__(self) -> None:
        """Initialize a connection without any write waiting yet."""
        self._pending: asyncio.Queue[None] = asyncio.Queue()
        self._verdicts: asyncio.Queue[bool] = asyncio.Queue()
        self.protocol = Mock()
        self.writer = Mock()
        self.writer.write_headers = AsyncMock()
        self.writer.write = AsyncMock(side_effect=self._write)
        self.writer.write_eof = AsyncMock()
        self.writer.drain = AsyncMock()

    async def next_write(self) -> None:
        """Wait until the response tries to write its next chunk to the player."""
        await asyncio.wait_for(self._pending.get(), 1)

    def deliver(self) -> None:
        """Let the waiting write reach the player."""
        self._verdicts.put_nowait(True)

    def close(self) -> None:
        """Close the connection, before the response notices it on its next write."""
        # what aiohttp does as soon as it reads the player's close
        self.protocol.transport = None

    def drop(self) -> None:
        """Break the connection off, as a player does when it gives up on the track."""
        self.close()
        self._verdicts.put_nowait(False)

    async def _write(self, _data: bytes) -> None:
        """Hold a write until the test decides whether the player still reads."""
        self._pending.put_nowait(None)
        if not await self._verdicts.get():
            raise ConnectionResetError("Cannot write to closing transport")


class _Harness:
    """A streams controller serving one queue, with the queue's real source release behind it."""

    def __init__(self, *items: QueueItem) -> None:
        """
        Wire a bare streams controller to a queue holding the given items.

        :param items: The queue items, in queue order.
        """
        self.calls: list[str] = []
        self.details_waiting = asyncio.Event()
        self.details_released = asyncio.Event()
        self._background: list[asyncio.Task[Any]] = []
        self.queue_data = PlayerQueueData(
            queue=MagicMock(queue_id=QUEUE_ID, display_name="Queue"),
            items=list(items),
            session_id=SESSION_ID,
        )
        self._queues = _queues_controller(self.queue_data)
        self.release = AsyncMock(side_effect=self._release)

        player_queues = MagicMock()
        player_queues.get.return_value = self.queue_data.queue
        player_queues.queue_data.return_value = self.queue_data
        player_queues.get_item.side_effect = self._queues.get_item
        player_queues.track_loaded_in_buffer.side_effect = self._track_loaded
        player_queues.release_failed_item_source = self.release

        player = MagicMock()
        player.stop_called = False
        player.requires_content_length = False

        self.ctrl = real_streams_controller(MagicMock(), MagicMock(), ROUTE_STUBS)
        self.ctrl.logger = Mock()
        self.ctrl._log_request = Mock()
        self.ctrl._active_output_streams = 0
        self.ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
        self.ctrl.mass.player_queues = player_queues
        self.ctrl.mass.players.get_output_protocol.return_value = player
        self.ctrl.mass.config.get_raw_core_config_value.return_value = 8
        self.ctrl.mass.create_task.side_effect = self._create_task
        pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100)
        self.ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
        self.ctrl.audio.get_output_format = AsyncMock(
            return_value=AudioFormat(content_type=ContentType.FLAC, sample_rate=44100)
        )
        self.ctrl.audio.get_stream_details = AsyncMock(side_effect=self._stream_details)
        self.ctrl.audio.get_queue_item_stream.side_effect = _source
        self.ctrl.audio.fade_into_pending.return_value = False
        self.ctrl.serves_as_file.return_value = False
        pass_live_dsp_through(self.ctrl.audio)

    def start(
        self, item_id: str, method: str = "GET", session_id: str = SESSION_ID
    ) -> tuple[asyncio.Task[web.StreamResponse], _Connection]:
        """
        Let the player request the audio of a queue item.

        :param item_id: The queue item the player asks for.
        :param method: The HTTP method of the request.
        :param session_id: The playback session the request's URL names.
        """
        connection = _Connection()
        request = make_mocked_request(
            method,
            f"/single/{session_id}/{QUEUE_ID}/{item_id}/{PLAYER_ID}.flac",
            match_info={
                "session_id": session_id,
                "queue_id": QUEUE_ID,
                "queue_item_id": item_id,
                "player_id": PLAYER_ID,
                "fmt": "flac",
            },
            writer=connection.writer,
            protocol=connection.protocol,
        )
        task = asyncio.create_task(StreamsController.serve_queue_item_stream(self.ctrl, request))
        return task, connection

    async def settle(self) -> None:
        """Wait for the source releases running in the background."""
        await asyncio.gather(*self._background)

    async def _release(self, queue_id: str, queue_item_id: str) -> None:
        """Record the release, then let the queue release the item's source for real."""
        self.calls.append(f"release:{queue_item_id}")
        await self._queues.release_failed_item_source(queue_id, queue_item_id)

    def _track_loaded(self, queue_id: str, item_id: str) -> None:
        """Record the item whose first chunk reached the player, as the queue does."""
        self.queue_data.last_served_item_id = item_id

    async def _stream_details(self, queue_item: QueueItem) -> StreamDetails:
        """Resolve nothing: hold the request until the test lets it fail."""
        self.calls.append(f"details:{queue_item.queue_item_id}")
        self.details_waiting.set()
        await self.details_released.wait()
        raise RuntimeError("no stream details in this test")

    def _create_task(self, coro: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        """Start a background task the way the server does, eagerly."""
        task: asyncio.Task[Any] = asyncio.Task(
            coro, loop=asyncio.get_running_loop(), eager_start=True
        )
        self._background.append(task)
        return task


def _queues_controller(queue_data: PlayerQueueData) -> PlayerQueuesController:
    """Build a bare queue controller that holds the given queue and two providers."""
    queues = bare_queue_controller()
    queues.logger = MagicMock()
    queues._queue_data = {QUEUE_ID: queue_data}
    limited = MagicMock(spec=MusicProvider)
    limited.name = "Limited"
    limited.max_concurrent_streams = 1
    limited.has_available_stream_slot = False
    unlimited = MagicMock(spec=MusicProvider)
    unlimited.name = "Local"
    unlimited.max_concurrent_streams = None
    unlimited.has_available_stream_slot = True
    providers = {LIMITED: limited, UNLIMITED: unlimited}
    queues.mass = MagicMock()
    queues.mass.get_provider.side_effect = lambda instance, **_kwargs: providers.get(instance)
    return queues


def _item(item_id: str, provider: str | None = None) -> QueueItem:
    """
    Build a queue item, with a still-filling source when a provider is given.

    :param item_id: The queue item id.
    :param provider: Provider instance of the item's source, or None for an item whose
        audio the request still has to resolve.
    """
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id=item_id, name=item_id, duration=180)
    if provider is None:
        return queue_item
    audio_buffer = MagicMock(spec=AudioBuffer)
    audio_buffer.is_buffering = True
    # no audio to play yet, so a request for the item still needs its source
    audio_buffer.is_playable = False
    audio_buffer.is_valid.return_value = True

    async def _clear() -> None:
        # clearing cancels the producer, so the buffer no longer fills
        audio_buffer.is_buffering = False

    audio_buffer.clear = AsyncMock(side_effect=_clear)
    queue_item.streamdetails = StreamDetails(
        provider=provider,
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        path=f"http://test.invalid/{item_id}.mp3",
        duration=180,
    )
    queue_item.streamdetails.buffer = audio_buffer
    return queue_item


def _buffer(queue_item: QueueItem) -> MagicMock:
    """Return the buffer double attached to a queue item's source."""
    assert queue_item.streamdetails is not None
    assert isinstance(queue_item.streamdetails.buffer, MagicMock)
    return queue_item.streamdetails.buffer


async def _source(**_kwargs: Any) -> AsyncGenerator[bytes]:
    """Yield the audio of the requested queue item."""
    for _ in range(CHUNKS):
        yield b"\0" * 4


def _hold_clears(*items: QueueItem) -> tuple[asyncio.Event, asyncio.Event]:
    """
    Make clearing these items' buffers wait, like a source that takes a while to stop.

    :param items: The queue items whose buffer clears to hold.
    :return: An event set once a clear started, and the gate that lets the clears finish.
    """
    started, gate = asyncio.Event(), asyncio.Event()
    for queue_item in items:
        audio_buffer = _buffer(queue_item)

        async def _held_clear(audio_buffer: MagicMock = audio_buffer) -> None:
            started.set()
            await gate.wait()
            audio_buffer.is_buffering = False

        audio_buffer.clear.side_effect = _held_clear
    return started, gate


async def _end_two_requests_unnoticed(harness: _Harness) -> None:
    """Let the player ask for "first" and "second" and break both off before any audio."""
    first_stream, first_player = harness.start("first")
    await first_player.next_write()
    second_stream, second_player = harness.start("second")
    await second_player.next_write()
    # the later one ends first, so neither counts as newer at the other's end
    second_player.drop()
    await second_stream
    first_player.drop()
    await first_stream


async def _stream_first_chunk(connection: _Connection) -> None:
    """Deliver the first chunk and leave the response streaming, waiting at the next one."""
    await connection.next_write()
    connection.deliver()
    await connection.next_write()


async def test_a_track_dropped_earlier_hands_its_slot_to_the_next_request() -> None:
    """A player that broke off a track and later asks for another one gets the slot back."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    await _stream_first_chunk(player)
    player.drop()
    await stream
    await harness.settle()
    # nothing tells yet whether the player comes back for it
    _buffer(dropped).clear.assert_not_awaited()

    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]
    await harness.settle()

    _buffer(dropped).clear.assert_awaited_once()
    # freed before the requested track resolves its own audio
    assert harness.calls == ["release:dropped", "details:upcoming"]


@pytest.mark.parametrize(
    ("has_own_audio", "holds_start"),
    [(True, True), (True, False), (False, True)],
    ids=["own-audio", "start-dropped", "no-audio"],
)
async def test_asking_for_the_playing_track_after_the_next_one_frees_a_slot_only_when_needed(
    has_own_audio: bool, holds_start: bool
) -> None:
    """A new group leader asks again for the playing track after the old one fetched the next."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming", LIMITED)
    harness = _Harness(playing, upcoming)
    # the source of the playing track delivered all of its audio
    _buffer(playing).is_buffering = False
    _buffer(playing).is_playable = has_own_audio
    _buffer(playing).is_valid.return_value = holds_start
    # the old leader's short (HLS-like) requests for both tracks ended
    harness.queue_data.last_served_item_id = "upcoming"

    stream, player = harness.start("playing")
    await player.next_write()

    if has_own_audio and holds_start:
        harness.release.assert_not_awaited()
        _buffer(upcoming).clear.assert_not_awaited()
    else:
        harness.release.assert_awaited_once_with(QUEUE_ID, "upcoming")
        _buffer(upcoming).clear.assert_awaited_once()
    player.drop()
    await stream
    await harness.settle()


@pytest.mark.parametrize(
    ("first_second_held", "frees_slot"),
    [(29, False), (30, True)],
    ids=["holds-its-start", "start-dropped"],
)
async def test_asking_again_for_a_track_started_partway_frees_a_slot_only_when_needed(
    first_second_held: int, frees_slot: bool
) -> None:
    """The stream of a track started partway begins there, so its buffer needs nothing before it."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming", LIMITED)
    harness = _Harness(playing, upcoming)
    assert playing.streamdetails is not None
    playing.streamdetails.seek_position = 29
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE)
    audio_buffer = AudioBuffer(pcm_format, is_realtime=True)
    audio_buffer._discarded_chunks = first_second_held
    await audio_buffer._put(bytes(pcm_format.pcm_sample_size))
    await audio_buffer._set_eof()
    playing.streamdetails.buffer = audio_buffer
    # the old leader of the group fetched the next track before the new one asks
    harness.queue_data.last_served_item_id = "upcoming"

    stream, player = harness.start("playing")
    await player.next_write()

    assert _buffer(upcoming).clear.await_count == frees_slot
    player.drop()
    await stream
    await harness.settle()


@pytest.mark.parametrize("has_own_audio", [True, False], ids=["own-audio", "no-audio"])
async def test_a_next_track_request_ending_after_the_playing_one_frees_a_slot_only_when_needed(
    has_own_audio: bool,
) -> None:
    """The old group leader's last request ends after the new leader asked for the playing track."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming", LIMITED)
    harness = _Harness(playing, upcoming)
    _buffer(playing).is_buffering = False
    _buffer(playing).is_playable = has_own_audio
    old_leader_stream, old_leader = harness.start("upcoming")
    await _stream_first_chunk(old_leader)
    new_leader_stream, new_leader = harness.start("playing")
    await new_leader.next_write()

    old_leader.drop()
    await old_leader_stream
    await harness.settle()

    if has_own_audio:
        harness.release.assert_not_awaited()
        _buffer(upcoming).clear.assert_not_awaited()
    else:
        harness.release.assert_awaited_once_with(QUEUE_ID, "upcoming")
        _buffer(upcoming).clear.assert_awaited_once()
    new_leader.drop()
    await new_leader_stream
    await harness.settle()


@pytest.mark.parametrize("upcoming_fills", [True, False], ids=["still-filling", "filled"])
async def test_a_next_track_kept_for_the_new_leader_is_freed_for_a_track_without_audio(
    upcoming_fills: bool,
) -> None:
    """A skip after a new group leader asked again for the playing track still frees the slot."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming", LIMITED)
    harness = _Harness(playing, upcoming, _item("third"))
    harness.details_released.set()
    _buffer(playing).is_buffering = False
    _buffer(playing).is_playable = True
    # a source that filled its buffer holds no slot, so it is not kept on record
    _buffer(upcoming).is_buffering = upcoming_fills
    harness.queue_data.last_served_item_id = "upcoming"
    replay, new_leader = harness.start("playing")
    await _stream_first_chunk(new_leader)
    new_leader.drop()
    await replay
    await harness.settle()
    harness.release.assert_not_awaited()

    with pytest.raises(web.HTTPNotFound):
        await harness.start("third")[0]
    await harness.settle()

    assert ("release:upcoming" in harness.calls) is upcoming_fills


async def test_a_track_dropped_after_the_next_request_hands_its_slot_over() -> None:
    """The next request usually arrives before the server notices the drop on its next write."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    stream, player = harness.start("dropped")
    await _stream_first_chunk(player)
    next_request, _ = harness.start("upcoming")
    await harness.details_waiting.wait()
    # still streaming when the next track was asked for
    harness.release.assert_not_awaited()

    player.drop()
    await stream
    await harness.settle()

    _buffer(dropped).clear.assert_awaited_once()
    harness.details_released.set()
    with pytest.raises(web.HTTPNotFound):
        await next_request


async def test_a_closed_connection_hands_its_slot_over_when_the_next_request_arrives() -> None:
    """A close the server has already read counts before the response fails its next write."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    await _stream_first_chunk(player)
    player.close()

    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]

    # freed before the requested track resolves its own audio
    assert harness.calls == ["release:dropped", "details:upcoming"]
    player.drop()
    await stream
    await harness.settle()
    _buffer(dropped).clear.assert_awaited_once()


async def test_a_track_dropped_before_its_first_audio_hands_its_slot_to_the_next_request() -> None:
    """A track that never got audio out is not the last served one, yet it can hold the slot."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    await player.next_write()
    # the player moved on before the first chunk reached it
    player.drop()
    await stream
    await harness.settle()
    _buffer(dropped).clear.assert_not_awaited()

    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]
    await harness.settle()

    _buffer(dropped).clear.assert_awaited_once()
    # freed before the requested track resolves its own audio
    assert harness.calls == ["release:dropped", "details:upcoming"]

    # what a request checked is forgotten, so the next one does not check it again
    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]
    await harness.settle()
    assert harness.calls == ["release:dropped", "details:upcoming", "details:upcoming"]


async def test_asking_again_for_a_track_dropped_before_its_first_audio_keeps_its_source() -> None:
    """A reconnect after a first write that failed still needs the track's source."""
    track = _item("track", LIMITED)
    harness = _Harness(track)
    first, first_player = harness.start("track")
    await first_player.next_write()
    first_player.drop()
    await first
    second, second_player = harness.start("track")
    await _stream_first_chunk(second_player)

    second_player.drop()
    await second
    await harness.settle()

    _buffer(track).clear.assert_not_awaited()


@pytest.mark.parametrize("asks_again_first", [False, True], ids=["after-drop", "before-drop"])
async def test_asking_for_the_same_track_again_keeps_its_source(asks_again_first: bool) -> None:
    """A reconnect for the same track (range request, resume, seek) needs its source."""
    track = _item("track", LIMITED)
    harness = _Harness(track)
    first, first_player = harness.start("track")
    await _stream_first_chunk(first_player)
    if asks_again_first:
        second, second_player = harness.start("track")
        await second_player.next_write()
        first_player.drop()
        await first
    else:
        first_player.drop()
        await first
        second, second_player = harness.start("track")
        await second_player.next_write()
    second_player.drop()
    await second
    await harness.settle()

    _buffer(track).clear.assert_not_awaited()


async def test_fetching_the_next_track_early_keeps_the_playing_tracks_source() -> None:
    """A gapless player asks for the next track while the playing one still streams."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming")
    harness = _Harness(playing, upcoming)
    stream, player = harness.start("playing")
    await _stream_first_chunk(player)
    prefetch, _ = harness.start("upcoming")
    await harness.details_waiting.wait()
    harness.release.assert_not_awaited()

    # the source delivered all of its audio before the response streamed its last chunk
    _buffer(playing).is_buffering = False
    player.deliver()
    await player.next_write()
    player.deliver()
    await stream
    harness.details_released.set()
    with pytest.raises(web.HTTPNotFound):
        await prefetch
    await harness.settle()

    # the finished track is released too, which leaves a source that delivered everything alone
    harness.release.assert_awaited_once_with(QUEUE_ID, "playing")
    _buffer(playing).clear.assert_not_awaited()


async def test_a_broken_off_early_fetch_keeps_its_source() -> None:
    """Only a request that came in after the dropped one shows the player moved on."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming", LIMITED)
    harness = _Harness(playing, upcoming)
    stream, player = harness.start("playing")
    await _stream_first_chunk(player)
    prefetch, early_player = harness.start("upcoming")
    await _stream_first_chunk(early_player)

    early_player.drop()
    await prefetch
    await harness.settle()

    _buffer(upcoming).clear.assert_not_awaited()
    player.drop()
    await stream
    await harness.settle()
    harness.release.assert_not_awaited()


async def test_a_source_without_a_stream_limit_is_left_alone() -> None:
    """A provider without a stream limit has no slot to hand over."""
    dropped, upcoming = _item("dropped", UNLIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    await _stream_first_chunk(player)
    player.drop()
    await stream

    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]
    await harness.settle()

    harness.release.assert_awaited_once_with(QUEUE_ID, "dropped")
    _buffer(dropped).clear.assert_not_awaited()


async def test_a_head_probe_for_another_track_releases_nothing() -> None:
    """A probe is not a request for audio, so it does not show the player moved on."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    stream, player = harness.start("dropped")
    await _stream_first_chunk(player)
    # a probe that is still open when the playing track drops
    probe, _ = harness.start("upcoming", method="HEAD")
    await harness.details_waiting.wait()
    player.drop()
    await stream
    harness.details_released.set()
    with pytest.raises(web.HTTPNotFound):
        await probe

    # and one that arrives after the drop
    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming", method="HEAD")[0]
    await harness.settle()

    harness.release.assert_not_awaited()


async def test_a_session_music_assistant_moved_on_from_releases_nothing() -> None:
    """Music Assistant hands over the sources of its own skips and seeks itself."""
    playing, upcoming = _item("playing", LIMITED), _item("upcoming")
    harness = _Harness(playing, upcoming)
    stream, player = harness.start("playing")
    await _stream_first_chunk(player)
    pending, _ = harness.start("upcoming")
    await harness.details_waiting.wait()

    harness.queue_data.session_id = "sess2"
    # the superseded response is aborted under the player
    player.drop()
    await stream
    harness.details_released.set()
    with pytest.raises(web.HTTPNotFound):
        await pending
    await harness.settle()

    harness.release.assert_not_awaited()


async def test_what_ended_before_music_assistant_moved_on_releases_nothing() -> None:
    """The queue loader hands over the sources of the session it replaces itself."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    await player.next_write()
    player.drop()
    await stream

    harness.queue_data.session_id = "sess2"
    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming", session_id="sess2")[0]
    await harness.settle()

    harness.release.assert_not_awaited()


async def test_a_hung_up_track_hands_its_slot_to_the_next_request() -> None:
    """A request that has not noticed its player left yet holds the slot for nothing."""
    dropped, upcoming = _item("dropped", LIMITED), _item("upcoming")
    harness = _Harness(dropped, upcoming)
    harness.details_released.set()
    stream, player = harness.start("dropped")
    # the player hangs up while the first chunk is still on its way to it
    await player.next_write()
    player.close()

    with pytest.raises(web.HTTPNotFound):
        await harness.start("upcoming")[0]

    # freed before the requested track resolves its own audio
    assert harness.calls == ["release:dropped", "details:upcoming"]
    player.drop()
    await stream
    await harness.settle()
    _buffer(dropped).clear.assert_awaited_once()


async def test_a_track_asked_for_again_during_an_earlier_release_keeps_its_source() -> None:
    """Each release waits for its source to stop, and the player can ask for a track meanwhile."""
    first, second, upcoming = _item("first", LIMITED), _item("second", LIMITED), _item("upcoming")
    harness = _Harness(first, second, upcoming)
    harness.details_released.set()
    await _end_two_requests_unnoticed(harness)
    started, gate = _hold_clears(first, second)
    request, _ = harness.start("upcoming")
    await asyncio.wait_for(started.wait(), 1)
    released = harness.calls[-1].removeprefix("release:")
    kept = "second" if released == "first" else "first"

    again, again_player = harness.start(kept)
    await again_player.next_write()
    gate.set()
    with pytest.raises(web.HTTPNotFound):
        await request

    assert f"release:{kept}" not in harness.calls
    _buffer(first if kept == "first" else second).clear.assert_not_awaited()
    assert kept in harness.ctrl._queue_stream_requests._ended_item_streams[QUEUE_ID][1]
    again_player.drop()
    await again
    await harness.settle()


async def test_a_session_music_assistant_moves_on_during_a_release_stops_the_releases() -> None:
    """The queue loader owns the sources once Music Assistant starts a new session."""
    first, second, upcoming = _item("first", LIMITED), _item("second", LIMITED), _item("upcoming")
    harness = _Harness(first, second, upcoming)
    harness.details_released.set()
    await _end_two_requests_unnoticed(harness)
    started, gate = _hold_clears(first, second)
    request, _ = harness.start("upcoming")
    await asyncio.wait_for(started.wait(), 1)

    harness.queue_data.session_id = "sess2"
    gate.set()
    with pytest.raises(web.HTTPNotFound):
        await request
    await harness.settle()

    assert len([call for call in harness.calls if call.startswith("release:")]) == 1
