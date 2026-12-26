"""Tests for playing a live source on AirPlay members, with and without play times of its own."""

from __future__ import annotations

import asyncio
import contextlib
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, MediaType, PlaybackState
from music_assistant_models.errors import AudioError, PlayerCommandFailed
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.helpers.live_timing import LiveTiming
from music_assistant.helpers.timeline_clock import TimelineClock
from music_assistant.models.media_capabilities import AudioSourceMixin, AudioSourceRefusedError
from music_assistant.models.player import PlayerMedia
from music_assistant.providers.airplay.constants import (
    AIRPLAY_COLD_GROUP_START_LEAD_MS,
    AIRPLAY_FEED_START_TIMEOUT,
    AIRPLAY_GROUP_START_LEAD_MS,
    AIRPLAY_LIVE_LEAD_BUFFERED_MS,
    AIRPLAY_LIVE_LEAD_MS,
    AIRPLAY_LIVE_MEMBER_WRITE_GRACE,
    AIRPLAY_LIVE_MIN_RESERVE_MS,
    AIRPLAY_LIVE_SOLO_LEAD_MS,
    AIRPLAY_MEMBER_WRITE_GRACE,
    AIRPLAY_START_LEAD_MS,
    ClockReadiness,
    StreamingProtocol,
)
from music_assistant.providers.airplay.helpers import cli_clock_time
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.stream_session import AirPlayStreamSession
from tests.common import virtual_loop_clock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

_RATE = 44_100
_CHUNK = 882  # the 20 ms pieces a live source is read in
_FRAME_SIZE = 8
_PCM = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=_RATE, bit_depth=32, channels=2)
# how far ahead of its play time an iPhone's audio reaches the server
_LEAD = 1.5
# frames the resampler blurs at an edge between silence and audio
_EDGE = 200


class _Member:
    """An AirPlay member that plays what it is fed from the instant it was started at."""

    session: AirPlayStreamSession

    def __init__(self, name: str, clock_ready_in: float) -> None:
        # what was fed since each flush, and the instant its first sample is heard
        self.takes: list[bytearray] = []
        self.starts: list[int] = []
        # how much later than asked it can play, for each of its next starts
        self.start_delays_ms: list[int] = []
        # seconds its receiver takes to accept each of its next starts
        self.start_takes: list[float] = []
        self.write_gate: Callable[[], Any] | None = None
        player = self.player = MagicMock(
            protocol_id=name,
            protocol=StreamingProtocol.RAOP,
            sync_offset_ms=0,
            playback_state=PlaybackState.PLAYING,
            renders_audio=True,
            owner=None,
            synced_to=None,
            speakers=[],
            _lock=asyncio.Lock(),
        )
        player.resync_live_source = partial(AirPlayPlayer.resync_live_source, player)
        stream = player.stream = MagicMock(
            running=True,
            connected=True,
            accepts_audio=True,
            start_pending=False,
            buffered_route=False,
            queue_depth_ms=0,
            warm_lead_ms=0,
            flushed_head_unix_ms=0,
            cumulative_shift_seconds=0.0,
        )
        stream.wait_for_connection = AsyncMock()
        stream.wait_audio_present = AsyncMock(return_value=True)
        stream.flush = AsyncMock(return_value=True)
        stream.stop = AsyncMock()
        stream.start = AsyncMock(side_effect=self._start)

        async def _clock_ready(**_kwargs: Any) -> tuple[ClockReadiness, int]:
            return ClockReadiness.PROJECTED, round(
                (session_now(self.session) + clock_ready_in) * 1000
            )

        stream.wait_clock_ready = AsyncMock(side_effect=_clock_ready)

    def join(self, session: AirPlayStreamSession) -> None:
        """Make the member play for a session."""
        self.session = self.player.stream.session = self.player.session = session
        self.player._stop_locked = AsyncMock(side_effect=session.stop)

    def open(self) -> None:
        """Give the member an ffmpeg that is fed from here on."""
        take = bytearray()
        self.takes.append(take)

        async def _write(chunk: bytes) -> None:
            if self.write_gate is not None:
                await self.write_gate()
            take.extend(chunk)

        ffmpeg = MagicMock(closed=False, write=_write, write_eof=AsyncMock(), kill=AsyncMock())
        ffmpeg.wait_with_timeout = AsyncMock()
        self.session._player_ffmpeg[self.player.protocol_id] = ffmpeg

    def heard(self, take: int = -1) -> tuple[np.ndarray, np.ndarray]:
        """Return the number of each frame of the source that plays, and when it is heard."""
        number, level = _frames(self.takes[take])
        times = self.starts[take] / 1000 + np.arange(len(level)) / _RATE
        audible = level > 0.5
        return number[audible] / level[audible], times[audible]

    async def _start(self, start_unix_ms: int, _position_ms: int, **_kwargs: Any) -> int:
        if self.start_takes:
            await asyncio.sleep(self.start_takes.pop(0))
        if len(self.starts) == len(self.takes):
            # a new start loses what was sent already, which is what is due within 3 seconds
            if self.starts.pop() / 1000 < session_now(self.session) + 3:
                self.takes[-1].clear()
        if self.start_delays_ms:
            start_unix_ms += self.start_delays_ms.pop(0)
        # sooner than this after the command its binary can't start
        start_unix_ms = max(start_unix_ms, round((session_now(self.session) + 0.25) * 1000))
        self.starts.append(start_unix_ms)
        return start_unix_ms


class _Sender:
    """A live source that hands over its audio a while before it wants it heard."""

    def __init__(self, session: AirPlayStreamSession, *, ppm: float = 0) -> None:
        self.session = session
        self.timing = LiveTiming(_RATE)
        self.ppm = ppm
        # the first frame of each part, and when it was to be heard
        self.asked: dict[int, float] = {}
        self._next_frame = 0

    async def play(self, seconds: float, *, lead: float = _LEAD) -> AsyncIterator[bytes]:
        """
        Yield audio, the first of it to be heard ``lead`` from now.

        The left channel numbers the frames, the right one is the level both are on.
        """
        # each stream of a source has a timing of its own
        timing = self.timing
        first, due = self._next_frame, session_now(self.session) + lead
        self.asked[first] = due
        for index in range(round(seconds * _RATE / _CHUNK)):
            start = index * _CHUNK
            play_at = due + start * (1 + self.ppm * 1e-6) / _RATE
            if (wait := play_at - lead - session_now(self.session)) > 0:
                await asyncio.sleep(wait)
            clock = self.session.mass.timeline_clock
            timing.add_audio(_CHUNK, round(play_at * 1e9) - clock.unix_offset_ns)
            frames = np.ones((_CHUNK, 2), np.float32)
            frames[:, 0] = np.arange(first + start, first + start + _CHUNK)
            self._next_frame = first + start + _CHUNK
            yield frames.tobytes()

    def lateness_ms(self, frames: np.ndarray, times: np.ndarray, part: int = 0) -> np.ndarray:
        """
        Return how much later than asked the audio of one part is heard.

        :param frames: The numbers of the frames that are heard.
        :param times: The instants they are heard.
        :param part: Which of the parts that were played.
        """
        first, due = list(self.asked.items())[part]
        last = [*self.asked, self._next_frame][part + 1]
        inside = (frames >= first + _EDGE) & (frames < last - _EDGE)
        asked = due + (frames[inside] - first) * (1 + self.ppm * 1e-6) / _RATE
        return (times[inside] - asked) * 1000


class _LineIn:
    """A live source without play times, which hands over its audio as it comes in."""

    def __init__(self, session: AirPlayStreamSession, *, ppm: float = 0) -> None:
        self.session = session
        self.piece = _CHUNK / _RATE * (1 + ppm * 1e-6)
        # when each piece of 20 ms was handed over, and when the next one comes in
        self.handed_over: list[float] = []
        self.next_at = 0.0

    async def play(self, seconds: float) -> AsyncIterator[bytes]:
        """Yield audio from now or from where it left off, its frames numbered as `_Sender` does."""
        self.next_at = self.next_at or session_now(self.session)
        for _ in range(round(seconds * _RATE / _CHUNK)):
            if (wait := self.next_at - session_now(self.session)) > 0:
                await asyncio.sleep(wait)
            self.next_at += self.piece
            frames = np.ones((_CHUNK, 2), np.float32)
            first = len(self.handed_over) * _CHUNK
            frames[:, 0] = np.arange(first, first + _CHUNK)
            self.handed_over.append(session_now(self.session))
            yield frames.tobytes()

    async def silence(self, seconds: float) -> AsyncIterator[bytes]:
        """Yield the silence the server inserts for a source that is quiet."""
        for _ in range(round(seconds / 0.1)):
            await asyncio.sleep(0.1)
            yield bytes(_RATE // 10 * _FRAME_SIZE)
        self.next_at = 0.0

    def delay_ms(self, frames: np.ndarray, times: np.ndarray) -> np.ndarray:
        """
        Return how long after it came in each frame is heard, without those at an edge.

        :param frames: The numbers of the frames that are heard.
        :param times: The instants they are heard.
        """
        inside = (frames >= _EDGE) & (frames < len(self.handed_over) * _CHUNK - _EDGE)
        piece, frame = np.divmod(frames[inside], _CHUNK)
        came_in = np.array(self.handed_over)[piece.astype(int)] + frame / _RATE
        delays: np.ndarray = (times[inside] - came_in) * 1000
        return delays


def _frames(pcm: bytes | bytearray) -> tuple[np.ndarray, np.ndarray]:
    """Return the two channels of PCM audio."""
    left, right = np.frombuffer(bytes(pcm), np.float32).reshape(-1, 2).T.astype(np.float64)
    return left, right


def session_now(session: AirPlayStreamSession) -> float:
    """Return the current time on the timeline of the session."""
    return cli_clock_time(session.mass.timeline_clock)


@pytest.fixture(autouse=True)
async def stall_loop(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[float], None]]:
    """
    Let the time of the loop, and of the timeline with it, pass without waiting for it.

    Yields a function that stalls the loop for the given seconds, as a blocking call does.
    """
    with virtual_loop_clock() as advance:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(
            "music_assistant.helpers.timeline_clock.raw_clock_ns", lambda: round(loop.time() * 1e9)
        )
        yield advance


def _make_group(
    *clock_ready_in: float, media_type: MediaType = MediaType.AUDIO_SOURCE, timed: bool = True
) -> tuple[AirPlayStreamSession, list[_Member], _Sender]:
    """
    Create a session that is about to play a live source.

    :param clock_ready_in: Of each member, how long its receiver needs until its clock is usable.
    :param media_type: What the session plays.
    :param timed: Whether the provider of the source gives play times.
    """
    prov = MagicMock()
    prov.mass.timeline_clock = TimelineClock()
    prov.mass.create_task = lambda coro, **_kwargs: asyncio.ensure_future(coro)
    media = PlayerMedia(uri="live", media_type=media_type, source_id="player")
    members = [_Member(f"m{i}", ready) for i, ready in enumerate(clock_ready_in)]
    session = AirPlayStreamSession(prov, [member.player for member in members], _PCM, media)
    for member in members:
        member.join(session)
    sender = _Sender(session)
    provider = MagicMock(spec=AudioSourceMixin, gives_play_times=timed)
    provider.get_audio_source_timing.side_effect = lambda _details: sender.timing
    prov.mass.get_provider.return_value = provider

    async def _open(player: Any, *_args: Any) -> None:
        next(member for member in members if member.player is player).open()

    session._start_client = _open  # type: ignore[assignment,method-assign]
    session._start_player_ffmpeg = _open  # type: ignore[assignment,method-assign]
    return session, members, sender


@contextlib.asynccontextmanager
async def _playing(
    session: AirPlayStreamSession, source: AsyncGenerator[bytes]
) -> AsyncIterator[asyncio.Task[None]]:
    """Start the session on a source, and stop feeding it at the end."""
    await session.start(source)
    feed = session._audio_source_task
    assert feed is not None
    try:
        yield feed
    finally:
        feed.cancel()
        await asyncio.gather(feed, return_exceptions=True)


async def _then_quiet(*parts: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
    """Yield the parts, and nothing more after that."""
    for part in parts:
        async for chunk in part:
            yield chunk
    await asyncio.Event().wait()


@pytest.fixture
def write_leads(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Return how far ahead of what is heard the members were fed, at each write."""
    leads: list[float] = []
    write = AirPlayStreamSession._write_chunk_to_all_players

    async def _write(self: AirPlayStreamSession, chunk: bytes) -> bool:
        if self.timeline_started.is_set() and self.seconds_streamed:
            leads.append(self.fed_until - session_now(self))
        return await write(self, chunk)

    monkeypatch.setattr(AirPlayStreamSession, "_write_chunk_to_all_players", _write)
    return leads


@pytest.mark.parametrize("clock_ready_in", [(0.0,), (0.75,), (0.2, 0.75)])
async def test_a_live_source_is_heard_at_its_play_times(clock_ready_in: tuple[float, ...]) -> None:
    """All members play the source at the times it asks, from the first audio on."""
    session, members, sender = _make_group(*clock_ready_in)

    async with _playing(session, _then_quiet(sender.play(5))):
        await asyncio.sleep(7)

    for member in members:
        frames, times = member.heard()
        assert times[0] == pytest.approx(sender.asked[0], abs=0.0005)
        assert len(frames) == pytest.approx(5 * _RATE, abs=_CHUNK)
        assert np.abs(sender.lateness_ms(frames, times)).max() < 0.2


async def test_only_what_is_due_before_the_members_can_play_is_lost() -> None:
    """A source that is due before the start of the timeline is joined at its play time."""
    session, (member,), sender = _make_group(0.75)

    async with _playing(session, _then_quiet(sender.play(5, lead=1.0))):
        await asyncio.sleep(6)

    frames, times = member.heard()
    # the 0.75 s its clock takes, the lead on that and the silence it is started on
    assert frames[_EDGE] / _RATE == pytest.approx(0.75 + 0.5 + 0.1 - 1.0, abs=0.01)
    assert np.abs(sender.lateness_ms(frames, times)).max() < 0.2


async def test_a_member_that_can_only_start_later_leaves_the_group_on_time() -> None:
    """All members start again on silence of their own, none of them early by what it took."""
    session, members, sender = _make_group(0.0, 0.0)
    members[1].start_delays_ms = [500]

    async with _playing(session, _then_quiet(sender.play(5))):
        await asyncio.sleep(7)

    for member in members:
        frames, times = member.heard()
        assert len(frames) == pytest.approx(5 * _RATE, abs=_CHUNK)
        assert np.abs(sender.lateness_ms(frames, times)).max() < 0.2


async def test_a_group_that_never_agrees_on_a_start_is_not_left_silent() -> None:
    """Every flush of the members is followed by a start."""
    session, members, sender = _make_group(0.0, 0.0)
    members[1].start_delays_ms = [500] * 10

    async with _playing(session, _then_quiet(sender.play(5))):
        await asyncio.sleep(7)

    for member in members:
        assert len(member.starts) == len(member.takes)


async def test_the_timeline_runs_on_silence_while_the_source_is_quiet(
    write_leads: list[float],
) -> None:
    """The members never run dry before, between and after the audio of the source."""
    session, (member,), sender = _make_group(0.0)

    async def _source() -> AsyncGenerator[bytes]:
        await asyncio.sleep(3)
        async for chunk in sender.play(2):
            yield chunk
        # the server inserts silence into a source that is quiet, which has no play time
        for _ in range(100):
            await asyncio.sleep(0.02)
            sender.timing.add_silence(2 * _RATE, _CHUNK)
            yield bytes(_CHUNK * _FRAME_SIZE)
        await asyncio.sleep(2)
        async for chunk in sender.play(2):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(20)

    assert min(write_leads) > AIRPLAY_START_LEAD_MS / 1000
    for part in range(2):
        late = sender.lateness_ms(*member.heard(), part)
        assert len(late) == pytest.approx(2 * _RATE, abs=_CHUNK)
        assert np.abs(late).max() < 0.2


async def test_a_flush_of_the_source_is_heard_at_once(write_leads: list[float]) -> None:
    """What the source takes back is dropped, and what it plays next is on time again."""
    session, (member,), sender = _make_group(0.0)
    skipped_at = 0.0

    async def _source() -> AsyncGenerator[bytes]:
        nonlocal skipped_at
        async for chunk in sender.play(3):
            yield chunk
        skipped_at = session_now(session)
        sender.timing.new_epoch()
        async for chunk in sender.play(3):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(9)

    member.player.stream.flush.assert_awaited_once()
    assert len(member.takes) == 2
    frames, times = member.heard()
    assert frames[_EDGE] > list(sender.asked)[1]
    assert member.starts[-1] / 1000 == pytest.approx(
        skipped_at + AIRPLAY_START_LEAD_MS / 1000, abs=0.05
    )
    assert np.abs(sender.lateness_ms(frames, times, 1)).max() < 0.2
    assert min(write_leads) > 0.05


async def _flushing_source(sender: _Sender) -> AsyncGenerator[bytes]:
    """Yield audio, and take it back for other audio after 3 seconds."""
    async for chunk in sender.play(3):
        yield chunk
    sender.timing.new_epoch()
    async for chunk in sender.play(3):
        yield chunk
    await asyncio.Event().wait()


async def test_a_flush_a_member_does_not_confirm_stops_the_player() -> None:
    """The members are silent then, so the player does not go on as if it plays."""
    session, (first, second), sender = _make_group(0.0, 0.0)
    second.player.stream.flush.return_value = False

    async with _playing(session, _flushing_source(sender)) as feed:
        await asyncio.sleep(5)
        assert feed.done()

    first.player._stop_locked.assert_awaited_once()
    assert not session.sync_clients


async def test_a_flush_waits_for_a_change_of_the_group() -> None:
    """A member that joins maps its audio on a timeline that is not being restarted."""
    session, (follower, leader), sender = _make_group(0.0, 0.0)
    follower.player.synced_to = leader.player.protocol_id

    async with _playing(session, _flushing_source(sender)):
        async with leader.player._lock:
            await asyncio.sleep(4)
            leader.player.stream.flush.assert_not_awaited()
        await asyncio.sleep(5)

    for member in (follower, leader):
        member.player.stream.flush.assert_awaited_once()
        assert np.abs(sender.lateness_ms(*member.heard(), 1)).max() < 0.2


async def test_a_source_that_takes_over_a_playing_session_is_on_time_as_well() -> None:
    """A warm start places nothing on the timeline of the source before it."""
    session, (member,), sender = _make_group(0.0)

    async with _playing(session, _then_quiet(sender.play(20))):
        await asyncio.sleep(5)
        sender.timing = LiveTiming(_RATE)
        assert await session.replace(_then_quiet(sender.play(3)), session.media)
        assert session._audio_source_task is not None
        await asyncio.sleep(5)
        session._audio_source_task.cancel()
        await asyncio.gather(session._audio_source_task, return_exceptions=True)

    late = sender.lateness_ms(*member.heard(), 1)
    assert len(late) == pytest.approx(3 * _RATE, abs=_CHUNK)
    assert np.abs(late).max() < 0.2


async def test_a_flush_with_nothing_left_to_hear_leaves_the_members_alone() -> None:
    """A pause flushes the members once, though its sender flushes a second time."""
    session, (member,), sender = _make_group(0.0)

    async def _source() -> AsyncGenerator[bytes]:
        async for chunk in sender.play(3):
            yield chunk
        for quiet_for in (0.5, 2):
            sender.timing.new_epoch()
            await asyncio.sleep(quiet_for)
        async for chunk in sender.play(1):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(12)

    member.player.stream.flush.assert_awaited_once()
    assert np.abs(sender.lateness_ms(*member.heard(), 1)).max() < 0.2


@pytest.mark.parametrize("ppm", [-100, 100])
async def test_drift_of_the_senders_clock_is_followed_without_cuts(ppm: float) -> None:
    """A source on a slightly different clock stays on time, in one piece."""
    session, (member,), sender = _make_group(0.0)
    sender.ppm = ppm

    async with _playing(session, _then_quiet(sender.play(120))):
        await asyncio.sleep(123)

    frames, times = member.heard()
    late = sender.lateness_ms(frames, times)
    assert np.abs(late).max() < 3
    # the clock error alone makes 12 ms in this time
    assert np.abs(late[-20 * _RATE : -_CHUNK]).max() < 1
    # nothing is left out, played twice or preceded by silence; the smallest break is 20 ms, and
    # the numbers of the frames get too large for exact steps
    assert np.abs(np.diff(frames[_EDGE:-_EDGE]) - 1).max() < 100
    assert np.diff(times).max() < 1.5 / _RATE


async def test_a_member_that_ran_dry_gets_back_to_the_play_times() -> None:
    """The delay of a starved timeline is taken back out, not kept."""
    session, (member,), sender = _make_group(0.0)

    async with _playing(session, _then_quiet(sender.play(4))):
        await asyncio.sleep(1)
        fed = len(member.takes[0]) // _FRAME_SIZE
        member.player.stream.cumulative_shift_seconds = 0.12
        await asyncio.sleep(6)

    frames, times = member.heard()
    late = sender.lateness_ms(frames, times + 0.12)
    # up to the audio it had already
    assert np.abs(late[fed:]).max() < 0.2


@pytest.mark.parametrize(
    ("buffered", "sync_offset_ms", "lead_ms"),
    [
        (False, 0, AIRPLAY_LIVE_LEAD_MS),
        (True, 0, AIRPLAY_LIVE_LEAD_BUFFERED_MS),
        (False, -500, AIRPLAY_LIVE_LEAD_MS + 500),
        (True, -500, AIRPLAY_LIVE_LEAD_BUFFERED_MS + 500),
        (False, 500, AIRPLAY_LIVE_LEAD_MS),
    ],
)
async def test_silence_is_fed_as_far_ahead_as_the_members_need(
    buffered: bool, sync_offset_ms: int, lead_ms: int
) -> None:
    """A quiet source is kept going by the lead of the member that needs the most."""
    session, members, _sender = _make_group(0.0, 0.0)
    members[1].player.stream.buffered_route = buffered
    members[1].player.sync_offset_ms = sync_offset_ms

    async with _playing(session, _then_quiet()):
        for _ in range(20):
            await asyncio.sleep(0.103)
            ahead_ms = (session.fed_until - session_now(session)) * 1000
            assert lead_ms - 1 <= ahead_ms <= lead_ms + 51


@pytest.mark.parametrize("buffered", [False, True])
async def test_a_member_that_plays_earlier_starts_with_the_group(buffered: bool) -> None:
    """A sync adjustment leaves its member the time it needs to start."""
    session, members, sender = _make_group(0.0, 0.0)
    for member in members:
        member.player.stream.buffered_route = buffered
        # a buffered route is first started far ahead, until every receiver accepts it
        member.start_takes = [2.0] if buffered else []
    members[1].player.sync_offset_ms = -500

    async with _playing(session, _then_quiet(sender.play(5))):
        await asyncio.sleep(7)

    for member in members:
        member.player.stream.flush.assert_not_awaited()
    assert members[0].starts[-1] - members[1].starts[-1] == 500
    assert np.abs(sender.lateness_ms(*members[0].heard())).max() < 0.2


async def test_a_source_that_comes_too_late_for_a_member_plays_later_on_all() -> None:
    """The group is late by what the member lacks, and misses nothing for it."""
    session, members, sender = _make_group(0.0, 0.0)
    members[1].player.stream.buffered_route = True
    members[1].player.sync_offset_ms = -500
    sender.timing.max_lead = 1.0

    async with _playing(session, _then_quiet(sender.play(5, lead=1.0))):
        await asyncio.sleep(7)

    late_ms = AIRPLAY_LIVE_LEAD_BUFFERED_MS + 500 + 250 - 1000
    for member, ahead_ms in zip(members, (0, 500), strict=True):
        frames, times = member.heard()
        late = sender.lateness_ms(frames, times)
        assert len(late) > 4 * _RATE
        assert np.abs(late - late_ms + ahead_ms).max() < 0.2


async def test_a_refusal_after_the_silence_ends_the_start() -> None:
    """A source that refuses the members ends the start, though they were fed already."""
    session, (member,), _sender = _make_group(0.0)
    refusal = AudioSourceRefusedError("No AirPlay client is streaming to this receiver")

    async def _source() -> AsyncGenerator[bytes]:
        await asyncio.sleep(0)
        if refusal:
            raise refusal
        yield b""

    with pytest.raises(AudioSourceRefusedError) as raised:
        await session.start(_source())

    assert raised.value is refusal
    member.player.stream.stop.assert_awaited_once_with(force=True)
    assert not session.sync_clients


async def test_a_source_that_ends_ends_the_stream() -> None:
    """The members play out and are told so, also when the source had nothing to give."""
    session, (member,), sender = _make_group(0.0)
    ffmpeg = None

    async def _source() -> AsyncGenerator[bytes]:
        nonlocal ffmpeg
        ffmpeg = session._player_ffmpeg[member.player.protocol_id]
        async for chunk in sender.play(0):
            yield chunk

    member.player.stream.write_audio_eof = AsyncMock()
    await session.start(_source())
    assert session._audio_source_task is not None
    await session._audio_source_task

    assert ffmpeg is not None
    ffmpeg.write_eof.assert_awaited_once()  # type: ignore[attr-defined]
    member.player.stream.write_audio_eof.assert_awaited_once()


@pytest.mark.parametrize(
    ("media_type", "timed"),
    [
        pytest.param(media_type, timed, id=f"{media_type.value}-{timed}")
        for media_type in (
            MediaType.TRACK,
            MediaType.FLOW_STREAM,
            MediaType.RADIO,
            MediaType.AUDIOBOOK,
            MediaType.PODCAST_EPISODE,
        )
        for timed in (False, True)
    ],
)
async def test_anything_else_plays_as_it_arrives(media_type: MediaType, timed: bool) -> None:
    """
    Only a live source starts on silence and has its audio placed.

    Any other audio is what the members are started on, on the leads of a queue, and reaches
    them byte for byte.
    """
    session, members, sender = _make_group(0.0, 0.3, media_type=media_type, timed=timed)
    first_audio_in = 0.7
    began = session_now(session)

    async def _source() -> AsyncGenerator[bytes]:
        await asyncio.sleep(first_audio_in)
        async for chunk in sender.play(3):
            yield chunk
        # nothing fills up a source that is quiet
        await asyncio.sleep(1)
        async for chunk in sender.play(1):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(8)
        # a seek or resume starts on the audio of its source as well
        await session.replace(sender_again := _source(), session.media)
        await asyncio.sleep(1)
        assert session._audio_source_task is not None
        session._audio_source_task.cancel()
        await asyncio.gather(session._audio_source_task, return_exceptions=True)
        await sender_again.aclose()

    assert session._write_grace == AIRPLAY_MEMBER_WRITE_GRACE
    for member in members:
        member.player.stream.move_position.assert_not_called()
        assert member.starts[0] / 1000 - began == pytest.approx(
            first_audio_in + AIRPLAY_COLD_GROUP_START_LEAD_MS / 1000, abs=0.01
        )
        assert np.array_equal(_frames(member.takes[0])[0], np.arange(4 * _RATE))
        assert _frames(member.takes[1])[0][0] == 4 * _RATE


async def test_a_cold_group_starts_as_soon_as_the_clocks_of_its_members_allow() -> None:
    """A live source does not wait out the long lead of a cold group."""
    session, members, sender = _make_group(0.0, 0.75)
    began = session_now(session)

    async with _playing(session, _then_quiet(sender.play(1))):
        await asyncio.sleep(1)

    for member in members:
        assert member.starts[0] / 1000 - began == pytest.approx(
            0.75 + AIRPLAY_GROUP_START_LEAD_MS / 1000, abs=0.01
        )


async def test_a_member_that_stops_taking_a_live_source_does_not_silence_the_others(
    write_leads: list[float],
) -> None:
    """It is taken out before the audio the others were given has been heard."""
    session, (first, stuck), sender = _make_group(0.0, 0.0)

    async with _playing(session, _then_quiet(sender.play(6))):
        await asyncio.sleep(2)
        stuck.write_gate = asyncio.Event().wait
        held_since = session_now(session)
        async with asyncio.timeout(5):
            while stuck.player in session.sync_clients:
                await asyncio.sleep(0.01)
        # the next piece of audio comes up to 20 ms later, and the wait is counted in 50 ms steps
        held_for = session_now(session) - held_since
        assert AIRPLAY_LIVE_MEMBER_WRITE_GRACE <= held_for < AIRPLAY_LIVE_MEMBER_WRITE_GRACE + 0.1
        await asyncio.sleep(6)

    stuck.player.stream.handle_stream_loss.assert_called_once_with(rejoin=True)
    frames, times = first.heard()
    assert np.diff(times).max() < 1.5 / _RATE
    assert np.abs(sender.lateness_ms(frames, times)).max() < 0.2
    assert min(write_leads) > 0.4


@pytest.mark.parametrize(
    ("members", "buffered", "depths_ms", "lead_ms"),
    [
        pytest.param(1, False, [0], AIRPLAY_LIVE_SOLO_LEAD_MS, id="one_member"),
        pytest.param(2, False, [0, 0], AIRPLAY_LIVE_LEAD_MS, id="group"),
        pytest.param(1, True, [0], AIRPLAY_LIVE_LEAD_BUFFERED_MS, id="one_buffered_member"),
        pytest.param(2, True, [0, 0], AIRPLAY_LIVE_LEAD_BUFFERED_MS, id="group_with_a_buffered"),
        # a depth that is set counts when it is the largest, the automatic one (0) never does
        pytest.param(2, False, [0, 1500], 1500, id="deeper_buffer"),
        pytest.param(1, True, [500], AIRPLAY_LIVE_LEAD_BUFFERED_MS, id="buffer_under_the_lead"),
    ],
)
async def test_a_source_without_play_times_is_heard_a_fixed_time_later(
    members: int, buffered: bool, depths_ms: list[int], lead_ms: int
) -> None:
    """It is opened once the members play, and all of it is heard after the same short time."""
    session, group, _ = _make_group(*[0.3] * members, timed=False)
    group[-1].player.stream.buffered_route = buffered
    for member, depth in zip(group, depths_ms, strict=True):
        member.player.stream.queue_depth_ms = depth
    line = _LineIn(session)
    began = session_now(session)

    async with _playing(session, _then_quiet(line.play(5))):
        await asyncio.sleep(8)

    for member in group:
        frames, times = member.heard()
        # the 0.3 s its clock takes, the lead on that and the silence it is started on
        assert times[0] - began == pytest.approx(max(0.3 + 0.5 + 0.1, lead_ms / 1000), abs=0.01)
        assert len(frames) == pytest.approx(5 * _RATE, abs=_CHUNK)
        assert line.delay_ms(frames, times) == pytest.approx(lead_ms, abs=1)


@pytest.mark.parametrize(
    ("depth_ms", "lead_ms"), [(0, AIRPLAY_LIVE_LEAD_MS), (1500, 1500)], ids=["automatic", "deeper"]
)
async def test_a_member_that_plays_earlier_has_the_same_reserve(
    depth_ms: int, lead_ms: int
) -> None:
    """The lead counts from when each member itself plays, which a sync adjustment moves."""
    session, (first, second), _ = _make_group(0.0, 0.0, timed=False)
    second.player.sync_offset_ms = -300
    second.player.stream.queue_depth_ms = depth_ms
    line = _LineIn(session)

    async with _playing(session, _then_quiet(line.play(5))):
        await asyncio.sleep(9)

    assert line.delay_ms(*second.heard()) == pytest.approx(lead_ms, abs=1)
    assert line.delay_ms(*first.heard()) == pytest.approx(lead_ms + 300, abs=1)


async def test_audio_that_is_late_within_the_reserve_is_heard_without_a_break() -> None:
    """A source that catches up after a short stall leaves no silence and no extra delay."""
    session, (member,), _ = _make_group(0.0, timed=False)
    line = _LineIn(session)

    async def _source() -> AsyncGenerator[bytes]:
        async for chunk in line.play(3):
            yield chunk
        await asyncio.sleep(0.14)
        async for chunk in line.play(3):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(9)

    frames, times = member.heard()
    assert len(frames) == pytest.approx(6 * _RATE, abs=_CHUNK)
    assert np.diff(times).max() < 1.5 / _RATE
    assert line.delay_ms(frames, times)[-1] == pytest.approx(AIRPLAY_LIVE_SOLO_LEAD_MS, abs=1)


@pytest.mark.parametrize("earlier_ms", [0, 300])
@pytest.mark.parametrize(("lost", "silent"), [(0.1, 0), (0.2, 0.2), (2.0, 2.0)])
async def test_a_source_that_lost_audio_gets_its_reserve_back(
    lost: float, silent: float, earlier_ms: int, write_leads: list[float]
) -> None:
    """Silence brings the delay back as soon as the reserve is too small, and once."""
    session, (member,), _ = _make_group(0.0, timed=False)
    member.player.sync_offset_ms = -earlier_ms
    line = _LineIn(session)

    async def _source() -> AsyncGenerator[bytes]:
        async for chunk in line.play(3):
            yield chunk
        line.next_at += lost
        async for chunk in line.play(3):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(12)

    frames, times = member.heard()
    assert len(frames) == pytest.approx(6 * _RATE, abs=2 * _EDGE)
    assert np.diff(times).max() == pytest.approx(silent, abs=0.005)
    delay = line.delay_ms(frames, times)[-1]
    kept = AIRPLAY_LIVE_SOLO_LEAD_MS - (0 if silent else lost * 1000)
    assert delay == pytest.approx(kept, abs=2)
    assert min(write_leads) * 1000 > AIRPLAY_LIVE_MIN_RESERVE_MS + earlier_ms - 60


async def test_audio_that_comes_after_a_stall_of_the_loop_is_heard_whole(
    stall_loop: Callable[[float], None],
) -> None:
    """No silence was fed meanwhile, so the audio itself has to wait for its reserve."""
    session, (member,), _ = _make_group(0.0, timed=False)
    line = _LineIn(session)

    async def _source() -> AsyncGenerator[bytes]:
        async for chunk in line.play(3):
            yield chunk
        stall_loop(1)
        line.next_at = session_now(session)
        async for chunk in line.play(3):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(9)

    frames, times = member.heard()
    assert len(frames) == pytest.approx(6 * _RATE, abs=2 * _EDGE)
    off = np.abs(line.delay_ms(frames, times) - AIRPLAY_LIVE_SOLO_LEAD_MS) > 1
    # only the few frames that the resampler held back during the stall
    assert np.count_nonzero(off) < 2 * _EDGE


async def test_silence_is_left_out_while_the_delay_is_over_the_lead() -> None:
    """What the server inserted does not add to the delay, and no audio is lost for it."""
    session, (member,), _ = _make_group(0.0, timed=False)
    line = _LineIn(session)

    async def _source() -> AsyncGenerator[bytes]:
        async for chunk in line.play(3):
            yield chunk
        # audio that is held up for longer than the reserve
        await asyncio.sleep(0.5)
        async for chunk in line.play(3):
            yield chunk
        async for chunk in line.silence(2):
            yield chunk
        async for chunk in line.play(3):
            yield chunk
        await asyncio.Event().wait()

    async with _playing(session, _source()):
        await asyncio.sleep(15)

    frames, times = member.heard()
    assert len(frames) == pytest.approx(9 * _RATE, abs=2 * _EDGE)
    delay = line.delay_ms(frames, times)
    assert delay[5 * _RATE] > AIRPLAY_LIVE_SOLO_LEAD_MS + 400
    # as far as the blocks ffmpeg reads in allow
    assert AIRPLAY_LIVE_SOLO_LEAD_MS - 1 < delay[-1] < AIRPLAY_LIVE_SOLO_LEAD_MS + 101


@pytest.mark.parametrize("ppm", [-150, 150])
async def test_the_delay_stays_the_same_when_the_clock_of_the_source_is_off(ppm: float) -> None:
    """Neither a slow nor a fast source changes the delay, or causes a break."""
    session, (member,), _ = _make_group(0.0, timed=False)
    line = _LineIn(session, ppm=ppm)

    async with _playing(session, _then_quiet(line.play(300))):
        await asyncio.sleep(303)

    frames, times = member.heard()
    off = line.delay_ms(frames, times)[:-_CHUNK] - AIRPLAY_LIVE_SOLO_LEAD_MS
    # the clock error alone makes 45 ms in this time
    assert np.abs(off).max() < 11
    assert np.diff(times).max() < 1.5 / _RATE


async def test_the_reserve_is_kept_for_the_audio_that_comes_in_latest(
    write_leads: list[float],
) -> None:
    """A source with jitter gets that much more delay, and not less reserve."""
    session, _, _ = _make_group(0.0, timed=False)
    line = _LineIn(session)

    async def _source() -> AsyncGenerator[bytes]:
        while True:
            async for chunk in line.play(1.9):
                yield chunk
            await asyncio.sleep(0.06)

    async with _playing(session, _source()):
        await asyncio.sleep(300)

    late = write_leads[len(write_leads) // 2 :]
    assert min(late) * 1000 == pytest.approx(AIRPLAY_LIVE_SOLO_LEAD_MS, abs=10)


async def test_a_seek_of_the_source_is_heard_without_a_break() -> None:
    """The audio plays on with the same delay, at the new position."""
    session, members, _ = _make_group(0.0, 0.0, timed=False)
    line = _LineIn(session)

    async with _playing(session, _then_quiet(line.play(6))):
        await asyncio.sleep(3)
        await session.resync_live(120_000)
        fed = session.seconds_streamed
        await asyncio.sleep(6)

    for member in members:
        member.player.stream.flush.assert_not_awaited()
        frames, times = member.heard()
        assert len(frames) == pytest.approx(6 * _RATE, abs=_CHUNK)
        assert np.diff(times).max() < 1.5 / _RATE
        assert line.delay_ms(frames, times) == pytest.approx(AIRPLAY_LIVE_LEAD_MS, abs=1)
        # the audio that is fed next is the first at the new position
        member.player.stream.move_position.assert_called_once()
        moved = member.player.stream.move_position.call_args.args[0]
        assert moved == pytest.approx(120 - fed, abs=0.001)
    # which is what a member that joins later counts from
    assert session.media.elapsed_time == pytest.approx(120 - fed, abs=0.001)


@pytest.mark.parametrize(
    ("buffered", "depth_ms", "lead_ms", "silent"),
    [
        (True, 0, AIRPLAY_LIVE_LEAD_BUFFERED_MS, 0.2),
        (False, 1500, 1500, 1.0),
        # not worth a break
        (False, 500, AIRPLAY_LIVE_LEAD_MS, 0),
    ],
)
async def test_the_delay_follows_the_members_of_the_moment(
    buffered: bool, depth_ms: int, lead_ms: int, silent: float
) -> None:
    """A member that needs more is given it when it joins."""
    session, (first, second, joiner), _ = _make_group(0.0, 0.0, 0.0, timed=False)
    session.sync_clients.remove(joiner.player)
    joiner.player.stream.buffered_route = buffered
    joiner.player.stream.queue_depth_ms = depth_ms
    line = _LineIn(session)

    async with _playing(session, _then_quiet(line.play(6))):
        await asyncio.sleep(3)
        joiner.open()
        session.sync_clients.append(joiner.player)
        await asyncio.sleep(6)

    for member in (first, second):
        frames, times = member.heard()
        assert len(frames) == pytest.approx(6 * _RATE, abs=_CHUNK)
        assert np.diff(times).max() == pytest.approx(silent, abs=0.005)
        assert line.delay_ms(frames, times)[-1] == pytest.approx(lead_ms, abs=1)


@pytest.mark.parametrize(
    ("answers_after", "failure", "raised"),
    [
        (1, AudioSourceRefusedError("Not the active device"), AudioSourceRefusedError),
        (1, AudioError("Failed to acquire the source"), PlayerCommandFailed),
        (1, None, PlayerCommandFailed),
        (AIRPLAY_FEED_START_TIMEOUT + 5, None, PlayerCommandFailed),
    ],
)
async def test_a_source_that_does_not_play_fails_the_start(
    answers_after: float, failure: Exception | None, raised: type[Exception]
) -> None:
    """It is only opened once the members play, and the start waits for its answer."""
    session, (member,), _ = _make_group(0.0, timed=False)
    member.player.stream.write_audio_eof = AsyncMock()

    async def _source() -> AsyncGenerator[bytes]:
        await asyncio.sleep(answers_after)
        if failure:
            raise failure
        for chunk in list[bytes]():
            yield chunk

    with pytest.raises(raised):
        await session.start(_source())

    member.player.stream.stop.assert_awaited_once_with(force=True)
    assert not session.sync_clients


async def test_a_source_that_takes_over_from_queue_music_has_the_short_delay() -> None:
    """A warm start plays a live source as its cold start does."""
    session, (member,), sender = _make_group(0.0, media_type=MediaType.TRACK, timed=False)
    line = _LineIn(session)
    live = PlayerMedia(uri="live", media_type=MediaType.AUDIO_SOURCE, source_id="player")

    async with _playing(session, _then_quiet(sender.play(20, lead=0))):
        await asyncio.sleep(3)
        assert await session.replace(_then_quiet(line.play(3)), live)
        assert session._audio_source_task is not None
        await asyncio.sleep(5)
        session._audio_source_task.cancel()
        await asyncio.gather(session._audio_source_task, return_exceptions=True)

    frames, times = member.heard()
    assert len(frames) == pytest.approx(3 * _RATE, abs=_CHUNK)
    assert line.delay_ms(frames, times) == pytest.approx(AIRPLAY_LIVE_SOLO_LEAD_MS, abs=1)


@pytest.mark.parametrize("cancelled_while", ["music_ends", "flushing", "timeline_runs"])
async def test_a_warm_start_that_is_cancelled_does_not_open_the_source(
    cancelled_while: str,
) -> None:
    """A source that was paused while it started is not made to play again."""
    session, (member,), sender = _make_group(0.0, media_type=MediaType.TRACK, timed=False)
    line = _LineIn(session)
    live = PlayerMedia(uri="live", media_type=MediaType.AUDIO_SOURCE, source_id="player")
    reached = asyncio.Event()

    async def _music() -> AsyncGenerator[bytes]:
        try:
            async for chunk in sender.play(20, lead=0):
                yield chunk
        finally:
            if cancelled_while == "music_ends":
                reached.set()
                await asyncio.sleep(1)

    async def _flush() -> bool:
        if cancelled_while == "flushing":
            reached.set()
            await asyncio.sleep(1)
        return True

    member.player.stream.flush.side_effect = _flush

    async with _playing(session, _music()):
        await asyncio.sleep(3)
        start = asyncio.create_task(session.replace(_then_quiet(line.play(3)), live))
        if cancelled_while == "timeline_runs":
            while session._live_feed is None or not session.timeline_started.is_set():
                await asyncio.sleep(0.01)
        else:
            await reached.wait()
        assert not line.handed_over
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        await asyncio.sleep(5)

    assert not line.handed_over
    assert not session.sync_clients
    member.player.stream.stop.assert_awaited_once_with(force=True)


async def test_a_skip_that_is_cancelled_by_the_next_one_keeps_the_session() -> None:
    """The next track of a quick series of skips starts warm as well."""
    session, (member,), sender = _make_group(0.0, media_type=MediaType.TRACK, timed=False)
    track = PlayerMedia(uri="track", media_type=MediaType.TRACK, source_id="player")

    async with _playing(session, _then_quiet(sender.play(20, lead=0))):
        await asyncio.sleep(3)
        member.start_takes = [1]
        skip = asyncio.create_task(session.replace(_then_quiet(sender.play(5, lead=0)), track))
        await asyncio.sleep(0.5)
        skip.cancel()
        with pytest.raises(asyncio.CancelledError):
            await skip

        assert await session.replace(_then_quiet(sender.play(5, lead=0)), track)
        assert session._audio_source_task is not None
        session._audio_source_task.cancel()
        await asyncio.gather(session._audio_source_task, return_exceptions=True)

    member.player.stream.stop.assert_not_awaited()
