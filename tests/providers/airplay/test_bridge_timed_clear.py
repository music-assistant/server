"""
Tests for a clear of Sendspin audio from a time on that reaches an AirPlay speaker.

A real Sendspin server and PushStream deliver the audio to a real bridge. Its CLI is a
stand-in that keeps what it is written and gives audio back as the binary does, so the
audio the speaker ends up with can be read sample by sample.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from aiosendspin.clock import ManualClock
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryServerPairingStore
from aiosendspin.server import SendspinServer
from aiosendspin.server.audio import AudioFormat

from music_assistant.providers.airplay.constants import (
    AIRPLAY_GROUP_START_LEAD_MS,
    AIRPLAY_PCM_FORMAT,
    ClockReadiness,
)
from music_assistant.providers.airplay.sendspin_bridge import (
    BRIDGE_COLD_START_LEAD_MS,
    BRIDGE_MIN_BUFFER_MS,
    BRIDGE_REPLACE_MARGIN_MS,
    MAX_DEVICE_BUFFER_SECONDS,
    SendspinAirPlayBridge,
)
from music_assistant.providers.sendspin.bridge_role import (
    BRIDGE_BIT_DEPTH,
    BRIDGE_CHANNELS,
    BRIDGE_SAMPLE_RATE,
)
from tests.common import use_real_create_task
from tests.providers.airplay.test_sendspin_bridge import (
    SENDSPIN_EPOCH_US,
    UNIX_NOW_S,
    _make_bridge,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from aiosendspin.server.push_stream import PushStream

BRIDGE_FORMAT = AudioFormat(
    sample_rate=BRIDGE_SAMPLE_RATE, bit_depth=BRIDGE_BIT_DEPTH, channels=BRIDGE_CHANNELS
)
BYTES_PER_FRAME = BRIDGE_CHANNELS * BRIDGE_BIT_DEPTH // 8
CHUNK_FRAMES = BRIDGE_SAMPLE_RATE // 10
CHUNK_US = 100_000


def _audio(first_frame: int, level: int) -> bytes:
    """
    Return a chunk of stereo audio whose samples tell their frame on the timeline.

    :param first_frame: The frame on the timeline the chunk starts at.
    :param level: Added to every sample, to tell the audio of one source from another's.
    """
    frames = (np.arange(first_frame, first_frame + CHUNK_FRAMES) % 10_000 + level).astype("<i2")
    return np.repeat(frames, BRIDGE_CHANNELS).tobytes()


class _Cli:
    """Stands in for the stream of a CLI process: keeps its audio and gives it back when asked."""

    def __init__(self) -> None:
        self.stream = stream = MagicMock()
        self.audio = bytearray()
        stream.audio_bytes_written = 0
        stream.delivery_lead_ms = 2250
        stream.cumulative_shift_seconds = 0.0
        stream.warm_lead_ms = 0
        stream.queue_depth_ms = 0
        stream.flushed_head_unix_ms = 0
        stream.audio_pending_ms = 0
        stream.running = True
        stream.connected = True
        stream.ended_cleanly = False
        stream.receiver_closed = False
        stream.pcm_format = AIRPLAY_PCM_FORMAT
        stream.connect = AsyncMock()
        stream.wait_for_connection = AsyncMock()
        stream.stop = AsyncMock()
        stream.wait_clock_ready = AsyncMock(return_value=(ClockReadiness.UNREPORTED, 0))
        stream.start = AsyncMock(side_effect=lambda start_unix_ms, **_: start_unix_ms)
        stream.write_audio = AsyncMock(side_effect=self._write)
        stream.replace_written_audio = MagicMock(side_effect=self._replace)

    async def _write(self, data: bytes) -> None:
        self.audio += data
        self.stream.audio_bytes_written += len(data)

    def _replace(self, tail_bytes: int) -> Coroutine[Any, Any, int]:
        written_bytes = self.stream.audio_bytes_written

        async def take_back() -> int:
            # the tail ends where the audio ended when it was asked for, whatever came after
            end = len(self.audio) - (self.stream.audio_bytes_written - written_bytes)
            del self.audio[end - tail_bytes : end]
            return 0

        return take_back()


class _Rig:
    """A Sendspin group that plays on one AirPlay speaker through its bridge."""

    def __init__(self) -> None:
        self.clock = ManualClock(now_us_value=SENDSPIN_EPOCH_US)
        self.server = SendspinServer(
            asyncio.get_running_loop(),
            Identity.generate(),
            "test",
            pairing_store=InMemoryServerPairingStore(),
            clock=self.clock,
        )
        template = _make_bridge(clock_now_us=SENDSPIN_EPOCH_US)
        use_real_create_task(template.provider.mass)
        self.bridge = SendspinAirPlayBridge(template.provider, template.airplay_player, self.server)
        self.cli = _Cli()
        self.push_stream: PushStream
        # frames committed to the stream, which the next chunk follows
        self.committed_frames = 0
        self._writer_waits = asyncio.Event()
        self._real_sleep = asyncio.sleep
        self._patches: list[Any] = [
            patch(
                "music_assistant.providers.airplay.sendspin_bridge.AirPlayStream",
                return_value=self.cli.stream,
            ),
            patch(
                "music_assistant.providers.airplay.sendspin_bridge.cli_clock_time",
                side_effect=lambda _clock: (
                    UNIX_NOW_S + (self.clock.now_us() - SENDSPIN_EPOCH_US) / 1_000_000
                ),
            ),
            patch("music_assistant.providers.airplay.sendspin_bridge.asyncio.sleep", self._sleep),
        ]

    async def start(self) -> None:
        """Register the bridge and start a stream in its group."""
        for patcher in self._patches:
            patcher.start()
        await self.bridge.start()
        assert self.bridge.bridge_client_id is not None
        client = self.server.get_client(self.bridge.bridge_client_id)
        assert client is not None
        self.push_stream = client.group.start_stream()

    async def close(self) -> None:
        """Stop the bridge and the server."""
        await self.bridge.stop()
        for patcher in self._patches:
            patcher.stop()
        await self.server.close()

    async def commit(self, seconds: float, level: int) -> None:
        """
        Send audio that follows what was sent, and let the bridge write what it may.

        :param seconds: How much audio to send.
        :param level: Tells the audio from that of another source (see _audio).
        """
        for _ in range(round(seconds * 10)):
            self.push_stream.prepare_audio(_audio(self.committed_frames, level), BRIDGE_FORMAT)
            await self.push_stream.commit_audio()
            self.committed_frames += CHUNK_FRAMES
        await self.settle()

    async def cut(self, seconds_ahead: float) -> bool:
        """
        Clear the audio of the stream from a time on, which the next commit continues at.

        :param seconds_ahead: How far ahead of now the cut is.
        :return: Whether the stream took the cut.
        """
        cut_us = self.clock.now_us() + round(seconds_ahead * 1_000_000)
        if not await self.push_stream.clear_from(cut_us):
            return False
        self.committed_frames = round(
            (cut_us - self.timeline_start_us) * BRIDGE_SAMPLE_RATE / 1_000_000
        )
        await self.settle()
        return True

    async def advance(self, seconds: float) -> None:
        """Let time pass, in which the bridge writes on."""
        for _ in range(round(seconds * 10)):
            self.clock.advance_us(CHUNK_US)
            self._writer_waits.set()
            await self.settle()

    async def settle(self) -> None:
        """Let every task run until it waits."""
        for _ in range(50):
            await self._real_sleep(0)

    @property
    def timeline_start_us(self) -> int:
        """Return the server-clock time the first audio of the stream plays at."""
        return SENDSPIN_EPOCH_US + BRIDGE_COLD_START_LEAD_MS * 1000

    def heard(self) -> np.ndarray:
        """Return the left channel of the audio the CLI holds, from the start of the stream."""
        return np.frombuffer(bytes(self.cli.audio), dtype="<i2")[::BRIDGE_CHANNELS]

    def written_ahead_s(self) -> float:
        """Return how far ahead of now the audio the CLI holds reaches."""
        end_us = self.timeline_start_us + len(self.heard()) * 1_000_000 // BRIDGE_SAMPLE_RATE
        return (end_us - self.clock.now_us()) / 1_000_000

    async def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await self._real_sleep(0)
            return
        # the writer of the bridge, which waits until the CLI may hold more
        self._writer_waits.clear()
        await self._writer_waits.wait()


def _expected(frames: int, cut_frame: int, levels: tuple[int, int]) -> np.ndarray:
    """
    Return the left channel of audio that changes source at a frame.

    :param frames: How many frames to return, from the start of the stream.
    :param cut_frame: The frame from which the second source plays.
    :param levels: The levels of the audio before and from the cut.
    """
    timeline = np.arange(frames) % 10_000
    offsets = np.where(np.arange(frames) < cut_frame, *levels)
    expected: np.ndarray = (timeline + offsets).astype("<i2")
    return expected


async def test_a_cut_reaches_into_the_audio_the_cli_holds_and_leaves_the_timeline_whole() -> None:
    """
    A group that cuts its audio ahead has the speaker play the audio sent again, in place.

    The bridge wrote the CLI up to its bound, well past the cut. The audio from the cut
    on is taken back and what the group sends again takes its place, sample for sample:
    nothing is lost, doubled or moved.
    """
    rig = _Rig()
    await rig.start()
    try:
        await rig.commit(20, level=0)
        written_frames = len(rig.heard())
        # up to the bound, which the audio written last reaches past
        assert MAX_DEVICE_BUFFER_SECONDS <= rig.written_ahead_s() <= MAX_DEVICE_BUFFER_SECONDS + 0.1
        rig.cli.stream.replace_written_audio.assert_not_called()

        assert await rig.cut(seconds_ahead=5.0)

        cut_frame = round(0.5 * BRIDGE_SAMPLE_RATE)
        rig.cli.stream.replace_written_audio.assert_called_once_with(
            (written_frames - cut_frame) * BYTES_PER_FRAME
        )
        np.testing.assert_array_equal(rig.heard(), _expected(cut_frame, cut_frame, (0, 0)))

        await rig.commit(20, level=20_000)
        await rig.advance(6)

        heard = rig.heard()
        assert MAX_DEVICE_BUFFER_SECONDS <= rig.written_ahead_s() <= MAX_DEVICE_BUFFER_SECONDS + 0.1
        np.testing.assert_array_equal(heard, _expected(len(heard), cut_frame, (0, 20_000)))
        rig.cli.stream.replace_written_audio.assert_called_once()
    finally:
        await rig.close()


async def test_a_cut_beyond_the_audio_the_cli_holds_only_drops_what_the_bridge_queued() -> None:
    """Audio the CLI was not written yet is replaced in the queue of the bridge alone."""
    rig = _Rig()
    await rig.start()
    try:
        await rig.commit(20, level=0)

        assert await rig.cut(seconds_ahead=12.0)
        await rig.commit(20, level=20_000)
        await rig.advance(10)

        heard = rig.heard()
        cut_frame = round(7.5 * BRIDGE_SAMPLE_RATE)
        assert len(heard) > cut_frame
        np.testing.assert_array_equal(heard, _expected(len(heard), cut_frame, (0, 20_000)))
        rig.cli.stream.replace_written_audio.assert_not_called()
    finally:
        await rig.close()


async def test_once_the_cli_plays_a_cut_can_come_as_close_as_a_warm_start() -> None:
    """
    The lead of a cold start only holds until the CLI is connected and anchored.

    The stream then takes a cut the lead of a connected CLI ahead, or the buffer it keeps
    the bridge supplied with when that is longer, and none closer.
    """
    rig = _Rig()
    await rig.start()
    try:
        await rig.commit(20, level=0)
        await rig.advance(4)
        connected_lead_s = (
            max(AIRPLAY_GROUP_START_LEAD_MS + BRIDGE_REPLACE_MARGIN_MS, BRIDGE_MIN_BUFFER_MS) / 1000
        )
        held = len(rig.heard())

        assert not await rig.cut(seconds_ahead=connected_lead_s - 0.1)
        assert len(rig.heard()) == held
        rig.cli.stream.replace_written_audio.assert_not_called()

        assert connected_lead_s + 0.1 < BRIDGE_COLD_START_LEAD_MS / 1000
        assert await rig.cut(seconds_ahead=connected_lead_s + 0.1)

        cut_frame = round((4 + connected_lead_s + 0.1 - BRIDGE_COLD_START_LEAD_MS / 1000) * 44100)
        await rig.commit(20, level=20_000)
        await rig.advance(6)
        heard = rig.heard()
        np.testing.assert_array_equal(heard, _expected(len(heard), cut_frame, (0, 20_000)))
    finally:
        await rig.close()
