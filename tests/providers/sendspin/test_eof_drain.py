"""
Tests for waiting until every player has handed the audio to its output at a natural end of stream.

stream/end clears what a player still holds. A player hands each chunk to its output early
by its output delay, so with mixed delays the player with the smallest delay is the last to
finish.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from aiosendspin.clock import ManualClock
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.audio_transformers import TransformerPool
from aiosendspin.server.push_stream import MAIN_CHANNEL, PushStream
from aiosendspin.server.roles import AudioChunk, AudioRequirements
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.providers.sendspin.playback import (
    _PRODUCER_BUFFER_LIMIT_US,
    SendspinPlaybackSession,
    _HistoryChunk,
)

SAMPLE_RATE = 48000
SLICE_FRAMES = 4800
SLICE_US = 100_000
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=SAMPLE_RATE, bit_depth=16, channels=2
)
SENDSPIN_FORMAT = SendspinAudioFormat(sample_rate=SAMPLE_RATE, bit_depth=16, channels=2)


class _PlayerRole:
    """A player role that records the chunks it is sent."""

    role_family = "player"

    def __init__(self, output_delay_us: int) -> None:
        self.output_delay_us = output_delay_us
        self.received: list[AudioChunk] = []
        self._requirements = AudioRequirements(
            sample_rate=SAMPLE_RATE,
            bit_depth=16,
            channels=2,
            transformer=None,
            channel_id=MAIN_CHANNEL,
            frame_duration_us=25_000,
        )

    def get_audio_requirements(self) -> AudioRequirements:
        return self._requirements

    def replay_from_pcm_cache(self) -> bool:
        return False

    def get_output_delay_us(self) -> int:
        return self.output_delay_us

    def get_required_lead_time_us(self) -> int:
        return 500_000

    def get_min_buffer_us(self) -> int:
        return 0

    def get_join_delay_s(self) -> float:
        return 0.0

    def on_stream_start(self) -> None:
        return

    def on_audio_chunk(self, chunk: AudioChunk) -> None:
        self.received.append(chunk)

    def on_stream_end(self) -> None:
        return

    def on_stream_clear(self) -> None:
        return

    def supports_timestamped_clear(self) -> bool:
        return True

    def audio_still_due_us(self, now_us: int) -> int:
        """Return how much audio the player has not yet handed to its output."""
        handed_over_until_us = now_us + self.output_delay_us
        return sum(
            min(chunk.duration_us, chunk.timestamp_us + chunk.duration_us - handed_over_until_us)
            for chunk in self.received
            if chunk.timestamp_us + chunk.duration_us > handed_over_until_us
        )


class _Client:
    def __init__(self, role: _PlayerRole) -> None:
        self.client_id = f"player-{id(role)}"
        self.is_connected = True
        self.has_warm_reattached_roles = False
        self.has_warm_disconnected_roles = False
        self.available = True
        self.active_roles = [role]
        self.connection = MagicMock()

    def awaits_role_state(self, _role_family: str) -> bool:
        return False

    def awaits_playback(self, _role: _PlayerRole) -> bool:
        return False


class _Group:
    group_name = "group"

    def __init__(self, clients: list[_Client]) -> None:
        self.clients = clients
        self.transformer_pool = TransformerPool()
        self.has_active_stream = False

    def group_role(self, _family: str) -> None:
        return None

    def get_channel_for_player(self, _player_id: str) -> object:
        return MAIN_CHANNEL


@asynccontextmanager
async def _session(
    clock: ManualClock, output_delays_ms: tuple[int, ...]
) -> AsyncIterator[tuple[SendspinPlaybackSession, PushStream, list[_PlayerRole]]]:
    """Yield a session on a real push stream that sends to players with these output delays."""
    roles = [_PlayerRole(delay_ms * 1000) for delay_ms in output_delays_ms]
    group = _Group([_Client(role) for role in roles])
    push_stream = PushStream(loop=asyncio.get_running_loop(), clock=clock, group=group)  # type: ignore[arg-type]
    player = MagicMock()
    player.api.group = group
    session = SendspinPlaybackSession(player)
    session._push_stream = push_stream
    try:
        yield session, push_stream, roles
    finally:
        push_stream.stop()


async def _commit(
    session: SendspinPlaybackSession, push_stream: PushStream, slices: int, *, paced: bool
) -> int:
    """Commit and flush the audio as the producer does, and return where it ends."""
    for index in range(slices):
        push_stream.prepare_audio(bytes([index % 255 + 1]) * (SLICE_FRAMES * 4), SENDSPIN_FORMAT)
        start_us = await push_stream.commit_audio()
        session._history.append(_HistoryChunk(start_us, SLICE_US, b"", 0, PCM_FORMAT))
        if paced:
            await push_stream.sleep_to_limit_buffer(_PRODUCER_BUFFER_LIMIT_US)
    await push_stream.flush_audio()
    return session._history[-1].start_time_us + SLICE_US


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """Return a manual clock that asyncio.sleep advances instead of waiting."""
    manual_clock = ManualClock(now_us_value=1_000_000)
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        manual_clock.advance_us(round(seconds * 1_000_000))
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return manual_clock


@pytest.mark.parametrize("output_delays_ms", [(0, 750), (750, 0), (750, 750)])
async def test_drain_ends_once_no_player_holds_audio(
    clock: ManualClock, output_delays_ms: tuple[int, int]
) -> None:
    """No player still holds audio when the wait ends, and the wait ends no later than that."""
    async with _session(clock, output_delays_ms) as (session, push_stream, roles):
        end_us = await _commit(session, push_stream, 10, paced=False)

        await session._wait_for_buffer_drain()

        assert [role.audio_still_due_us(clock.now_us()) for role in roles] == [0, 0]
        assert clock.now_us() == end_us - min(output_delays_ms) * 1000


async def test_drain_of_a_fully_buffered_stream_lets_every_player_finish(
    clock: ManualClock,
) -> None:
    """A stream that filled the producer buffer still plays out on the player with no delay."""
    async with _session(clock, (0, 750)) as (session, push_stream, roles):
        await _commit(session, push_stream, 400, paced=True)

        await session._wait_for_buffer_drain()

        assert [role.audio_still_due_us(clock.now_us()) for role in roles] == [0, 0]


async def test_drain_stops_when_cancelled() -> None:
    """New playback interrupts the wait at once."""
    async with _session(ManualClock(), (0, 750)) as (session, push_stream, _roles):
        await _commit(session, push_stream, 10, paced=False)
        drain = asyncio.create_task(session._wait_for_buffer_drain())
        await asyncio.sleep(0)

        drain.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(drain, timeout=0.1)
