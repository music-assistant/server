"""The place a queue keeps while a room correction session plays test signals on its player."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature
from music_assistant_models.media_items import Audiobook, AudioFormat, ProviderMapping
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.player import PlayerMedia
from tests.common import MockProtocol, MockProvider, attach_mock
from tests.controllers.room_correction.common import (
    PLAYER_ID,
    FakeCapture,
    FakeEngine,
    measure_step,
    patch_session,
    skip_waits,
    start_session,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from music_assistant_models.player_queue import PlayerQueue

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player

BOOK = "book"
PLACE = 1000
BOOK_SECONDS = 36000
SIGNAL_SECONDS = 12


class _Speaker(MockProtocol):
    """A speaker that plays what it is given at once, and keeps what that was."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the speaker."""
        super().__init__(*args, **kwargs)
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.PAUSE,
            PlayerFeature.VOLUME_SET,
        }
        self._attr_volume_level = 30
        self.played: list[PlayerMedia] = []
        # a speaker that is late to report a stop, for a test to report it
        self.late_to_stop = False
        self.stop_sent = asyncio.Event()

    async def play_media(self, media: PlayerMedia) -> None:
        """Play the media from its start."""
        self.played.append(media)
        self.report(PlaybackState.PLAYING, media)

    async def stop(self) -> None:
        """Stop, and name no media anymore."""
        self.stop_sent.set()
        if self.late_to_stop:
            return
        self.report(PlaybackState.IDLE, None)

    async def volume_set(self, volume_level: int) -> None:
        """Take the volume."""
        self._attr_volume_level = volume_level
        self.update_state()

    def report(
        self, state: PlaybackState, media: PlayerMedia | None, position: float = 0.0
    ) -> None:
        """Report a playback state and the position in the media."""
        self._attr_playback_state = state
        self._attr_current_media = media
        self._attr_elapsed_time = position
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()


class _Capture(FakeCapture):
    """A microphone that records while the player plays on."""

    def __init__(self, play_on: Callable[[], None]) -> None:
        """
        Initialize the double.

        :param play_on: Lets the player play on for the length of a signal, polled in between.
        """
        super().__init__()
        self._play_on = play_on
        # no time passes in the next recording
        self.quiet = False
        # what else happens during a recording of a signal
        self.meanwhile: Callable[[], Awaitable[None]] | None = None

    async def record(self, start: float, end: float) -> Any:
        """Record silence while the player plays on."""
        if self.quiet:
            self.quiet = False
        else:
            self._play_on()
        if self.meanwhile is not None:
            await self.meanwhile()
        return await super().record(start, end)


class _Setup(NamedTuple):
    """A speaker whose queue holds an audiobook after another item."""

    player: Player
    speaker: _Speaker
    queue: PlayerQueue
    # the book as the speaker plays it
    book: PlayerMedia
    capture: _Capture
    # the seconds of each play the library was told of
    recorded: list[int]
    # the seconds of each report to the provider that streams the book
    reported: list[int]
    # lets so many seconds pass
    let_pass: Callable[[float], None]


@pytest.fixture(params=[False, True], ids=["track by track", "flow"])
async def setup(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> _Setup:
    """Return a speaker that plays an audiobook from its queue, `PLACE` seconds into it."""
    skip_waits(monkeypatch)
    mass.room_correction.engine = FakeEngine()
    player, speaker = attach_mock(
        MockProvider("sonos", mass=mass),  # type: ignore[arg-type]
        "speaker",
        player_id=PLAYER_ID,
        protocol_class=_Speaker,
    )
    assert isinstance(speaker, _Speaker)
    queues = mass.player_queues
    queues.ensure_queue_id(PLAYER_ID)
    await queues.on_player_register(player)
    queue_id = queues.queue_id_for(PLAYER_ID)
    data = queues._queue_data[queue_id]
    data.items = [_item(queue_id, "intro"), _item(queue_id, BOOK)]
    data.served_item_ids = {BOOK: None}
    queue = data.queue
    queue.items = 2
    queue.current_index, queue.current_item = 1, data.items[1]
    queue.elapsed_time, queue.elapsed_time_last_updated = PLACE, time.time()
    queue.flow_mode = request.param

    offset = 0.0
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + offset)

    def _let_pass(seconds: float) -> None:
        nonlocal offset
        offset += seconds

    recorded: list[int] = []
    monkeypatch.setattr(
        mass.music,
        "mark_item_played",
        AsyncMock(side_effect=lambda _item, **kwargs: recorded.append(kwargs["seconds_played"])),
    )
    reported: list[int] = []
    monkeypatch.setattr(
        queues,
        "_report_to_streaming_provider",
        lambda _item, report, _state: reported.append(report.seconds_played),
    )

    def _play_on() -> None:
        for _ in range(2):
            _let_pass(SIGNAL_SECONDS / 2)
            queues.on_player_elapsed_time_corrected(player)
            queues.on_player_update(player, {})

    book = PlayerMedia(
        uri="http://server/book",
        media_type=MediaType.AUDIOBOOK,
        source_id=queue_id,
        queue_item_id=BOOK,
    )
    speaker.report(PlaybackState.PLAYING, book, PLACE)
    queues.on_player_update(player, {})
    assert (queue.state, int(queue.elapsed_time)) == (PlaybackState.PLAYING, PLACE)
    return _Setup(player, speaker, queue, book, _Capture(_play_on), recorded, reported, _let_pass)


@pytest.mark.parametrize("halt", ["pause", "stop"])
async def test_a_halted_queue_keeps_its_place_through_a_measurement(
    mass: MusicAssistant, setup: _Setup, halt: str
) -> None:
    """A book paused or stopped half an hour ago plays on from there after the measurement."""
    if halt == "pause":
        _pause(mass, setup)
    else:
        await mass.player_queues.stop(setup.queue.queue_id)
        mass.player_queues.on_player_update(setup.player, {})
        setup.let_pass(1800)

    await _measure(mass, setup)
    await mass.room_correction.cancel_session(next(iter(mass.room_correction.sessions)))

    await _assert_place_kept(mass, setup)


@pytest.mark.parametrize("end", ["idle", "shutdown"])
async def test_a_playing_queue_keeps_its_place_when_nothing_resumes_it(
    mass: MusicAssistant, setup: _Setup, end: str
) -> None:
    """A book that played stays stopped where it was, as the session or the server ends."""
    await _measure(mass, setup)

    if end == "idle":
        await mass.room_correction._idle_close(next(iter(mass.room_correction.sessions)))
    else:
        await mass.room_correction.close()

    await _assert_place_kept(mass, setup)


async def test_a_player_that_is_late_to_stop_does_not_move_its_queue(
    mass: MusicAssistant, setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue is held until the player stopped the test signal, also past the wait for it."""
    patch_session(monkeypatch, "PLAYER_STOP_TIMEOUT_SECONDS", 0.01)
    _pause(mass, setup)
    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)
    setup.speaker.late_to_stop = True

    for _ in range(3):
        await measure_step(session)
        mass.player_queues.on_player_update(setup.player, {})
    setup.speaker.report(PlaybackState.IDLE, None)
    await mass.room_correction.cancel_session(session.session_id)

    await _assert_place_kept(mass, setup)


async def test_music_that_stops_late_before_the_signal_keeps_its_place(
    mass: MusicAssistant, setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop reported while the player takes the test volume does not let the queue follow."""
    patch_session(monkeypatch, "PLAYER_STOP_TIMEOUT_SECONDS", 0.01)
    session = await start_session(mass.room_correction, setup.capture, volume=35)
    set_volume = setup.speaker.volume_set

    async def _set_volume_slowly(volume_level: int) -> None:
        # the music, which the player went on with until here, stops now
        setup.speaker.report(PlaybackState.IDLE, None)
        setup.speaker.late_to_stop = False
        await asyncio.sleep(0.02)
        await set_volume(volume_level)

    monkeypatch.setattr(setup.speaker, "volume_set", _set_volume_slowly)
    setup.speaker.late_to_stop = True
    # the player still counts as playing the book for the quiet check ahead of the signal
    setup.capture.quiet = True
    await measure_step(session)
    await mass.room_correction._idle_close(session.session_id)

    await _assert_place_kept(mass, setup)


async def test_a_cancel_during_the_last_stop_does_not_move_the_queue(
    mass: MusicAssistant, setup: _Setup
) -> None:
    """A cancel while the player still has to report its stop leaves the queue held until then."""
    _pause(mass, setup)
    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)
    setup.speaker.late_to_stop = True

    async def _wait_for_stop() -> None:
        setup.speaker.stop_sent.clear()

    setup.capture.meanwhile = _wait_for_stop
    session.measure()
    async with asyncio.timeout(2):
        while not setup.speaker.played:
            await asyncio.sleep(0.01)
        await setup.speaker.stop_sent.wait()
    cancelling = asyncio.create_task(mass.room_correction.cancel_session(session.session_id))
    await asyncio.sleep(0.05)
    mass.player_queues.on_player_update(setup.player, {})
    state = setup.queue.state
    setup.speaker.report(PlaybackState.IDLE, None)
    await cancelling

    assert state is not PlaybackState.PLAYING
    await _assert_place_kept(mass, setup)


async def test_a_queue_started_during_a_signal_follows_its_player(
    mass: MusicAssistant, setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A book the user plays on during a test signal shows as playing and keeps its progress."""
    queues = mass.player_queues

    async def _load(item: QueueItem, *_args: Any, seek_position: int = 0, **_kwargs: Any) -> None:
        assert item.streamdetails is not None
        item.streamdetails.seek_position = seek_position

    monkeypatch.setattr(queues, "_load_item", _load)
    _pause(mass, setup)
    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)
    states: list[PlaybackState] = []

    async def _play_book() -> None:
        await queues.play(setup.queue.queue_id)
        setup.let_pass(40)
        queues.on_player_update(setup.player, {})
        states.append(setup.queue.state)

    setup.capture.meanwhile = _play_book
    await measure_step(session)

    assert states == [PlaybackState.PLAYING]
    assert setup.queue.resume_pos >= PLACE + 40


@pytest.mark.parametrize("ending", ["refused", "late stop", "no stop"])
async def test_a_queue_follows_its_player_again_after_a_signal(
    mass: MusicAssistant, setup: _Setup, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """The queue follows its player once the signal stopped, or at the end of the session."""
    patch_session(monkeypatch, "PLAYER_STOP_TIMEOUT_SECONDS", 0.01)
    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)
    setup.speaker.late_to_stop = True
    if ending == "refused":
        monkeypatch.setattr(setup.speaker, "play_media", AsyncMock(side_effect=RuntimeError("no")))
    await measure_step(session)
    if ending == "late stop":
        setup.speaker.report(PlaybackState.IDLE, None)
        # the session hears of it a moment later
        await asyncio.sleep(0.01)
    elif ending == "no stop":
        await mass.room_correction._idle_close(session.session_id)

    setup.speaker.report(PlaybackState.PLAYING, None)
    mass.player_queues.on_player_update(setup.player, {})

    assert setup.queue.state is PlaybackState.PLAYING


async def test_a_queue_is_no_longer_held_once_an_app_took_the_player(
    mass: MusicAssistant, setup: _Setup
) -> None:
    """The queue shows as inactive when an app plays on the player instead of the signal."""
    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)

    async def _start_app() -> None:
        setup.speaker._attr_active_source = "spotify"
        media = PlayerMedia(uri="spotify:track:1", media_type=MediaType.TRACK)
        setup.speaker.report(PlaybackState.PLAYING, media)
        await asyncio.sleep(0.01)

    setup.capture.meanwhile = _start_app
    await measure_step(session)
    mass.player_queues.on_player_update(setup.player, {})

    assert not setup.queue.active


async def test_a_queue_played_again_between_two_steps_keeps_its_new_place(
    mass: MusicAssistant, setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A book the next step stops right before its signal keeps where that stop found it."""

    async def _stop_soon() -> None:
        # as a real device, which reports a stop after it took the command
        asyncio.get_running_loop().call_later(0.02, setup.speaker.report, PlaybackState.IDLE, None)

    session = await start_session(mass.room_correction, setup.capture)
    await measure_step(session)
    monkeypatch.setattr(setup.speaker, "stop", _stop_soon)
    setup.recorded.clear()
    setup.queue.resume_pos = 0
    setup.speaker.report(PlaybackState.PLAYING, setup.book, PLACE)
    mass.player_queues.on_player_update(setup.player, {})
    # the session takes it as music someone else started, which the next step may stop
    async with asyncio.timeout(2):
        while not session._playback_taken:
            await asyncio.sleep(0.01)

    await measure_step(session)
    await mass.room_correction._idle_close(session.session_id)

    await _assert_place_kept(mass, setup)


def _item(queue_id: str, name: str) -> QueueItem:
    """Return an audiobook as a queue item, which plays from its start."""
    mapping = ProviderMapping(item_id=name, provider_domain="books", provider_instance="books")
    return QueueItem(
        queue_id=queue_id,
        queue_item_id=name,
        name=name,
        duration=BOOK_SECONDS,
        media_item=Audiobook(
            item_id=name,
            provider="books",
            name=name,
            duration=BOOK_SECONDS,
            provider_mappings={mapping},
        ),
        streamdetails=StreamDetails(
            provider="books",
            item_id=name,
            audio_format=AudioFormat(),
            media_type=MediaType.AUDIOBOOK,
            duration=BOOK_SECONDS,
        ),
    )


def _pause(mass: MusicAssistant, setup: _Setup) -> None:
    """Pause the book, half an hour ago."""
    setup.queue.resume_pos = PLACE
    setup.speaker.report(PlaybackState.PAUSED, setup.book, PLACE)
    mass.player_queues.on_player_update(setup.player, {})
    setup.let_pass(1800)


async def _measure(mass: MusicAssistant, setup: _Setup) -> None:
    """Play the test signals up to the first spot."""
    session = await start_session(mass.room_correction, setup.capture)
    for _ in range(3):
        await measure_step(session)
    assert setup.speaker.played


async def _assert_place_kept(mass: MusicAssistant, setup: _Setup) -> None:
    """Check that the book did not play, kept its place and would play on from it."""
    queues = mass.player_queues
    queues.on_player_update(setup.player, {})
    queue = setup.queue
    assert {media.media_type for media in setup.speaker.played} == {MediaType.FLOW_STREAM}
    assert queue.state is PlaybackState.IDLE
    assert (queue.current_index, int(queue.elapsed_time), queue.resume_pos) == (1, PLACE, PLACE)
    # one at most, for the stop of the book itself
    assert setup.recorded in ([], [PLACE])
    assert set(setup.reported) <= {PLACE}
    resumed = AsyncMock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(queues, "play_index", resumed)
        await queues.resume(queue.queue_id, False)
    resumed.assert_awaited_once_with(queue.queue_id, BOOK, PLACE, False)
