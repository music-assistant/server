"""
Microphone capture for room correction sessions.

A client (the companion app or the desktop app) holds an authenticated WebSocket on
the MA webserver and streams mono PCM for as long as the session runs. The server keeps
the most recent audio in a ring with its own timestamps and cuts the part that covers a
played test signal from it. The client never decides when a measurement starts.

Wire format on the WebSocket:
- text {"type":"auth","token":...} - first message, omitted for Ingress connections
- text {"type":"hello","session_id":...,"sample_rate":...,"channels":1,"format":...,
        "platform":...,"device":{"model":...},"timestamps":false}
- text {"type":"ready"} back, after which audio is accepted
- binary frames of little-endian PCM (f32le, s16le or s24le), any size. With "timestamps":true in
  the hello, every frame starts with a little-endian float64: the capture time in seconds of
  its first sample on the client's own capture clock. The server then fills a gap between
  frames (a buffer the client's capture pipeline dropped) with silence and cuts an overlap.
- text {"type":"level"|"session"|"error"|"done",...} from the server

A rejected client is closed with code 4001 and the reason in the close frame. No more than
`CAPTURE_MAX_CLIENTS` clients capture at a time, one per session.
"""

from __future__ import annotations

import asyncio
import math
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import numpy as np
from aiohttp import WSMsgType
from music_assistant_models.room_correction import (
    RoomCorrectionCapture,
    RoomCorrectionCapturePlatform,
)
from orjson import dumps
from scipy import signal

from music_assistant.helpers.json import JSON_DECODE_EXCEPTIONS, json_loads

from .constants import (
    ANALYSIS_SAMPLE_RATE,
    CAPTURE_ANCHOR_WINDOW_SECONDS,
    CAPTURE_ANCHORS_MAX,
    CAPTURE_FORMATS,
    CAPTURE_GAP_MIN_SECONDS,
    CAPTURE_MAX_CLIENTS,
    CAPTURE_MODEL_MAX_CHARS,
    CAPTURE_PLATFORMS,
    CAPTURE_REASON_MAX_CHARS,
    CAPTURE_RING_SECONDS,
    CAPTURE_TIMESTAMP_FOLLOW,
    CAPTURE_WAIT_TIMEOUT,
    ENDED_STATES,
    LEVEL_MESSAGES_PER_SECOND,
    LEVEL_METER_INTERVAL_SECONDS,
    MAX_CAPTURE_SAMPLE_RATE,
    MIN_CAPTURE_SAMPLE_RATE,
    RESULT_STATES,
    ErrorCode,
)
from .session_base import StepError

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy.typing as npt
    from aiohttp import web
    from music_assistant_models.auth import User

    from music_assistant.controllers.webserver.helpers.ws_handshake import WebsocketHandshake

    from .controller import RoomCorrectionController
    from .session import RoomCorrectionSession

SAMPLE_BYTES: dict[str, int] = {"f32le": 4, "s16le": 2, "s24le": 3}
TIMESTAMP_BYTES = 8
# floor of the level meter, the log of digital silence
LEVEL_FLOOR_DBFS = -120.0


class CaptureRing:
    """
    The most recent microphone audio, with a mapping from server time to sample index.

    Network delay only ever makes a frame arrive later than its audio was recorded, so the
    earliest arrival relative to its sample count marks when the first sample was recorded.
    Only recent frames count, so the mapping follows a clock that drifts or skips.
    """

    def __init__(self, sample_rate: int, seconds: float = CAPTURE_RING_SECONDS) -> None:
        """
        Initialize the ring.

        :param sample_rate: Sample rate of the incoming audio.
        :param seconds: How much of the most recent audio to keep.
        """
        self.sample_rate = sample_rate
        self.total_samples = 0
        self._buffer = np.zeros(int(sample_rate * seconds), dtype=np.float32)
        # (arrival time, implied server time of sample 0) per recent frame
        self._anchors: deque[tuple[float, float]] = deque(maxlen=CAPTURE_ANCHORS_MAX)

    @property
    def start_time(self) -> float:
        """Return the server time at which the first sample was recorded."""
        return min(start for _, start in self._anchors)

    def append(self, samples: npt.NDArray[np.float32], arrival: float) -> None:
        """
        Add a frame of audio.

        :param samples: Mono samples, float32 in -1..1.
        :param arrival: Server time (event loop clock) the frame arrived at.
        """
        capacity = len(self._buffer)
        write_from = self.total_samples
        self.total_samples += len(samples)
        if len(samples) > capacity:
            write_from += len(samples) - capacity
            samples = samples[-capacity:]
        indexes = np.arange(write_from, write_from + len(samples)) % capacity
        self._buffer[indexes] = samples
        self._anchors.append((arrival, arrival - self.total_samples / self.sample_rate))
        while self._anchors[0][0] < arrival - CAPTURE_ANCHOR_WINDOW_SECONDS:
            self._anchors.popleft()

    def append_silence(self, count: int) -> None:
        """
        Add silence in place of audio that never arrived.

        :param count: The number of samples that are missing.
        """
        capacity = len(self._buffer)
        start = self.total_samples % capacity
        self.total_samples += count
        if count >= capacity:
            self._buffer[:] = 0.0
            return
        self._buffer[start : start + count] = 0.0
        self._buffer[: max(0, start + count - capacity)] = 0.0

    def release(self) -> None:
        """Let go of the audio, after which the ring has none at any time."""
        self._buffer = np.zeros(0, dtype=np.float32)
        self._anchors.clear()

    def has_audio_until(self, server_time: float) -> bool:
        """Return True when the audio recorded up to the given server time has arrived."""
        return bool(self._anchors) and self.sample_index_at(server_time) <= self.total_samples

    def sample_index_at(self, server_time: float) -> int:
        """Return the index of the sample recorded at the given server time."""
        return round((server_time - self.start_time) * self.sample_rate)

    def cut(self, start: float, end: float) -> npt.NDArray[np.float32]:
        """
        Return the audio recorded between two server times.

        Audio that is no longer in the ring (or was recorded before the client connected)
        is left out of the start. Audio that has not arrived yet raises.

        :param start: Server time of the first sample.
        :param end: Server time just past the last sample.
        """
        if not self.has_audio_until(end):
            raise ValueError("The requested audio has not been received yet")
        oldest = max(0, self.total_samples - len(self._buffer))
        first = max(self.sample_index_at(start), oldest)
        last = max(first, self.sample_index_at(end))
        audio: npt.NDArray[np.float32] = self._buffer[np.arange(first, last) % len(self._buffer)]
        return audio.copy()


class CaptureConnection:
    """One connected capture client, attached to a session."""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        sample_rate: int,
        sample_format: str,
        platform: RoomCorrectionCapturePlatform,
        model: str,
        timestamps: bool = False,
    ) -> None:
        """
        Initialize the connection.

        :param ws: The client's WebSocket.
        :param sample_rate: Sample rate the client sends.
        :param sample_format: f32le, s16le or s24le.
        :param platform: The platform the client reported.
        :param model: The device model the client reported.
        :param timestamps: Whether every frame starts with its capture timestamp.
        """
        self.ws = ws
        self.platform = platform
        self.model = model
        self.connected = True
        self.ring = CaptureRing(sample_rate)
        self._sample_format = sample_format
        self._timestamps = timestamps
        self._next_timestamp: float | None = None
        self._remainder = b""
        self._received = asyncio.Event()
        self._level_block = sample_rate // LEVEL_MESSAGES_PER_SECOND
        self._level_count = 0
        self._level_power = 0.0
        self._level_peak = 0.0
        # the session's level meter, slower than the level messages to the client
        self.level_dbfs: float | None = None
        self.on_level: Callable[[], None] | None = None
        self._meter_count = 0
        self._meter_power = 0.0
        self._meter_since: float | None = None

    def snapshot(self) -> RoomCorrectionCapture:
        """Return the client as the session sends it."""
        return RoomCorrectionCapture(
            connected=self.connected,
            platform=self.platform,
            model=self.model,
            level_dbfs=self.level_dbfs,
        )

    async def feed(self, data: bytes, arrival: float) -> None:
        """Add a binary frame from the client and report the level when one is due."""
        if not self.connected:
            return
        timestamp = None
        if self._timestamps:
            if len(data) < TIMESTAMP_BYTES:
                return
            timestamp = float(np.frombuffer(data[:TIMESTAMP_BYTES], dtype="<f8")[0])
            data = data[TIMESTAMP_BYTES:]
            if not math.isfinite(timestamp):
                timestamp = None
        data = self._remainder + data
        usable = len(data) - len(data) % SAMPLE_BYTES[self._sample_format]
        self._remainder = data[usable:]
        samples = _decode_samples(data[:usable], self._sample_format)
        if not len(samples):
            return
        duration = len(samples) / self.ring.sample_rate
        if timestamp is not None:
            self._fill_gap(duration, timestamp)
        elif self._next_timestamp is not None:
            self._next_timestamp += duration
        self.ring.append(samples, arrival)
        self._received.set()
        power = float(np.sum(np.square(samples, dtype=np.float64)))
        self._update_meter(len(samples), power, arrival)
        self._level_count += len(samples)
        self._level_power += power
        self._level_peak = max(self._level_peak, float(np.max(np.abs(samples))))
        if self._level_count >= self._level_block:
            rms = math.sqrt(self._level_power / self._level_count)
            await self.send(
                {
                    "type": "level",
                    "rms_dbfs": _to_dbfs(rms),
                    "peak_dbfs": _to_dbfs(self._level_peak),
                }
            )
            self._level_count = 0
            self._level_power = 0.0
            self._level_peak = 0.0

    async def record(self, start: float, end: float) -> npt.NDArray[np.float32]:
        """
        Return the audio recorded between two server times, at the analysis sample rate.

        Waits for audio that is still on its way from the client.

        :param start: Server time of the first sample.
        :param end: Server time just past the last sample.
        """
        while not self.ring.has_audio_until(end):
            if not self.connected:
                raise StepError(ErrorCode.CAPTURE_LOST)
            self._received.clear()
            try:
                async with asyncio.timeout(CAPTURE_WAIT_TIMEOUT):
                    await self._received.wait()
            except TimeoutError as err:
                raise StepError(ErrorCode.CAPTURE_LOST) from err
        audio = self.ring.cut(start, end)
        if self.ring.sample_rate == ANALYSIS_SAMPLE_RATE:
            return audio
        divisor = math.gcd(ANALYSIS_SAMPLE_RATE, self.ring.sample_rate)
        resampled = await asyncio.to_thread(
            signal.resample_poly,
            audio,
            ANALYSIS_SAMPLE_RATE // divisor,
            self.ring.sample_rate // divisor,
        )
        return np.asarray(resampled, dtype=np.float32)

    def disconnect(self) -> None:
        """Mark the client as gone, releasing its audio and a recording that waits for it."""
        self.connected = False
        self.ring.release()
        self._received.set()

    async def send(self, message: dict[str, Any]) -> None:
        """Send one JSON message, ignoring a client that already went away."""
        if self.ws.closed:
            return
        with suppress(ConnectionError, RuntimeError):
            await self.ws.send_str(dumps(message).decode())

    async def close(self) -> None:
        """Close the client's connection."""
        with suppress(ConnectionError, RuntimeError):
            await self.ws.close()

    def _fill_gap(self, duration: float, timestamp: float) -> None:
        """
        Put silence ahead of a frame that starts clearly later than the audio so far reaches.

        :param duration: The length of the frame in seconds.
        :param timestamp: The capture time of its first sample.
        """
        if self._next_timestamp is None:
            self._next_timestamp = timestamp + duration
            return
        late = timestamp - self._next_timestamp
        if late < CAPTURE_GAP_MIN_SECONDS:
            # Timestamps jitter by a few ms on some platforms, so follow them only slowly.
            self._next_timestamp += CAPTURE_TIMESTAMP_FOLLOW * late + duration
            return
        self._next_timestamp = timestamp + duration
        # the ring keeps no more than its length of silence anyway
        self.ring.append_silence(round(min(late, CAPTURE_RING_SECONDS) * self.ring.sample_rate))

    def _update_meter(self, count: int, power: float, arrival: float) -> None:
        """Update the level meter once per interval and tell the listener."""
        self._meter_count += count
        self._meter_power += power
        if self._meter_since is None:
            self._meter_since = arrival
        if arrival - self._meter_since < LEVEL_METER_INTERVAL_SECONDS:
            return
        self.level_dbfs = _to_dbfs(math.sqrt(self._meter_power / self._meter_count))
        self._meter_count = 0
        self._meter_power = 0.0
        self._meter_since = arrival
        if self.on_level is not None:
            self.on_level()


class CaptureHandler:
    """Serves the logged in clients of the capture WebSocket route."""

    def __init__(self, controller: RoomCorrectionController, handshake: WebsocketHandshake) -> None:
        """
        Initialize the handler.

        :param controller: The room correction controller that owns the sessions.
        :param handshake: The handshake of the capture route.
        """
        self.controller = controller
        self.logger = handshake.logger
        self._handshake = handshake
        # the clients that hold a ring of audio
        self._connections: set[CaptureConnection] = set()

    async def handle_client(
        self, request: web.Request, ws: web.WebSocketResponse, user: User
    ) -> None:
        """
        Serve one capture client from its hello until it disconnects.

        :param request: The request that opened the connection.
        :param ws: The connection, which the caller closes.
        :param user: The user the client logged in as.
        """
        if (hello := await self._handshake.read_message(request, ws, "hello")) is None:
            return
        if (connection := await self._create_connection(request, ws, hello, user)) is None:
            return
        self._connections.add(connection)
        session = self.controller.sessions[str(hello["session_id"])]
        try:
            await connection.send({"type": "ready"})
            if (reason := _capture_refusal(session)) is not None:
                # the session ended meanwhile, and nothing would close this microphone again
                await self._reject(request, ws, reason)
                return
            # attaching sends the session to the client, which must follow the ready message
            await session.attach_capture(connection)
            loop = asyncio.get_running_loop()
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await connection.feed(msg.data, loop.time())
                elif msg.type == WSMsgType.TEXT:
                    self._handle_text(session, msg.data)
        finally:
            self._connections.discard(connection)
            await session.detach_capture(connection)

    def _handle_text(self, session: RoomCorrectionSession, text: str) -> None:
        """Handle a JSON message the client sends while it captures."""
        try:
            message = json_loads(text)
        except JSON_DECODE_EXCEPTIONS:
            return
        if isinstance(message, dict) and message.get("type") == "error":
            self.logger.warning(
                "Capture client of session %s reported an error: %.64s",
                session.session_id,
                message.get("code"),
            )

    async def _reject(self, request: web.Request, ws: web.WebSocketResponse, reason: str) -> None:
        """Close a connection that cannot capture, with no more of its own words than fit a log."""
        await self._handshake.reject(request, ws, reason[:CAPTURE_REASON_MAX_CHARS])

    async def _create_connection(
        self, request: web.Request, ws: web.WebSocketResponse, hello: dict[str, Any], user: User
    ) -> CaptureConnection | None:
        """Validate the hello message of a user and return the connection it describes."""
        session = self.controller.sessions.get(str(hello.get("session_id")))
        if session is None:
            await self._reject(request, ws, ErrorCode.UNKNOWN_SESSION)
            return None
        if not self.controller.may_use_session(user, session):
            await self._reject(request, ws, "Not allowed to use this player")
            return None
        if (reason := _capture_refusal(session)) is not None:
            await self._reject(request, ws, reason)
            return None
        sample_rate = hello.get("sample_rate")
        if (
            not isinstance(sample_rate, int)
            or not MIN_CAPTURE_SAMPLE_RATE <= sample_rate <= MAX_CAPTURE_SAMPLE_RATE
        ):
            await self._reject(request, ws, f"Unsupported sample rate: {sample_rate}")
            return None
        if hello.get("channels", 1) != 1:
            await self._reject(request, ws, "Only mono capture is supported")
            return None
        if (sample_format := hello.get("format")) not in CAPTURE_FORMATS:
            await self._reject(request, ws, f"Unsupported format: {sample_format}")
            return None
        if (platform := hello.get("platform")) not in CAPTURE_PLATFORMS:
            await self._reject(request, ws, f"Unsupported platform: {platform}")
            return None
        # a client that takes over from the one its session has adds no ring for long
        others = [c for c in self._connections if c is not session.capture and c.connected]
        if len(others) >= CAPTURE_MAX_CLIENTS:
            await self._reject(request, ws, "Too many capture clients")
            return None
        device = hello.get("device")
        if not isinstance(device, dict):
            device = {}
        model = str(device.get("model", ""))[:CAPTURE_MODEL_MAX_CHARS]
        return CaptureConnection(
            ws,
            sample_rate,
            str(sample_format),
            RoomCorrectionCapturePlatform(platform),
            model,
            hello.get("timestamps") is True,
        )


def _capture_refusal(session: RoomCorrectionSession) -> ErrorCode | None:
    """Return why a session takes no microphone, None when it takes one."""
    if session.state in ENDED_STATES:
        return ErrorCode.UNKNOWN_SESSION
    return ErrorCode.INVALID_STATE if session.state in RESULT_STATES else None


def _to_dbfs(value: float) -> float:
    """Return a linear level in dBFS, floored for silence."""
    return max(LEVEL_FLOOR_DBFS, 20 * math.log10(value)) if value > 0 else LEVEL_FLOOR_DBFS


def _decode_samples(data: bytes, sample_format: str) -> npt.NDArray[np.float32]:
    """Return little-endian PCM samples as floats with a full scale of 1.0."""
    if sample_format == "f32le":
        return np.frombuffer(data, dtype="<f4").astype(np.float32)
    if sample_format == "s16le":
        integers = np.frombuffer(data, dtype="<i2")
        full_scale = 2**15
    else:
        # each packed 3 byte sample becomes the top three bytes of a 32 bit integer
        padded = np.zeros((len(data) // 3, 4), dtype=np.uint8)
        padded[:, 1:] = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3)
        integers = padded.view("<i4").ravel()
        full_scale = 2**31
    samples = integers.astype(np.float32)
    samples /= full_scale
    return samples
