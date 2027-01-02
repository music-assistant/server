"""
The length a stream without one declares to a player that needs one.

A radio station, a live source and a queue that plays as one flow have no length. A player
that needs one gets a Content-Length it never reaches (`PlaybackQuirk.REQUIRES_CONTENT_LENGTH`).
A player that asks for such a stream as a part of a file gets that part, of a file of the
declared size (`PlaybackQuirk.REQUIRES_CONTENT_RANGE`): a stream of its own, cut to the bytes
it asks for, which lives and ends with the request.
"""

from __future__ import annotations

import re
from contextlib import aclosing
from typing import TYPE_CHECKING, Final

from aiohttp import web
from music_assistant_models.enums import ContentType

from music_assistant.controllers.streams.constants import DECLARED_STREAM_LENGTH_SECONDS
from music_assistant.helpers.audio import (
    WAVE_HEADER_SIZE,
    calculate_content_length,
    wave_header_size,
)
from music_assistant.models.player_protocol import PlaybackQuirk

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.media_items import AudioFormat

    from music_assistant.models.player_protocol import PlayerProtocol

# The most bytes a stream declares as its size to a player that asks for it as a part of a
# file. Such a player counts the bytes as a file's, an old one in 32 bits with a sign.
MAX_FILE_SIZE_BYTES: Final[int] = 2**31 - 1

# no more digits than a place in a file has: a longer number is no range to answer
_BOUNDED_RANGE: Final = re.compile(r"bytes=(\d{1,20})-(\d{1,20})", re.IGNORECASE)


def declared_stream_size(output_format: AudioFormat, max_bytes: int | None = None) -> int:
    """
    Return the size in bytes a stream without a length declares to a player that needs one.

    That is the audio of DECLARED_STREAM_LENGTH_SECONDS, or fewer whole seconds of audio in a
    format in which those pass the most bytes to declare.

    :param output_format: The format of the stream.
    :param max_bytes: The most bytes to declare, None for no limit.
    """
    seconds = DECLARED_STREAM_LENGTH_SECONDS
    if max_bytes is not None:
        seconds = min(seconds, max_bytes // calculate_content_length(output_format, 1))
    return calculate_content_length(output_format, seconds)


def declared_wav_data_size(output_format: AudioFormat) -> int | None:
    """
    Return the size in bytes the header of a WAV stream declares for its audio.

    For a stream that is answered as a part of a file: the header and that audio together are
    the size of the file.

    :param output_format: The format of the stream.
    :return: The size, None for a stream in another format.
    """
    if output_format.content_type != ContentType.WAV:
        return None
    return declared_stream_size(output_format, MAX_FILE_SIZE_BYTES) - wave_header_size(
        output_format
    )


def asked_stream_part(request: web.Request, player: PlayerProtocol) -> range | None:
    """
    Return the part of a stream without a length that a request asks for as a part of a file.

    :param request: The request of the player, for a stream whose url names its format.
    :param player: The protocol that renders the stream for the player that fetches it.
    :return: The bytes asked for, when the Range of the request names both ends and starts
        at the first byte of the stream or inside the header of a WAV stream. None for every
        other request, and for a player without `PlaybackQuirk.REQUIRES_CONTENT_RANGE`:
        those are answered as for any player.
    """
    if (
        PlaybackQuirk.REQUIRES_CONTENT_RANGE not in player.playback_quirks
        or request.method != "GET"
    ):
        return None
    match = _BOUNDED_RANGE.fullmatch(request.headers.get("Range", "").strip())
    if match is None or int(match[2]) < int(match[1]):
        return None
    start = int(match[1])
    # a new stream is the same file up to the end of its header only, which is written here
    # for a WAV stream alone
    in_wav_header = (
        start < WAVE_HEADER_SIZE
        and ContentType.try_parse(request.match_info["fmt"]) == ContentType.WAV
    )
    if start and not in_wav_header:
        return None
    return range(start, int(match[2]) + 1)


class StreamPart:
    """
    A stream without a length as the answer to a request for a part of a file.

    A part that ends before its last byte closes the connection of its response.
    """

    def __init__(self, part: range, output_format: AudioFormat, headers: dict[str, str]) -> None:
        """
        Initialize the answer.

        :param part: The bytes asked for, see `asked_stream_part`.
        :param output_format: The format of the stream.
        :param headers: The response headers a stream in that format is answered with.
        """
        self._size = declared_stream_size(output_format, MAX_FILE_SIZE_BYTES)
        self._part = range(part.start, min(part.stop, self._size))
        self._sent = False
        self.response = web.StreamResponse(
            status=206,
            headers={
                **headers,
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {part.start}-{self._part.stop - 1}/{self._size}",
            },
        )
        self.response.content_length = len(self._part)

    @property
    def sent(self) -> bool:
        """Return whether the player took all the bytes of the part."""
        return self._sent

    @property
    def read_out(self) -> bool:
        """Return whether the player read the stream up to the size it declares."""
        return self._sent and self._part.stop == self._size

    async def cut(self, audio: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Yield the bytes of the part.

        :param audio: A stream from its first byte, closed when the part ends.
        """
        position = 0
        try:
            async with aclosing(audio):
                async for chunk in audio:
                    start = max(self._part.start - position, 0)
                    if piece := chunk[start : self._part.stop - position]:
                        yield piece
                    position += len(chunk)
                    if position >= self._part.stop:
                        # reached once the player took the last bytes of the part
                        self._sent = True
                        return
        finally:
            if not self._sent:
                # the player waits for the bytes the response declared
                self.response.force_close()
