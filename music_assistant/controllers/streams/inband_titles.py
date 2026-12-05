"""
Hand the in-band title of a radio stream to its provider once the listener hears it.

The stream reader parses a title where the station put it into the audio, but it reads
ahead of the player: a station can send many seconds of audio at once when the stream
opens, and the buffers of the server and the player add more. A title applied when it
is read shows the next song too early, so it waits for playback to reach its position.
"""

from __future__ import annotations

import time
import weakref
from typing import TYPE_CHECKING, Any, Final

from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import STREAMDETAILS_INBAND_TITLE_KEY

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails

# StreamDetails.data key with the titles that were read but not heard yet, as
# (seconds into the stream, time read, title)
STREAMDETAILS_PENDING_INBAND_TITLES_KEY: Final[str] = "pending_inband_stream_titles"
# a title is applied after this long even when playback never reports its position
INBAND_TITLE_MAX_LEAD_SECONDS: Final[int] = 60
# the most titles kept waiting, a station does not change the title that often
MAX_PENDING_INBAND_TITLES: Final[int] = 10
# StreamDetails.data key with the last position the player reported, and the seconds of
# the stream it played before it last started its count anew, as (elapsed, offset)
STREAMDETAILS_HEARD_POSITION_KEY: Final[str] = "inband_title_heard_position"
# a position this far behind the last one is a count started anew, not a late report
PLAYER_POSITION_RESET_SECONDS: Final[int] = 5
# StreamDetails.data key with a weak reference to the buffer the positions above count in
STREAMDETAILS_INBAND_TITLE_BUFFER_KEY: Final[str] = "inband_title_buffer"


def record_inband_title(streamdetails: StreamDetails, title: str) -> str | None:
    """
    Remember a title read from the stream until playback reaches it.

    :param streamdetails: The stream details of the playing radio stream, with data.
    :param title: The cleaned title as the stream names it.
    :returns: Where in the stream a new title starts, for the log; None when the stream
        repeats the title it named before.
    """
    data = streamdetails.data
    assert data is not None  # for type checking, the provider opted in through data
    _start_again_on_new_buffer(streamdetails, data)
    pending: list[tuple[float, float, str]] = data.setdefault(
        STREAMDETAILS_PENDING_INBAND_TITLES_KEY, []
    )
    last_title = pending[-1][2] if pending else data.get(STREAMDETAILS_INBAND_TITLE_KEY)
    if title == last_title:
        return None
    buffer = streamdetails.buffer
    if not isinstance(buffer, AudioBuffer):
        # without a buffer there is no position to wait for
        pending.clear()
        data[STREAMDETAILS_INBAND_TITLE_KEY] = title
        return "an unknown position"
    # the buffer holds one second of audio per chunk, counted from the start of the stream
    position = buffer.first_buffered_chunk + buffer.seconds_available
    pending.append((position, time.monotonic(), title))
    del pending[:-MAX_PENDING_INBAND_TITLES]
    return f"{position}s"


def apply_heard_inband_title(streamdetails: StreamDetails, elapsed_time: float) -> bool:
    """
    Make the latest title that playback reached the in-band title of the stream.

    :param streamdetails: The stream details of the playing radio stream.
    :param elapsed_time: Seconds of the stream the listener has heard.
    :returns: True when the in-band title changed.
    """
    data = streamdetails.data
    if not data or STREAMDETAILS_PENDING_INBAND_TITLES_KEY not in data:
        return False
    _start_again_on_new_buffer(streamdetails, data)
    stream_position = _heard_stream_position(data, elapsed_time)
    if not (pending := data[STREAMDETAILS_PENDING_INBAND_TITLES_KEY]):
        return False
    now = time.monotonic()
    heard = [
        entry
        for entry in pending
        if entry[0] <= stream_position or now - entry[1] >= INBAND_TITLE_MAX_LEAD_SECONDS
    ]
    if not heard:
        return False
    del pending[: pending.index(heard[-1]) + 1]
    title = heard[-1][2]
    if data.get(STREAMDETAILS_INBAND_TITLE_KEY) == title:
        return False
    data[STREAMDETAILS_INBAND_TITLE_KEY] = title
    return True


def _heard_stream_position(data: dict[str, Any], elapsed_time: float) -> float:
    """
    Return the second of the stream the listener hears, from the position of the player.

    :param data: The data of the stream details of the playing radio stream.
    :param elapsed_time: The position the player reports.
    """
    # some players (Sonos) start their count at 0 again when a new title reaches them,
    # so the seconds played before that are added to what they report
    last_elapsed, offset = data.get(STREAMDETAILS_HEARD_POSITION_KEY, (0.0, 0.0))
    if elapsed_time < last_elapsed - PLAYER_POSITION_RESET_SECONDS:
        offset += last_elapsed - elapsed_time
    data[STREAMDETAILS_HEARD_POSITION_KEY] = (elapsed_time, offset)
    return float(elapsed_time + offset)


def _start_again_on_new_buffer(streamdetails: StreamDetails, data: dict[str, Any]) -> None:
    """
    Forget the positions of an earlier buffer when the stream got a new one.

    :param streamdetails: The stream details of the playing radio stream.
    :param data: The data of these stream details.
    """
    # a stream played again reuses its stream details with a new buffer that counts from
    # 0, and the player starts at 0 too: that is no count started anew by the player
    buffer = streamdetails.buffer
    if not isinstance(buffer, AudioBuffer):
        return
    known_buffer = data.get(STREAMDETAILS_INBAND_TITLE_BUFFER_KEY)
    if known_buffer is not None and known_buffer() is buffer:
        return
    data[STREAMDETAILS_INBAND_TITLE_BUFFER_KEY] = weakref.ref(buffer)
    data.pop(STREAMDETAILS_HEARD_POSITION_KEY, None)
    if pending := data.get(STREAMDETAILS_PENDING_INBAND_TITLES_KEY):
        pending.clear()
