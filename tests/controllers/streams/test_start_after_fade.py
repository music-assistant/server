"""
Tests for where the next track starts once a player that fetches ahead has it with its fade.

The fade into a track moves the position its stream counts from. A player that seeks in the track
it plays gets that track encoded again, after which the queue loads the next track again, while
the player keeps the stream it fetched of it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode, PlaybackState, RepeatMode
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams import hls_stream
from tests.common import bare_queue_controller
from tests.controllers.streams.route_rig import (
    BASE_URL,
    FLAC_16,
    HEADER_SIZE,
    JOIN_SECONDS,
    PCM_16,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    TRIMMED,
    WAV_16,
    WINDOW,
    CrossfadeQueueRig,
    ManualMonotonicTime,
    answered_body,
    make_seeded_tone,
    passthrough_encoding,
    serve_flac_as_hls,
)
from tests.controllers.streams.test_hls_route import _fetch, _release

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.player_queues.helpers import CompareState
    from music_assistant.models.player import Player

pytestmark = pytest.mark.usefixtures("ffmpeg_version_checked")

# where a track starts that a fade leads into: the part of it that the track before it plays
START = WINDOW - TRIMMED


class FadingQueue:
    """A queue with crossfade and its real controllers, for a player that fetches ahead."""

    def __init__(self, item_ids: str, *, seconds: int, output_format: AudioFormat) -> None:
        """
        Initialize the queue, whose first track plays.

        :param item_ids: The queue item ids of its tracks, one character each.
        :param seconds: The length of each track.
        :param output_format: The format the player gets.
        """
        self.rig = rig = CrossfadeQueueRig(
            {item_id: make_seeded_tone(seconds, n, PCM_16) for n, item_id in enumerate(item_ids)},
            output_format=output_format,
            pcm_format=PCM_16,
        )
        self.seconds = seconds
        self.ctrl = bare_queue_controller()
        self.ctrl.mass = rig.mass
        self.ctrl.logger = MagicMock()
        self.items = rig.items
        self.queue = PlayerQueue(
            queue_id=QUEUE_ID,
            active=True,
            display_name="Queue",
            available=True,
            items=len(rig.items),
            state=PlaybackState.PLAYING,
            current_index=0,
            current_item=rig.items[item_ids[0]],
            repeat_mode=RepeatMode.OFF,
        )
        self.data = rig.queue_data = PlayerQueueData(
            queue=self.queue, items=list(rig.items.values()), session_id=SESSION_ID
        )
        self.ctrl._queue_data = {QUEUE_ID: self.data}
        self._preload: asyncio.Task[None] | None = None

        rig.ctrl._base_url = BASE_URL
        rig.ctrl._audio_analysis = rig.mass.streams.audio_analysis
        rig.ctrl._hls_streams, rig.ctrl._live_hls_streams = MagicMock(), MagicMock()
        rig.ctrl._hls_streams.start_after_fade.return_value = None
        rig.mass.streams = rig.ctrl
        rig.audio.get_stream_details = AsyncMock(side_effect=self._stream_details)  # type: ignore[method-assign]
        rig.player.resolve_output_protocol.return_value = rig.player
        rig.player.output_codec_for.return_value = output_format.content_type
        players = rig.mass.players
        players.get_playback_protocol.return_value = rig.player
        players.replaces_enqueued_media.return_value = False
        close_task = rig.mass.create_task.side_effect

        def _create_task(coro: Any, **kwargs: Any) -> Any:
            if kwargs.get("task_id") != f"preload_next_item_{QUEUE_ID}":
                return close_task(coro, **kwargs)
            if self._preload is not None:
                self._preload.cancel()
            self._preload = asyncio.ensure_future(coro)
            return self._preload

        rig.mass.create_task.side_effect = _create_task
        ctrl = cast("Any", self.ctrl)
        ctrl.release_unneeded_audio = MagicMock()
        ctrl.signal_update = MagicMock()
        ctrl._enqueue_next_item = MagicMock()
        ctrl._get_resume_position = AsyncMock(return_value=0)
        ctrl._repin_sleep_timer = MagicMock()
        queues = rig.mass.player_queues
        queues.get.return_value = self.queue
        queues.queue_data.return_value = self.data
        queues.queue_data_or_none.return_value = self.data
        for name in (
            "track_loaded_in_buffer",
            "load_next_queue_item",
            "fading_into",
            "keep_play_start",
            "current_play_start",
            "get_next_item",
        ):
            setattr(queues, name, getattr(self.ctrl, name))

    def start(self, item_id: str) -> float:
        """
        Return the position the queue has a track start at.

        :param item_id: The queue item id of the track.
        """
        streamdetails = self.items[item_id].streamdetails
        assert streamdetails is not None
        return streamdetails.seek_position

    async def fetch(self, item_id: str, from_second: float | None = None) -> bytes:
        """
        Let the player fetch a track, and return what it gets.

        :param item_id: The queue item id of the track.
        :param from_second: Where in the stream a part starts, None for all of it.
        """
        byte_range = None if from_second is None else f"bytes={self.rig.offset(from_second)}-"
        return (await self.rig.fetch(item_id, byte_range))[1]

    async def loaded(self) -> None:
        """Wait until the item after the one that plays is loaded."""
        # the one a track that was fetched ahead starts waits until that track plays, so it stays
        # behind here until the track that plays starts one of its own
        while self._preload is None or not self._preload.done():
            await asyncio.sleep(0.01)
        await self._preload
        self._preload = None

    def play(self, item_id: str, elapsed: float) -> float:
        """
        Let the player report how long it plays a track, and return the position shown.

        :param item_id: The queue item id of the track.
        :param elapsed: The time the player reports, counted from the start of the stream.
        """
        uri = f"{BASE_URL}/single/{self.data.session_id}/{QUEUE_ID}/{item_id}/{PLAYER_ID}.wav"
        protocol = SimpleNamespace(current_media=PlayerMedia(uri=uri))
        player = SimpleNamespace(
            resolve_output_protocol=lambda: protocol,
            corrected_elapsed_time=elapsed,
            fake_paused=False,
        )
        assert self.ctrl._update_current_index_from_player(self.queue, cast("Player", player))
        return self.queue.elapsed_time

    def heard(self, item_id: str, body: bytes, second: int) -> float:
        """
        Return the position in a track of the audio at a second of its stream.

        :param item_id: The queue item id of the track.
        :param body: The file of the track, from its first byte.
        :param second: The second of the stream, past the fade into the track.
        """
        size = PCM_16.pcm_sample_size
        start = HEADER_SIZE + second * size
        return self.rig.tracks[item_id].index(body[start : start + 4096]) / size

    async def _stream_details(
        self, queue_item: QueueItem, seek_position: int, **_kwargs: Any
    ) -> StreamDetails:
        assert queue_item.streamdetails is not None
        queue_item.streamdetails.seek_position = seek_position
        return queue_item.streamdetails


@pytest.fixture
def passthrough_encoder() -> Iterator[None]:
    """Hand the audio of a file to the player as it comes."""
    with passthrough_encoding([]):
        yield


async def _fading_queue(item_ids: str = "ab") -> FadingQueue:
    """
    Return a queue whose tracks reach the player as files.

    :param item_ids: The queue item ids of its tracks, one character each.
    """
    fading = FadingQueue(item_ids, seconds=JOIN_SECONDS, output_format=WAV_16)
    await fading.rig.decode()
    return fading


async def _fetched_ahead(item_ids: str = "ab") -> tuple[FadingQueue, bytes]:
    """
    Return a queue whose player has its second track, with the fade in front, and that file.

    :param item_ids: The queue item ids of its tracks, one character each.
    """
    fading = await _fading_queue(item_ids)
    await fading.fetch("a")
    await fading.loaded()
    file = await fading.fetch("b")
    assert fading.start("b") == pytest.approx(START)
    return fading, file


async def _seek(fading: FadingQueue, second: float) -> None:
    """
    Let the player seek in the first track, which has the queue load the second one again.

    :param fading: The queue.
    :param second: The position it seeks to.
    """
    await fading.fetch("a", second)
    await fading.loaded()


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("seeks", [(), (6,), (6, 3)], ids=["no-seek", "one-seek", "two-seeks"])
async def test_the_next_track_shows_the_position_that_is_heard(seeks: tuple[int, ...]) -> None:
    """The next track counts from the end of its fade, however often the player seeks before it."""
    fading, file = await _fetched_ahead()

    for second in seeks:
        await _seek(fading, second)

    assert fading.play("b", 1) == pytest.approx(START + 1)
    assert fading.heard("b", file, 1) == pytest.approx(START + 1)
    # the player still gets the stream it has
    assert await fading.fetch("b", 1) == file[fading.rig.offset(1) :]


@pytest.mark.parametrize("seeks", [(), (1,), (2, 1)], ids=["no-seek", "one-seek", "two-seeks"])
async def test_the_next_track_over_hls_shows_the_position_that_is_heard(
    seeks: tuple[int, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track that goes out in segments counts from the end of its fade as well."""
    clock = ManualMonotonicTime()
    monkeypatch.setattr(hls_stream, "time", clock)
    fading = FadingQueue("ab", seconds=60, output_format=FLAC_16)
    ctrl = fading.rig.ctrl
    await fading.rig.decode()
    serve_flac_as_hls(ctrl, fading.rig.player)

    async def _segment(item_id: str, index: int) -> None:
        await _fetch(ctrl, f"{index}.m4s", item_id=item_id)
        clock.now += 10

    playlist = answered_body(await _fetch(ctrl, "index.m3u8", item_id="a")).decode()
    for index in range(playlist.count(".m4s")):
        await _segment("a", index)
    await fading.loaded()
    await _fetch(ctrl, "index.m3u8", item_id="b")
    await _segment("b", 0)
    assert fading.start("b") == pytest.approx(START)

    for index in seeks:
        await _segment("a", index)
        await fading.loaded()

    assert fading.play("b", 1) == pytest.approx(START + 1)
    await _release(ctrl)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_seek_in_the_next_track_goes_to_the_position_that_was_asked() -> None:
    """The player counts from the start of its stream, so the fade comes off the position."""
    fading, _ = await _fetched_ahead()
    await _seek(fading, 6)
    fading.play("b", 1)
    protocol = MagicMock(seek=AsyncMock())

    await fading.ctrl._seek_in_file(fading.queue, protocol, 10)

    protocol.seek.assert_awaited_once_with(10 - int(START))


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_next_track_is_handed_over_again_at_the_length_that_is_left() -> None:
    """The media the player gets after the seek describes the stream it already has."""
    fading, _ = await _fetched_ahead()

    await _seek(fading, 6)

    fading.ctrl._enqueue_next_item.assert_called_with(QUEUE_ID, fading.items["b"])  # type: ignore[attr-defined]
    media = await fading.ctrl.player_media_from_queue_item(fading.items["b"])
    assert media.duration == JOIN_SECONDS
    assert media.stream_duration == pytest.approx(JOIN_SECONDS - START)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_queue_ends_after_its_last_track_was_faded_into() -> None:
    """A player that goes idle at the end of its stream played the last track to its end."""
    fading, _ = await _fetched_ahead()
    await _seek(fading, 6)

    fading.data.played_session_id = SESSION_ID
    fading.rig.mass.players.get_player.return_value.offline_by_power_control = False
    settle = fading.ctrl._settle_or_resume_delayed = MagicMock()  # type: ignore[method-assign]
    # the last report before the end of the stream the player has
    elapsed = fading.play("b", JOIN_SECONDS - START - 2)
    playing: CompareState = fading.ctrl._previous_compare_state(QUEUE_ID) | {
        "state": PlaybackState.PLAYING,
        "current_item_id": "b",
        "current_item": fading.items["b"],
        "last_playing_elapsed_time": int(elapsed),
    }
    fading.queue.state = PlaybackState.IDLE

    fading.ctrl._handle_end_of_queue(fading.queue, playing, playing | {"state": PlaybackState.IDLE})

    settle.assert_called_once()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_next_track_keeps_its_start_when_crossfade_is_switched_off() -> None:
    """The player has the next track with its fade, whatever the queue does from now on."""
    fading, file = await _fetched_ahead()
    fading.rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED

    await _seek(fading, 6)

    assert fading.play("b", 1) == pytest.approx(START + 1)
    assert await fading.fetch("b", 1) == file[fading.rig.offset(1) :]


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    "order", ["acb", "ac"], ids=["moved-behind-another-track", "removed-for-another-track"]
)
async def test_a_track_that_takes_the_place_of_the_next_one_starts_at_its_start(order: str) -> None:
    """The fade the player has leads into the track that left, not into the one that came."""
    fading, _ = await _fetched_ahead("abc")
    fading.data.items = [fading.items[item_id] for item_id in order]
    fading.queue.items = len(order)

    await _seek(fading, 6)

    fading.ctrl._enqueue_next_item.assert_called_with(QUEUE_ID, fading.items["c"])  # type: ignore[attr-defined]
    assert fading.play("c", 1) == 1


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_next_track_starts_at_its_start_in_a_new_session() -> None:
    """A next command plays the track from its start: what the player had of it is gone."""
    fading, _ = await _fetched_ahead("abc")
    fading.data.session_id = "sess2"

    # the same track follows the first one again
    await fading.ctrl.load_next_queue_item(QUEUE_ID, "a")

    assert fading.start("b") == 0


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("item_ids", ["ab", "abc"], ids=["two-tracks", "three-tracks"])
async def test_the_next_round_of_a_queue_fades_into_its_tracks_again(item_ids: str) -> None:
    """A track that comes around again is loaded from its start, for a fade of its own."""
    fading = await _fading_queue(item_ids)
    fading.queue.repeat_mode = RepeatMode.ALL
    for round_ in range(2):
        for item_id in item_ids:
            assert fading.start(item_id) == 0
            fading.play(item_id, 0)
            await fading.fetch(item_id)
            first_of_all = round_ == 0 and item_id == "a"
            assert fading.start(item_id) == pytest.approx(0 if first_of_all else START)
            await fading.loaded()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_queue_set_to_repeat_two_tracks_fades_into_the_second_again() -> None:
    """The file of the round before is still kept, but the next round gets a stream of its own."""
    fading, _ = await _fetched_ahead()
    fading.play("b", 1)
    await fading.loaded()
    fading.queue.repeat_mode = RepeatMode.ALL

    fading.play("a", 0)
    await fading.fetch("a")
    await fading.loaded()

    assert fading.start("b") == 0
    await fading.fetch("b")
    assert fading.start("b") == pytest.approx(START)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_that_repeats_itself_starts_its_next_play_at_its_start() -> None:
    """The fade into the first play of a track leads into no other play of it."""
    fading, _ = await _fetched_ahead()
    assert fading.play("b", 1) == pytest.approx(START + 1)
    fading.queue.repeat_mode = RepeatMode.ONE

    await fading.ctrl.load_next_queue_item(QUEUE_ID, "b")

    assert fading.start("b") == 0
    # the play that runs goes on from where its fade left it
    assert fading.play("b", 2) == pytest.approx(START + 2)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_in_a_stream_without_a_length_is_loaded_from_its_start() -> None:
    """A player that can not ask for parts gets a new stream of the track, from its start."""
    fading = await _fading_queue()
    fading.rig.player.playback_quirks = set()
    await fading.fetch("a")
    await fading.loaded()
    await fading.fetch("b")
    assert fading.start("b") == pytest.approx(START)

    await fading.ctrl.load_next_queue_item(QUEUE_ID, "a")

    assert fading.start("b") == 0
