"""
Tests for the stream without a length that a queue item goes out as.

A player that takes an item neither as a file nor as an HLS stream gets its audio as one
stream. It runs until the audio ends, the player hangs up or playback moves on to another
session. The queue hears once that the item is loaded, and a player that drops a track before
its end is noted.
"""

from __future__ import annotations

from contextlib import aclosing
from inspect import signature
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.audio_processing import AudioQueueProcessing
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import AudioError

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.constants import PacingProfile, output_pacing_args
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.helpers.audio import get_mime_type
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.webserver import REDACTED_HEADER_VALUE
from tests.controllers.streams.route_rig import (
    ITEM_ID,
    PCM_16,
    PLAYER_ADDRESS,
    QUEUE_ID,
    SESSION_ID,
    WAV_16,
    SingleItemRig,
    no_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator

CHUNK = bytes(range(256)) * 4


def _source(rig: SingleItemRig, after_first: Callable[[], None] | None = None) -> None:
    """
    Let the item's source give three chunks of audio.

    :param rig: The rig whose item the source plays.
    :param after_first: What happens once the first chunk is handed over.
    """

    async def _audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield CHUNK
        if after_first is not None:
            after_first()
        yield CHUNK
        yield CHUNK

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_audio)


async def _encoded(audio_input: AsyncGenerator[bytes], **_kwargs: Any) -> AsyncGenerator[bytes]:
    """Pass the audio to encode on as it is."""
    async with aclosing(audio_input):
        async for chunk in audio_input:
            yield chunk


@pytest.fixture
def rig() -> Iterator[SingleItemRig]:
    """Return a rig of a track for a player that takes it as a stream, without an encoder."""
    rig = SingleItemRig(b"", duration=180)
    rig.player.fetches_files = False
    rig.player.requires_content_length = False
    rig.player.shows_stream_titles = False
    rig.player.player.stop_called = False
    rig.queue_data.queue.overlay_enabled = False
    _source(rig)
    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoded):
        yield rig


async def test_a_stream_runs_to_the_end_of_its_audio(rig: SingleItemRig) -> None:
    """The player gets all of the audio, and the queue hears once that the item is loaded."""
    _resp, body = await rig.fetch()

    assert body == CHUNK * 3
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(QUEUE_ID, ITEM_ID)
    rig.ctrl._queue_stream_requests.mark_served_to_end.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )


async def test_a_stream_names_each_parameter_of_its_format_once(rig: SingleItemRig) -> None:
    """The Content-Type of the stream is the mime type of its format, as it is."""
    resp, _body = await rig.fetch()

    assert resp.headers["Content-Type"] == get_mime_type(WAV_16.output_format_str)


async def test_a_player_that_seeks_on_any_accept_ranges_gets_no_accept_ranges(
    rig: SingleItemRig,
) -> None:
    """A player that would seek on `Accept-Ranges: none` gets its stream without the header."""
    rig.player.omit_accept_ranges_header = True

    resp, body = await rig.fetch()

    assert "Accept-Ranges" not in resp.headers
    assert body == CHUNK * 3


async def test_a_stream_ends_when_playback_moves_on_while_it_plays(rig: SingleItemRig) -> None:
    """The audio of another session is not sent, and the item was not served to its end."""

    def _move_on() -> None:
        rig.queue_data.session_id = "sess2"

    _source(rig, _move_on)

    _resp, body = await rig.fetch()

    assert body == CHUNK
    rig.ctrl.logger.debug.assert_any_call(
        "Ending stream for %s: session %s is no longer current", ITEM_ID, SESSION_ID
    )
    rig.ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


async def test_a_stream_without_any_audio_was_not_served_to_its_end(rig: SingleItemRig) -> None:
    """A source that gives nothing ends the stream, but the player did not get the item."""
    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=lambda **_kwargs: no_audio())

    _resp, body = await rig.fetch()

    assert body == b""
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_not_called()
    rig.ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


async def test_a_stream_counts_as_an_output_stream_while_it_plays(rig: SingleItemRig) -> None:
    """Audio analysis gives way to playback for as long as the audio is sent, and no longer."""
    counted: list[int] = []

    async def _audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        counted.append(rig.ctrl._active_output_streams)
        yield CHUNK

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_audio)

    await rig.fetch()

    assert counted == [1]
    assert rig.ctrl._active_output_streams == 0


async def test_a_failed_stream_to_a_player_that_needs_a_length_is_closed_at_once(
    rig: SingleItemRig,
) -> None:
    """The player is not left waiting for the rest of a length the stream will never reach."""
    rig.player.requires_content_length = True
    rig.ctrl._queue_stream_requests.finish_item_stream = AsyncMock()

    async def _broken_off(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield CHUNK
        raise AudioError("the source broke off")

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_broken_off)

    resp, body = await rig.fetch()

    assert body == CHUNK
    assert not resp.keep_alive
    rig.ctrl._queue_stream_requests.finish_item_stream.assert_not_awaited()
    assert rig.ctrl.logger.error.call_args.args[0] == "Error streaming QueueItem %s (%s) to %s: %s"


async def test_a_probe_does_not_count_as_the_end_of_the_item(rig: SingleItemRig) -> None:
    """Only a request for the audio tells that the player is done with the item when it ends."""
    await rig.fetch(method="HEAD")
    rig.ctrl._queue_stream_requests._ended_item_ids.assert_not_called()

    await rig.fetch()
    rig.ctrl._queue_stream_requests._ended_item_ids.assert_called_once_with(QUEUE_ID, SESSION_ID)


async def test_the_processing_details_of_the_item_name_its_format(rig: SingleItemRig) -> None:
    """The processing details of the item say which format the queue processes it in."""
    await rig.fetch()

    rig.ctrl.audio_processing.update_item_context.assert_called_once_with(
        queue_id=QUEUE_ID,
        session_id=SESSION_ID,
        queue_item_id=ITEM_ID,
        queue_processing=AudioQueueProcessing(pcm_format=PCM_16),
        alters_audio=False,
    )


@pytest.mark.parametrize(
    ("media_type", "is_realtime", "profile"),
    [
        (MediaType.TRACK, False, PacingProfile.BUFFERED),
        (MediaType.TRACK, True, PacingProfile.REALTIME),
        (MediaType.RADIO, False, PacingProfile.RADIO),
    ],
)
async def test_the_encode_for_the_player_runs_through_its_filters_at_the_pace_of_the_source(
    rig: SingleItemRig, media_type: MediaType, is_realtime: bool, profile: PacingProfile
) -> None:
    """The encode gets the filters of the player's output plan and the pacing of the source."""
    streamdetails = rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.media_type = media_type
    streamdetails.is_realtime = is_realtime
    output_plan = MagicMock(filter_params=["volume=0.5"])
    rig.ctrl.audio.get_player_output_plan.return_value = output_plan
    encode = MagicMock(side_effect=_encoded)

    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", encode):
        _resp, body = await rig.fetch()

    assert body == CHUNK * 3
    rig.ctrl.audio.get_player_output_plan.assert_called_once_with(
        protocol_id=rig.player.protocol_id,
        input_format=PCM_16,
        output_format=WAV_16,
        shared_player_ids=rig.player.group_members,
        queue_id=QUEUE_ID,
        session_id=SESSION_ID,
        queue_item_id=ITEM_ID,
    )
    call = signature(get_ffmpeg_stream).bind(*encode.call_args.args, **encode.call_args.kwargs)
    call.apply_defaults()
    expected = {
        "input_format": PCM_16,
        "output_format": WAV_16,
        "filter_params": ["volume=0.5"],
        "chunk_size": None,
        "extra_input_args": output_pacing_args(profile),
        "extra_output_args": None,
    }
    assert {name: call.arguments[name] for name in expected} == expected


async def test_the_log_of_a_request_leaves_out_its_credentials(rig: SingleItemRig) -> None:
    """A request is logged with its headers, apart from the credentials it carries."""
    rig.ctrl.logger.isEnabledFor.side_effect = lambda level: level == VERBOSE_LOG_LEVEL
    request, _download = rig.request(headers={"Authorization": "Bearer secret-token"})

    await StreamsController.serve_queue_item_stream(rig.ctrl, request)

    rig.ctrl.logger.log.assert_any_call(
        VERBOSE_LOG_LEVEL,
        ANY,
        "GET",
        request.path,
        PLAYER_ADDRESS,
        {"Authorization": REDACTED_HEADER_VALUE},
    )


@pytest.mark.parametrize(
    ("case", "noted"),
    [("track", True), ("stopped", False), ("radio", False), ("before_any_audio", False)],
)
async def test_a_player_that_drops_a_track_before_its_end_is_noted(
    rig: SingleItemRig, case: str, noted: bool
) -> None:
    """Only a track the player had audio of, and did not stop itself, counts as dropped."""
    if case == "stopped":
        rig.player.player.stop_called = True
    elif case == "radio":
        streamdetails = rig.queue_item.streamdetails
        assert streamdetails is not None
        streamdetails.media_type = MediaType.RADIO
        streamdetails.duration = None
    request, download = rig.request(wanted=len(CHUNK))
    if case == "before_any_audio":
        download.hang_up()

    await StreamsController.serve_queue_item_stream(rig.ctrl, request)

    warnings = [
        call
        for call in rig.ctrl.logger.warning.call_args_list
        if "disconnected prematurely" in call.args[0]
    ]
    if noted:
        [warning] = warnings
        assert warning.args[1:] == (
            rig.player.display_name,
            ITEM_ID,
            rig.queue_item.uri,
            "ConnectionResetError",
            len(CHUNK),
            None,
        )
    else:
        assert warnings == []


async def test_a_stream_closed_because_playback_moved_on_is_not_noted_as_dropped(
    rig: SingleItemRig,
) -> None:
    """A write that fails after the session moved on is the stream being ended on purpose."""
    request, download = rig.request(wanted=len(CHUNK))
    write = download.writer.write.side_effect

    async def _write(data: bytes) -> None:
        if download.body:
            # the stale response is closed under the player as playback moves on
            rig.queue_data.session_id = "sess2"
        await write(data)

    download.writer.write.side_effect = _write

    await StreamsController.serve_queue_item_stream(rig.ctrl, request)

    assert bytes(download.body) == CHUNK
    assert not any(
        "disconnected prematurely" in call.args[0]
        for call in rig.ctrl.logger.warning.call_args_list
    )
    rig.ctrl.logger.debug.assert_any_call(
        "Ending stream for %s: session %s is no longer current", ITEM_ID, SESSION_ID
    )
