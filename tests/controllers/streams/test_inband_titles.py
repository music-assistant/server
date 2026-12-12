"""Tests for handing the in-band title of a radio stream to its provider once it is heard."""

from __future__ import annotations

from unittest.mock import Mock, patch

from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.controllers.streams.inband_titles import (
    INBAND_TITLE_MAX_LEAD_SECONDS,
    apply_heard_inband_title,
    record_inband_title,
)

FIRST = "Fatboy Slim - Right Here, Right Now"
SECOND = "Daft Punk - One More Time"


def _stream_details(read_position: int | None) -> StreamDetails:
    """Return a radio stream whose reader is at this position, without a buffer for None."""
    buffer = None
    if read_position is not None:
        # a station sends a burst when the stream opens, so the reader starts far ahead
        buffer = Mock(spec=AudioBuffer, first_buffered_chunk=0, seconds_available=read_position)
    return StreamDetails(
        item_id="radio1",
        provider="test",
        audio_format=AudioFormat(content_type=ContentType.MP3, channels=2),
        media_type=MediaType.RADIO,
        stream_type=StreamType.ICY,
        path="http://example.invalid/stream",
        duration=0,
        data={STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True},
        buffer=buffer,
    )


def _title(streamdetails: StreamDetails) -> str | None:
    """Return the in-band title the provider sees."""
    assert streamdetails.data is not None
    title: str | None = streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_KEY)
    return title


def test_title_waits_until_playback_reaches_it() -> None:
    """A title read ahead of the listener is handed over when playback reaches it."""
    streamdetails = _stream_details(read_position=27)

    assert record_inband_title(streamdetails, FIRST) == "27s"

    assert not apply_heard_inband_title(streamdetails, 10)
    assert _title(streamdetails) is None
    assert apply_heard_inband_title(streamdetails, 27)
    assert _title(streamdetails) == FIRST


def test_title_read_after_playback_moved_on_waits_for_its_position() -> None:
    """A title read minutes into the stream waits for its place, not for the read-ahead alone."""
    streamdetails = _stream_details(read_position=27)
    assert streamdetails.buffer is not None
    # five minutes in, the buffer dropped the 300 seconds the player read already
    streamdetails.buffer.first_buffered_chunk = 300

    assert record_inband_title(streamdetails, FIRST) == "327s"

    assert not apply_heard_inband_title(streamdetails, 310)
    assert _title(streamdetails) is None
    assert apply_heard_inband_title(streamdetails, 327)
    assert _title(streamdetails) == FIRST


def test_latest_reached_title_wins() -> None:
    """When playback passed several titles at once, the provider gets the latest of them."""
    streamdetails = _stream_details(read_position=27)
    record_inband_title(streamdetails, FIRST)
    assert streamdetails.buffer is not None
    streamdetails.buffer.seconds_available = 40
    record_inband_title(streamdetails, SECOND)

    assert apply_heard_inband_title(streamdetails, 30)
    assert _title(streamdetails) == FIRST
    assert apply_heard_inband_title(streamdetails, 45)
    assert _title(streamdetails) == SECOND
    assert not apply_heard_inband_title(streamdetails, 50)


def test_repeated_title_is_recorded_once() -> None:
    """The stream repeats its title in every metadata block, which waits only once."""
    streamdetails = _stream_details(read_position=27)
    record_inband_title(streamdetails, FIRST)
    assert streamdetails.buffer is not None
    streamdetails.buffer.seconds_available = 28

    assert record_inband_title(streamdetails, FIRST) is None

    apply_heard_inband_title(streamdetails, 27)
    assert _title(streamdetails) == FIRST
    assert record_inband_title(streamdetails, FIRST) is None


def test_title_is_applied_when_playback_never_reports_reaching_it() -> None:
    """A title does not wait forever when the position of the player stays behind."""
    streamdetails = _stream_details(read_position=27)
    with patch("music_assistant.controllers.streams.inband_titles.time.monotonic") as clock:
        clock.return_value = 1000.0
        record_inband_title(streamdetails, FIRST)
        clock.return_value = 1000.0 + INBAND_TITLE_MAX_LEAD_SECONDS - 1
        assert not apply_heard_inband_title(streamdetails, 0)
        clock.return_value = 1000.0 + INBAND_TITLE_MAX_LEAD_SECONDS

        assert apply_heard_inband_title(streamdetails, 0)

    assert _title(streamdetails) == FIRST


def test_title_without_a_buffer_is_handed_over_at_once() -> None:
    """Without a buffer there is no position to wait for, so the title applies at once."""
    streamdetails = _stream_details(read_position=None)

    record_inband_title(streamdetails, FIRST)

    assert _title(streamdetails) == FIRST
    assert not apply_heard_inband_title(streamdetails, 0)


def test_stream_played_again_counts_from_its_new_buffer() -> None:
    """Playing the station again starts the count anew, it is no reset of the player."""
    streamdetails = _stream_details(read_position=61)
    record_inband_title(streamdetails, FIRST)
    assert apply_heard_inband_title(streamdetails, 300)
    # stop and play again: the stream details are reused with a new buffer
    streamdetails.buffer = Mock(spec=AudioBuffer, first_buffered_chunk=0, seconds_available=27)
    apply_heard_inband_title(streamdetails, 0)
    record_inband_title(streamdetails, SECOND)

    assert not apply_heard_inband_title(streamdetails, 10)
    assert _title(streamdetails) == FIRST
    assert apply_heard_inband_title(streamdetails, 27)
    assert _title(streamdetails) == SECOND


def test_title_still_waiting_when_the_stream_plays_again_is_dropped() -> None:
    """A title that waited for a second of the earlier buffer is never heard in the new one."""
    streamdetails = _stream_details(read_position=61)
    record_inband_title(streamdetails, FIRST)
    # stop and play again: the stream details are reused with a new buffer
    streamdetails.buffer = Mock(spec=AudioBuffer, first_buffered_chunk=0, seconds_available=27)

    assert not apply_heard_inband_title(streamdetails, 61)
    assert _title(streamdetails) is None
