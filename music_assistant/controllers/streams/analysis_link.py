"""
The encrypted link between the server and an analysis worker, and the request that pairs them.

A worker opens a WebSocket to the server and each end wraps it in an AnalysisLink. A link
carries one analysis session. A worker that is not paired opens a PairRequest first. The
README of this package describes the messages of both.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from contextlib import asynccontextmanager
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Final, Self

from aiohttp import ClientError, WSCloseCode, WSMsgType, WSServerHandshakeError
from cryptography.exceptions import InvalidTag
from noise.connection import NoiseConnection
from noise.exceptions import NoiseInvalidMessage, NoiseValueError

from music_assistant.helpers.json import json_dumps, json_loads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from aiohttp import ClientSession, ClientWebSocketResponse, web

LINK_PATH: Final = "/analysis_worker/link"
PAIR_PATH: Final = "/analysis_worker/pair"
LINK_PROTOCOL: Final = 1
LINK_KEY_SIZE: Final = 32
# Seconds without data after which an end pings the other; a pong is due within half of it.
LINK_HEARTBEAT_SECONDS: Final = 30.0
# Seconds a worker gets at least to take the end of the audio and to answer; audio that
# lasts longer gives it that much.
LINK_ANSWER_SECONDS: Final = 300.0
# Seconds a pair request waits for its approval in the settings of the server.
PAIR_REQUEST_SECONDS: Final = 600.0
# Close codes that tell a worker why the server ended its link or its pair request.
CLOSE_NOT_PAIRED: Final = 4001
CLOSE_UNSUPPORTED_PROTOCOL: Final = 4002
CLOSE_PAIRING_REJECTED: Final = 4003
CLOSE_PAIRING_EXPIRED: Final = 4004
CLOSE_TOO_MANY_PAIR_REQUESTS: Final = 4005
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
# A pair request has no key yet: its handshake only encrypts, and the code vouches for it.
_PAIR_NOISE_PATTERN: Final = b"Noise_NN_25519_ChaChaPoly_SHA256"
_PAIR_NOISE_PROLOGUE: Final = b"music-assistant-analysis-pair"
# The id a worker makes for a pair request: 16 random bytes as hex.
_WORKER_ID: Final = re.compile(r"[0-9a-f]{32}")
_WORKER_NAME_MAX_LENGTH: Final = 64
# Size of the random value each end adds to the code of a pair request.
_PAIR_RANDOM_SIZE: Final = 32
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
        websocket = await _open_websocket(http_session, server_url, LINK_PATH)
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


class PairRequest:
    """
    One end of the request of a worker to be paired with the server.

    Once a request is open both ends hold the same code. The user compares the two before
    approving the request in the settings of the server.
    """

    def __init__(
        self,
        websocket: web.WebSocketResponse | ClientWebSocketResponse,
        noise: NoiseConnection,
        worker_id: str,
        name: str,
        code: str,
    ) -> None:
        """
        Initialize a request whose code is agreed on; use accept() or open() instead.

        :param websocket: The WebSocket the request runs on.
        :param noise: The Noise session of the request.
        :param worker_id: The id the worker made for this request.
        :param name: The name of the worker to show to the user.
        :param code: The six digits both ends show.
        """
        self.worker_id = worker_id
        self.name = name
        self.code = code
        self._websocket = websocket
        self._noise = noise

    @classmethod
    async def accept(cls, websocket: web.WebSocketResponse) -> Self:
        """
        Take the server end of a pair request on the WebSocket a worker opened.

        Returns once both ends hold the code. A request that is refused is closed.

        :param websocket: The prepared WebSocket of the request.
        :raises AnalysisLinkError: When what the worker sends is no pair request, speaks
            another protocol or is not complete in time.
        """
        async with _handshake(websocket):
            noise = _start_pair_noise(initiator=False)
            first_message = await _receive_frame(websocket)
            try:
                noise.read_message(first_message)
                answer = bytes(noise.write_message())
            except _HANDSHAKE_ERRORS as err:
                raise AnalysisLinkError("Handshake of a pair request failed") from err
            await _send_frame(websocket, answer)
            hello = await _receive_sealed(websocket, noise)
            if hello.get("protocol") != LINK_PROTOCOL:
                reason = "Unsupported protocol: update Music Assistant on both machines"
                await websocket.close(code=CLOSE_UNSUPPORTED_PROTOCOL, message=reason.encode())
                raise AnalysisLinkError(reason)
            worker_id = hello.get("id")
            name = _shown_name(hello.get("name"))
            if not (isinstance(worker_id, str) and _WORKER_ID.fullmatch(worker_id) and name):
                raise AnalysisLinkError("Received a pair request that is not valid")
            commitment = _bytes_field(hello, "commitment", hashlib.sha256().digest_size)
            server_random = secrets.token_bytes(_PAIR_RANDOM_SIZE)
            await _send_sealed(websocket, noise, {"random": server_random.hex()})
            reveal = await _receive_sealed(websocket, noise)
            worker_random = _bytes_field(reveal, "random", _PAIR_RANDOM_SIZE)
            handshake_hash = noise.get_handshake_hash()
            # a worker that could still choose its value now could steer the code
            if not hmac.compare_digest(_commitment(handshake_hash, worker_random), commitment):
                raise AnalysisLinkError("A pair request did not keep to its commitment")
            code = _pair_code(handshake_hash, worker_random, server_random)
        return cls(websocket, noise, worker_id, name, code)

    @classmethod
    async def open(cls, http_session: ClientSession, server_url: str, name: str) -> Self:
        """
        Open a pair request to the server and take its worker end.

        Returns once both ends hold the code; outcome() then waits for the approval.

        :param http_session: The HTTP session to open the WebSocket with.
        :param server_url: The base URL of the server's web port.
        :param name: The name of this worker to show in the settings of the server.
        :raises AnalysisLinkError: When the server cannot be reached or refuses the request.
        """
        websocket = await _open_websocket(http_session, server_url, PAIR_PATH)
        async with _handshake(websocket):
            noise = _start_pair_noise(initiator=True)
            await _send_frame(websocket, bytes(noise.write_message()))
            answer = await _receive_frame(websocket)
            try:
                noise.read_message(answer)
            except _HANDSHAKE_ERRORS as err:
                raise AnalysisLinkError("Handshake with the server failed") from err
            handshake_hash = noise.get_handshake_hash()
            worker_id = secrets.token_hex(16)
            worker_random = secrets.token_bytes(_PAIR_RANDOM_SIZE)
            hello = {
                "protocol": LINK_PROTOCOL,
                "id": worker_id,
                "name": name,
                "commitment": _commitment(handshake_hash, worker_random).hex(),
            }
            await _send_sealed(websocket, noise, hello)
            challenge = await _receive_sealed(websocket, noise)
            server_random = _bytes_field(challenge, "random", _PAIR_RANDOM_SIZE)
            await _send_sealed(websocket, noise, {"random": worker_random.hex()})
            code = _pair_code(handshake_hash, worker_random, server_random)
        return cls(websocket, noise, worker_id, name, code)

    async def wait(self) -> None:
        """
        Hold the server end of the request open while it waits for its approval.

        Returns once the request is closed or its worker is gone. A request that waited
        PAIR_REQUEST_SECONDS is closed as expired.
        """
        try:
            async with asyncio.timeout(PAIR_REQUEST_SECONDS):
                # a worker has nothing to say while it waits: a frame of it ends the request
                await _receive_frame(self._websocket)
        except TimeoutError:
            await self.close(CLOSE_PAIRING_EXPIRED, "The pair request expired: send a new one")
        except AnalysisLinkError:
            pass

    async def send_pairing(self, key: bytes, server_id: str) -> None:
        """
        Send the worker what it is paired with, from the server end of the request.

        :param key: The key the worker opens its links with.
        :param server_id: The id of this server.
        :raises AnalysisLinkError: When the request is closed or the worker does not take it
            in time.
        """
        try:
            async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                pairing = {"key": key.hex(), "server_id": server_id}
                await _send_sealed(self._websocket, self._noise, pairing)
        except TimeoutError as err:
            raise AnalysisLinkError("The worker did not take its key in time") from err

    async def outcome(self) -> tuple[bytes, str]:
        """
        Wait at the worker end for the approval of the request, which closes it.

        Returns the key this worker opens its links with and the id of the server.

        :raises AnalysisLinkError: When the request is rejected, expires or is lost. Its
            close_code tells why the server ended it.
        """
        try:
            # longer than the server lets a request wait, so that its reason gets here
            async with asyncio.timeout(PAIR_REQUEST_SECONDS + _HANDSHAKE_TIMEOUT):
                pairing = await _receive_sealed(self._websocket, self._noise)
        except TimeoutError as err:
            raise AnalysisLinkError("The server did not answer the pair request in time") from err
        finally:
            await self._websocket.close()
        server_id = pairing.get("server_id")
        if not isinstance(server_id, str):
            raise AnalysisLinkError("Received a message that is not valid")
        return _bytes_field(pairing, "key", LINK_KEY_SIZE), server_id

    async def close(self, code: int = WSCloseCode.OK, reason: str = "") -> None:
        """
        Close the request.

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


def _start_pair_noise(*, initiator: bool) -> NoiseConnection:
    """Return a Noise session that is ready for the handshake of a pair request."""
    noise = NoiseConnection.from_name(_PAIR_NOISE_PATTERN)
    noise.set_prologue(_PAIR_NOISE_PROLOGUE)
    if initiator:
        noise.set_as_initiator()
    else:
        noise.set_as_responder()
    noise.start_handshake()
    return noise


def _commitment(handshake_hash: bytes, worker_random: bytes) -> bytes:
    """Return what fixes the random value of a worker before it sees that of the server."""
    return hashlib.sha256(b"pair-commitment" + handshake_hash + worker_random).digest()


def _pair_code(handshake_hash: bytes, worker_random: bytes, server_random: bytes) -> str:
    """Return the six digits of a pair request, which no end can choose by itself."""
    digest = hashlib.sha256(b"pair-code" + handshake_hash + worker_random + server_random).digest()
    return f"{int.from_bytes(digest[:8]) % 1_000_000:06d}"


def _shown_name(name: object) -> str:
    """Return the name of a worker as it is shown: its printable characters, cut to size."""
    if not isinstance(name, str):
        return ""
    printable = "".join(char for char in name if char.isprintable())
    return printable.strip()[:_WORKER_NAME_MAX_LENGTH].strip()


def _bytes_field(fields: dict[str, Any], name: str, size: int) -> bytes:
    """Return a field of a message that holds that many bytes as hex."""
    try:
        value = bytes.fromhex(fields[name])
    except (LookupError, TypeError, ValueError) as err:
        raise AnalysisLinkError("Received a message that is not valid") from err
    if len(value) != size:
        raise AnalysisLinkError("Received a message that is not valid")
    return value


async def _open_websocket(
    http_session: ClientSession, server_url: str, path: str
) -> ClientWebSocketResponse:
    """Open the WebSocket of a worker to a route of the server."""
    try:
        # the HTTP session by itself lets a server that says nothing wait for minutes
        async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
            return await http_session.ws_connect(
                f"{server_url.rstrip('/')}{path}",
                heartbeat=LINK_HEARTBEAT_SECONDS,
                max_msg_size=MAX_FRAME_SIZE,
            )
    except TimeoutError as err:
        raise AnalysisLinkError("Could not reach the server: it did not answer in time") from err
    except WSServerHandshakeError as err:
        raise AnalysisLinkError(
            "The server answered, but did not open the connection. It may run an older "
            "Music Assistant, or a proxy in front of it may not pass WebSockets"
        ) from err
    except (ClientError, OSError) as err:
        raise AnalysisLinkError("Could not reach the server") from err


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


async def _send_sealed(
    websocket: web.WebSocketResponse | ClientWebSocketResponse,
    noise: NoiseConnection,
    fields: dict[str, Any],
) -> None:
    """Send the fields of a message of a pair request, encrypted in one frame."""
    await _send_frame(websocket, noise.encrypt(json_dumps(fields).encode()))


async def _receive_sealed(
    websocket: web.WebSocketResponse | ClientWebSocketResponse, noise: NoiseConnection
) -> dict[str, Any]:
    """Return the fields of the next message of a pair request."""
    frame = await _receive_frame(websocket)
    try:
        return message_fields(noise.decrypt(frame))
    except NoiseInvalidMessage as err:
        raise AnalysisLinkError("Received a message that is not valid") from err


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
        reason = f": {frame.extra}" if frame.extra else ""
        raise AnalysisLinkError(f"Closed by the other end{reason}", frame.data)
    raise AnalysisLinkError("The link is closed")
