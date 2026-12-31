"""
The encrypted link between the server and an analysis worker.

A worker opens a WebSocket to the server and each end wraps it in an AnalysisLink. A link
carries one analysis session; the README of this package describes its messages.
"""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Final, Self

from aiohttp import ClientError, WSCloseCode, WSMsgType
from cryptography.exceptions import InvalidTag
from noise.connection import NoiseConnection
from noise.exceptions import NoiseInvalidMessage, NoiseValueError

from music_assistant.helpers.json import json_dumps, json_loads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from aiohttp import ClientSession, ClientWebSocketResponse, web

LINK_PATH: Final = "/analysis_worker/link"
LINK_PROTOCOL: Final = 1
LINK_KEY_SIZE: Final = 32
# Seconds without data after which an end pings the other; a pong is due within half of it.
LINK_HEARTBEAT_SECONDS: Final = 30.0
# Seconds a worker gets at least to take the end of the audio and to answer; audio that
# lasts longer gives it that much.
LINK_ANSWER_SECONDS: Final = 300.0
# Close codes that tell a worker why the server ended its link.
CLOSE_NOT_PAIRED: Final = 4001
CLOSE_UNSUPPORTED_PROTOCOL: Final = 4002
# A Noise message, which is one WebSocket frame, holds at most 65,535 bytes. This is the
# max_msg_size of the WebSocket: aiohttp refuses a frame from that size on.
MAX_FRAME_SIZE: Final = 65536
# What a frame carries next to its 16 bytes of authentication: one byte that tells whether
# the message goes on in the next frame, then a part of the message.
_FRAME_PART_SIZE: Final = MAX_FRAME_SIZE - 1 - 16 - 1
# Largest message a link joins from its frames: a result holds well under a megabyte.
_MAX_MESSAGE_SIZE: Final = 8 * 1024 * 1024
# Seconds a link gets from its first frame until the hello is sent or has arrived.
_HANDSHAKE_TIMEOUT: Final = 10.0
_NOISE_PATTERN: Final = b"Noise_NNpsk0_25519_ChaChaPoly_SHA256"
_NOISE_PROLOGUE: Final = b"music-assistant-analysis-link:"
# What Noise raises for a handshake message that is malformed or made with another key or id.
_HANDSHAKE_ERRORS: Final = (InvalidTag, NoiseValueError, ValueError)


class MessageType(IntEnum):
    """The messages of a link, in the order of a session."""

    # worker: its "protocol" number and "providers", the analysis_version per provider domain
    HELLO = 1
    # server: the "sample_rate" and "duration" of the audio, and the "providers" of the
    # session: per provider domain its settings that change the result
    START = 2
    # server: a chunk of analysis audio (mono 32-bit float PCM)
    AUDIO = 3
    # server: the audio is complete
    END = 4
    # worker, once per provider: its "provider" domain and the "analysis" as
    # AudioAnalysisData.to_dict(), None when it has no result
    RESULT = 5
    # worker, in place of a result: the "provider" domain, the "reason" the analysis failed
    # and "retry_at", a Unix time or None
    ERROR = 6


class AnalysisLinkError(Exception):
    """Raised when a link is closed, refused or not used as its protocol says."""

    def __init__(self, reason: str, close_code: int | None = None) -> None:
        """
        Initialize the error.

        :param reason: What ended the link.
        :param close_code: The WebSocket close code of the other end, when it closed the link.
        """
        super().__init__(reason)
        self.close_code = close_code


class AnalysisLink:
    """One end of the encrypted link between the server and an analysis worker."""

    def __init__(
        self,
        websocket: web.WebSocketResponse | ClientWebSocketResponse,
        noise: NoiseConnection,
        worker_id: str,
        providers: dict[str, int],
    ) -> None:
        """
        Initialize a link whose handshake is complete; use accept() or connect() instead.

        :param websocket: The WebSocket the link runs on.
        :param noise: The Noise session of the link.
        :param worker_id: The id of the worker.
        :param providers: The analysis_version per provider domain the worker runs.
        """
        self.worker_id = worker_id
        self.providers = providers
        self._websocket = websocket
        self._noise = noise

    @classmethod
    async def accept(
        cls, websocket: web.WebSocketResponse, key_of: Callable[[str], bytes | None]
    ) -> Self:
        """
        Take the server end of a link on the WebSocket a worker opened.

        Returns once the worker proved it holds its key and sent its hello. A link that is
        refused is closed.

        :param websocket: The prepared WebSocket of the request.
        :param key_of: Returns the key of a paired worker by its id, None for an unknown id.
        :raises AnalysisLinkError: When the worker is not paired, holds another key, speaks
            another protocol or does not complete the handshake.
        """
        async with _handshake(websocket):
            worker_id = (await _receive_frame(websocket)).decode(errors="replace")
            first_message = await _receive_frame(websocket)
            # an unknown worker gets a key nobody holds, so it fails like one with a wrong key
            key = key_of(worker_id) or secrets.token_bytes(LINK_KEY_SIZE)
            noise = _start_noise(worker_id, key, initiator=False)
            try:
                noise.read_message(first_message)
                # the answer combines the keys of both ends, which fails on one that is no key
                answer = bytes(noise.write_message())
            except _HANDSHAKE_ERRORS as err:
                await websocket.close(code=CLOSE_NOT_PAIRED, message=b"Not paired with this server")
                raise AnalysisLinkError(f"Handshake of worker {worker_id!r} failed") from err
            await _send_frame(websocket, answer)
            link = cls(websocket, noise, worker_id, {})
            kind, body = await link.receive()
            hello = message_fields(body) if kind is MessageType.HELLO else {}
            providers = hello.get("providers")
            if hello.get("protocol") != LINK_PROTOCOL or not isinstance(providers, dict):
                reason = (
                    f"Unsupported link protocol {hello.get('protocol')!r}, "
                    f"this server speaks {LINK_PROTOCOL}: update Music Assistant on both machines"
                )
                await link.close(CLOSE_UNSUPPORTED_PROTOCOL, reason)
                raise AnalysisLinkError(reason)
            link.providers = providers
        return link

    @classmethod
    async def connect(
        cls,
        http_session: ClientSession,
        server_url: str,
        worker_id: str,
        key: bytes,
        providers: dict[str, int],
    ) -> Self:
        """
        Open a link to the server and take its worker end.

        Returns once the handshake is done and the hello is sent. A server that refuses the
        hello closes the link, which shows on the next receive().

        :param http_session: The HTTP session to open the WebSocket with.
        :param server_url: The base URL of the server's web port.
        :param worker_id: The id this worker is paired under.
        :param key: The key the server gave this worker when it was paired.
        :param providers: The analysis_version per provider domain this worker runs.
        :raises AnalysisLinkError: When the server cannot be reached or refuses the worker.
        """
        try:
            websocket = await http_session.ws_connect(
                f"{server_url.rstrip('/')}{LINK_PATH}",
                heartbeat=LINK_HEARTBEAT_SECONDS,
                max_msg_size=MAX_FRAME_SIZE,
            )
        except (ClientError, OSError, TimeoutError) as err:
            raise AnalysisLinkError(f"Could not reach the server: {err}") from err
        async with _handshake(websocket):
            noise = _start_noise(worker_id, key, initiator=True)
            await _send_frame(websocket, worker_id.encode())
            await _send_frame(websocket, bytes(noise.write_message()))
            answer = await _receive_frame(websocket)
            try:
                noise.read_message(answer)
            except _HANDSHAKE_ERRORS as err:
                raise AnalysisLinkError("Handshake with the server failed") from err
            link = cls(websocket, noise, worker_id, providers)
            await link.send(MessageType.HELLO, {"protocol": LINK_PROTOCOL, "providers": providers})
        return link

    async def send(self, kind: MessageType, payload: dict[str, Any] | bytes = b"") -> None:
        """
        Send a message, over as many frames as it needs.

        :param kind: The type of the message.
        :param payload: The audio of an AUDIO message, the fields of any other.
        :raises AnalysisLinkError: When the link is closed.
        """
        body = payload if isinstance(payload, bytes) else json_dumps(payload).encode()
        message = bytes((kind,)) + body
        for start in range(0, len(message), _FRAME_PART_SIZE):
            more = start + _FRAME_PART_SIZE < len(message)
            part = message[start : start + _FRAME_PART_SIZE]
            # encrypted on the event loop: a second of audio takes about 0.1 ms
            await _send_frame(self._websocket, self._noise.encrypt(bytes((more,)) + part))

    async def receive(self) -> tuple[MessageType, bytes]:
        """
        Return the type and the body of the next message.

        The body is the audio of an AUDIO message; message_fields() reads any other.

        :raises AnalysisLinkError: When the link is closed or what arrives is no valid message.
        """
        message = bytearray()
        more = True
        try:
            while more:
                part = self._noise.decrypt(await _receive_frame(self._websocket))
                more = bool(part[0])
                message += part[1:]
                if len(message) > _MAX_MESSAGE_SIZE:
                    raise AnalysisLinkError("Received a message that is too large")
            return MessageType(message[0]), bytes(message[1:])
        except (NoiseInvalidMessage, IndexError, ValueError) as err:
            raise AnalysisLinkError("Received a message that is not valid") from err

    async def close(self, code: int = WSCloseCode.OK, reason: str = "") -> None:
        """
        Close the link, which cancels its session on the other end.

        :param code: The WebSocket close code.
        :param reason: What the other end is told, at most 123 bytes.
        """
        await self._websocket.close(code=code, message=reason.encode())


def message_fields(body: bytes) -> dict[str, Any]:
    """
    Return the fields of a message that is not audio.

    Reading a result takes milliseconds on a small host, so that belongs in a thread.

    :param body: The body of the message.
    :raises AnalysisLinkError: When the body does not hold the fields of a message.
    """
    try:
        fields = json_loads(body) if body else {}
    except ValueError as err:
        raise AnalysisLinkError("Received a message that is not valid") from err
    if not isinstance(fields, dict):
        raise AnalysisLinkError("Received a message that is not valid")
    return fields


def _start_noise(worker_id: str, key: bytes, *, initiator: bool) -> NoiseConnection:
    """Return a Noise session that is ready for its handshake, keyed with a worker's key."""
    noise = NoiseConnection.from_name(_NOISE_PATTERN)
    noise.set_psks(key)
    # the id travels in clear: as part of the prologue, a changed id fails the handshake
    noise.set_prologue(_NOISE_PROLOGUE + worker_id.encode())
    if initiator:
        noise.set_as_initiator()
    else:
        noise.set_as_responder()
    noise.start_handshake()
    return noise


@asynccontextmanager
async def _handshake(
    websocket: web.WebSocketResponse | ClientWebSocketResponse,
) -> AsyncIterator[None]:
    """Give a handshake its time, and close a WebSocket whose handshake does not complete."""
    try:
        # one deadline for the whole handshake: a ping or pong must not buy more time
        async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
            yield
    except TimeoutError as err:
        await websocket.close()
        raise AnalysisLinkError("The handshake was not completed in time") from err
    except BaseException:
        await websocket.close()
        raise


async def _send_frame(
    websocket: web.WebSocketResponse | ClientWebSocketResponse, frame: bytes
) -> None:
    """Send a binary frame over a WebSocket, raising AnalysisLinkError when it is closed."""
    try:
        await websocket.send_bytes(frame)
    except ConnectionError as err:
        raise AnalysisLinkError("The link is closed") from err


async def _receive_frame(websocket: web.WebSocketResponse | ClientWebSocketResponse) -> bytes:
    """Return the next binary frame of a WebSocket, raising AnalysisLinkError without one."""
    frame = await websocket.receive()
    if frame.type is WSMsgType.BINARY:
        return bytes(frame.data)
    if frame.type is WSMsgType.CLOSE:
        raise AnalysisLinkError(f"Closed by the other end: {frame.extra}", frame.data)
    raise AnalysisLinkError("The link is closed")
