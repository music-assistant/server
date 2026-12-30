"""Tests for the stream route when a player takes a track in FLAC as an HLS stream."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, RepeatMode
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import ATTR_SHOWN_AS
from music_assistant.controllers.streams import hls_stream
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.hls_stream import SEGMENT_SUFFIX, HlsStream, encode_silence
from music_assistant.controllers.streams.kept_streams import KeptStreamKey
from music_assistant.models.player_protocol import Delivery, PlayableFormat
from music_assistant.providers.bluesound.player import BluesoundPlayer
from tests.controllers.streams.route_rig import (
    BASE_URL,
    FLAC_16,
    HEADER_SIZE,
    ITEM_ID,
    JOIN_SECONDS,
    PCM_16,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    WAV_16,
    CrossfadeQueueRig,
    Download,
    ManualMonotonicTime,
    SingleItemRig,
    answered_body,
    decode_fmp4,
    make_mixed_pair,
    make_tone,
    serve_flac_as_hls,
    set_repeat,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.queue_item import QueueItem

pytestmark = pytest.mark.usefixtures("ffmpeg_version_checked")

PLAYLIST_URL = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac/index.m3u8"
# seconds a Sonos speaker waits for a segment before it reports the stream as corrupt
SONOS_SEGMENT_WAIT = 10


async def _hls_rig(seconds: float = 25, *, duration: int = 25) -> SingleItemRig:
    """
    Return a rig with a track whose source was read to its end, for a player that takes HLS.

    :param seconds: Length of the audio of the track.
    :param duration: The duration of the track as its provider gives it.
    """
    rig = SingleItemRig(make_tone(seconds), duration=duration, output_format=FLAC_16)
    serve_flac_as_hls(rig.ctrl, rig.player)
    await rig.decode()
    return rig


async def _realtime_rig(delivered: int, paced: asyncio.Semaphore | None = None) -> SingleItemRig:
    """
    Return a rig with a track of a source at playback pace, for a player that takes HLS.

    The source delivered the first seconds of the track and delivers no more for now. An
    encode that starts past them gets the source opened there, as the audio buffer of such a
    source does, and that source delivers at once.

    :param delivered: Seconds of audio the source delivered.
    :param paced: Lets the source that is opened past them deliver at playback pace instead: a
        second at once, and then a second each time the test releases it.
    """
    rig = SingleItemRig(make_tone(60), duration=60, output_format=FLAC_16)
    serve_flac_as_hls(rig.ctrl, rig.player)
    assert rig.queue_item.streamdetails is not None
    rig.queue_item.streamdetails.is_realtime = True
    second = rig.pcm_format.pcm_sample_size
    for start in range(0, delivered * second, second):
        await rig.buffer._put(rig.pcm[start : start + second])

    async def _opened_at(seek_position_ms: int) -> AsyncGenerator[bytes]:
        audio = rig.pcm[seek_position_ms * second // 1000 :]
        for start in range(0, len(audio), second):
            if paced is not None and start:
                await paced.acquire()
            yield audio[start : start + second]

    def _item_stream(
        queue_item: QueueItem, pcm_format: AudioFormat, seek_position_ms: int, **kwargs: Any
    ) -> AsyncGenerator[bytes]:
        if seek_position_ms // 1000 <= delivered:
            return rig._item_stream(queue_item, pcm_format, seek_position_ms, **kwargs)
        return _opened_at(seek_position_ms)

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_item_stream)
    return rig


def _request(
    part: str,
    *,
    item_id: str = ITEM_ID,
    method: str = "GET",
    queue_index: int | None = None,
    connected: bool = True,
) -> web.Request:
    """
    Build a request of the player for a part of the HLS stream of a track.

    :param part: The playlist, the init segment or a segment, with the query its playlist
        gives it.
    :param item_id: The queue item id of the track.
    :param method: The method of the request.
    :param queue_index: The queue position the url names the item by, None for its id.
    :param connected: Whether the player still holds the connection.
    """
    download = Download()
    item = f"pos/{queue_index}" if queue_index is not None else item_id
    match_info = {
        "session_id": SESSION_ID,
        "queue_id": QUEUE_ID,
        "player_id": PLAYER_ID,
        "fmt": "flac",
        "hls_part": part.partition("?")[0],
    }
    if queue_index is None:
        match_info["queue_item_id"] = item_id
    else:
        match_info["queue_index"] = str(queue_index)
    request = make_mocked_request(
        method,
        f"/single/{SESSION_ID}/{QUEUE_ID}/{item}/{PLAYER_ID}.flac/{part}",
        match_info=match_info,
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )
    if not connected:
        download.hang_up()
    request["download"] = download
    return request


async def _fetch(ctrl: MagicMock, part: str, **kwargs: object) -> web.StreamResponse:
    """
    Let the player fetch a part of the HLS stream of a track, and return the response.

    :param ctrl: The mocked streams controller of a rig.
    :param part: The playlist, the init segment or a segment.
    :param kwargs: What else makes the request, see `_request`.
    """
    request = _request(part, **kwargs)  # type: ignore[arg-type]
    return await StreamsController.serve_queue_item_stream(ctrl, request)


async def _release(ctrl: MagicMock, current_session_id: str | None = None) -> None:
    """
    Release the HLS streams of the queue, and wait until their encodes have ended.

    :param ctrl: The mocked streams controller of a rig.
    :param current_session_id: The session the queue plays in now.
    """
    streams = [hls for files in ctrl._hls_streams._streams.values() for hls in files.values()]
    ctrl.release_queue_streams(QUEUE_ID, current_session_id)
    for hls in streams:
        await asyncio.gather(*hls._tasks)


def _target_duration(playlist: web.StreamResponse) -> int:
    """
    Return the seconds of audio in a segment, as a playlist a player fetched gives them.

    :param playlist: The response with the playlist.
    """
    text = answered_body(playlist).decode()
    return int(text.split("#EXT-X-TARGETDURATION:")[1].split("\n")[0])


def _hls_stream(rig: SingleItemRig) -> HlsStream:
    """
    Return the HLS stream the player fetches the track as.

    :param rig: The rig.
    """
    hls = rig.ctrl._hls_streams.get(PLAYER_ID, KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0))
    assert isinstance(hls, HlsStream)
    return hls


async def test_a_track_goes_out_as_hls_where_the_player_takes_its_codec_as_hls() -> None:
    """The first request for its audio settles the choice for the session, as for a file."""
    rig = await _hls_rig()

    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC) == Delivery.HLS
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) is None
    assert (
        rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC, FLAC_16)
        == Delivery.HLS
    )
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) == Delivery.HLS
    assert rig.ctrl.serves_in_parts(rig.player, rig.queue_item)
    assert not rig.ctrl.serves_as_file(rig.player, rig.queue_item, ContentType.FLAC)
    # what comes to light later does not change what the player was handed
    rig.queue_item.extra_attributes["playback_speed"] = 1.5
    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC) == Delivery.HLS


@pytest.mark.parametrize("change", ["no duration", "another speed", "a source that can not seek"])
async def test_an_item_without_a_length_to_declare_goes_out_as_a_live_hls_stream(
    change: str,
) -> None:
    """HLS with a length asks of an item what a file does, apart from the codec."""
    rig = await _hls_rig()
    streamdetails = rig.queue_item.streamdetails
    assert streamdetails is not None
    if change == "no duration":
        rig.queue_item.duration = None
    elif change == "another speed":
        rig.queue_item.extra_attributes["playback_speed"] = 1.5
    else:
        streamdetails.allow_seek = False

    assert (
        rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC, FLAC_16)
        == Delivery.STREAM
    )
    # live from here on
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) == Delivery.STREAM
    assert not rig.ctrl.serves_in_parts(rig.player, rig.queue_item)
    # the live stream waits for the player while it pauses
    assert rig.ctrl.pauses_in_place(rig.player, rig.queue_item)


@pytest.mark.parametrize(
    ("playback_speed", "delivery"), [(1.0, Delivery.HLS), (1.5, Delivery.STREAM)]
)
async def test_the_fade_in_of_a_resume_gives_way_to_hls_with_its_length(
    playback_speed: float, delivery: Delivery
) -> None:
    """An item that can go out with its length does so without its fade-in; a live one keeps it."""
    rig = await _hls_rig()
    streamdetails = rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.fade_in = True
    rig.queue_item.extra_attributes["playback_speed"] = playback_speed

    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC) == delivery
    # a probe settles nothing
    assert streamdetails.fade_in
    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC, FLAC_16) == delivery
    assert streamdetails.fade_in is (delivery == Delivery.STREAM)


@pytest.mark.parametrize("change", ["a radio station", "a player that does not take HLS"])
async def test_an_item_that_is_no_hls_stream_with_its_length_settles_nothing(change: str) -> None:
    """A radio station goes out live, and is paused in by a stop; FLAC without HLS is a stream."""
    rig = await _hls_rig()
    if change == "a radio station":
        rig.queue_item.media_item = MagicMock(media_type=MediaType.RADIO)
    else:
        rig.player.playable_formats = [PlayableFormat(ContentType.FLAC, (44100,), (16,))]

    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC) == Delivery.STREAM
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) is None
    assert not rig.ctrl.pauses_in_place(rig.player, rig.queue_item)


@pytest.mark.parametrize("takes_hls", [True, False])
async def test_a_sound_effect_as_a_live_hls_stream_waits_for_its_player(takes_hls: bool) -> None:
    """A sound effect, such as an AI Radio clip, is resumed by a player that gets it as HLS."""
    rig = await _hls_rig()
    rig.queue_item.media_item = MagicMock(media_type=MediaType.SOUND_EFFECT)
    if not takes_hls:
        rig.player.playable_formats = [PlayableFormat(ContentType.FLAC, (44100,), (16,))]

    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.FLAC) == Delivery.STREAM
    assert rig.ctrl.pauses_in_place(rig.player, rig.queue_item) is takes_hls


async def test_a_codec_without_declared_deliveries_goes_by_the_traits_of_the_player() -> None:
    """A WAV of a player that fetches files is a file, also next to FLAC as HLS."""
    rig = await _hls_rig()

    assert rig.ctrl.item_delivery(rig.player, rig.queue_item, ContentType.WAV) == Delivery.FILE


async def test_the_url_of_an_hls_item_is_its_playlist() -> None:
    """A Sonos speaker goes by the extension of a url: it ends in .m3u8."""
    rig = await _hls_rig()
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )

    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == PLAYLIST_URL
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media, queue_index=3) == (
        f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/pos/3/{PLAYER_ID}.flac/index.m3u8"
    )
    # an item without a length to declare goes out as a live HLS stream
    rig.queue_item.duration = None
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == PLAYLIST_URL
    # the url settles nothing: the first request for the audio does
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) is None
    # FLAC that the player also takes as a stream goes out as one
    rig.player.playable_formats = [
        PlayableFormat(ContentType.FLAC, (44100,), (16,), (Delivery.HLS, Delivery.STREAM))
    ]
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == PLAYLIST_URL.removesuffix(
        "/index.m3u8"
    )


async def test_a_player_fetches_the_playlist_the_init_segment_and_the_segments() -> None:
    """The segments decode to the audio of the track, cut from one encode."""
    rig = await _hls_rig()

    playlist = await _fetch(rig.ctrl, "index.m3u8")
    init = await _fetch(rig.ctrl, "init.mp4")
    segments = [await _fetch(rig.ctrl, "0.m4s")]
    # the run plays between the requests for its segments
    assert rig.ctrl._active_output_streams == 1
    segments += [await _fetch(rig.ctrl, f"{index}.m4s") for index in (1, 2)]

    assert playlist.status == 200
    assert playlist.content_type == "application/vnd.apple.mpegurl"
    assert answered_body(playlist).decode() == _hls_stream(rig).playlist()
    assert _hls_stream(rig).segment_count == 3
    assert init.content_type == "audio/mp4"
    assert answered_body(init) == (await encode_silence(FLAC_16))[0]
    assert all(segment.content_type == "audio/mp4" for segment in segments)
    audio = await decode_fmp4(
        answered_body(init) + b"".join(answered_body(segment) for segment in segments)
    )
    assert audio == rig.pcm
    assert rig.encodes == 1
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(QUEUE_ID, ITEM_ID)
    rig.ctrl._queue_stream_requests.mark_served_to_end.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) == Delivery.HLS
    # a seek by the queue goes to the player's own seek, as in a file
    assert rig.ctrl.sent_in_parts(QUEUE_ID, ITEM_ID)
    await _release(rig.ctrl)
    assert rig.ctrl._active_output_streams == 0


async def test_an_hls_stream_with_its_length_gets_no_live_dsp_stage() -> None:
    """It keeps the segments it encoded, so a DSP change restarts its session instead."""
    rig = await _hls_rig()

    await _fetch(rig.ctrl, "index.m3u8")
    await _fetch(rig.ctrl, "0.m4s")

    assert rig.ctrl.audio.select_pcm_format.call_args.kwargs["dsp_stage"] is False
    call = rig.ctrl.audio.get_live_dsp_stream.call_args
    assert call.args[3] == (QUEUE_ID, SESSION_ID, ITEM_ID)
    assert call.kwargs["allow_stage"] is False
    await _release(rig.ctrl)


async def test_every_part_allows_any_origin() -> None:
    """A Cast receiver fetches the parts from the web page of its app."""
    rig = await _hls_rig()

    parts = [await _fetch(rig.ctrl, part) for part in ("index.m3u8", "init.mp4", "0.m4s")]

    assert all(part.headers["Access-Control-Allow-Origin"] == "*" for part in parts)
    await _release(rig.ctrl)


async def test_every_part_names_the_item() -> None:
    """A Bluesound player shows the title it reads from the playlist response."""
    rig = await _hls_rig()
    rig.queue_item.name = "Artist - Title"

    parts = [await _fetch(rig.ctrl, part) for part in ("index.m3u8", "init.mp4", "0.m4s")]

    assert all(part.headers["icy-name"] == "Artist - Title" for part in parts)

    rig.queue_item.extra_attributes[ATTR_SHOWN_AS] = "Music Quiz"
    playlist = await _fetch(rig.ctrl, "index.m3u8")

    assert playlist.headers["icy-name"] == "Music Quiz"
    await _release(rig.ctrl)


async def test_a_probe_of_a_segment_gets_no_audio() -> None:
    """A HEAD request for a segment is answered without an encode."""
    rig = await _hls_rig()

    resp = await _fetch(rig.ctrl, "1.m4s", method="HEAD")

    assert resp.status == 200
    assert resp.headers["Content-Type"] == "audio/mp4"
    assert rig.encodes == 0


@pytest.mark.parametrize(
    "part",
    ["3.m4s", "init.mp4"],
    ids=["a segment the playlist does not list", "a live stream that is not there"],
)
async def test_a_part_that_is_not_there_is_refused(part: str) -> None:
    """A segment past the playlist, or the url of a position whose item has no end, is a 404."""
    rig = await _hls_rig()
    if part == "init.mp4":
        rig.queue_item.duration = None

    with pytest.raises(web.HTTPNotFound):
        await _fetch(rig.ctrl, part, queue_index=0)


async def test_a_queue_position_that_holds_an_item_in_no_hls_codec_is_refused() -> None:
    """The url of a position whose item goes out in a codec HLS does not carry is a 404."""
    rig = await _hls_rig()
    rig.ctrl.audio.get_output_format = AsyncMock(
        return_value=AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16)
    )

    with pytest.raises(web.HTTPNotFound, match="can not be served as HLS"):
        await _fetch(rig.ctrl, "init.mp4", queue_index=0)

    assert rig.encodes == 0


async def test_a_player_that_left_while_its_segment_was_held_gets_nothing() -> None:
    """No encode starts for a request whose player hung up."""
    rig = await _hls_rig()

    with pytest.raises(web.HTTPNotFound, match="The player left before it got segment 1"):
        await _fetch(rig.ctrl, "1.m4s", connected=False)

    assert rig.encodes == 0


async def test_a_segment_answer_that_breaks_off_is_logged() -> None:
    """An answer to a segment that breaks off is logged, one that goes out in full is not."""
    rig = await _hls_rig()
    segment = bytes(1000)
    full, cut = _request("0.m4s"), _request("1.m4s")
    cut["download"].writer.write_eof.side_effect = ConnectionResetError("Connection lost")

    await StreamsController._send_segment(rig.ctrl, full, {}, segment)
    rig.ctrl.logger.debug.assert_not_called()
    await StreamsController._send_segment(rig.ctrl, cut, {}, segment)

    full["download"].writer.write_eof.assert_awaited_once_with(segment)
    message, path, size, _, error = rig.ctrl.logger.debug.call_args.args
    assert message.startswith("The answer to %s (%s bytes) broke off")
    assert (path, size) == (cut.path, len(segment))
    assert isinstance(error, ConnectionResetError)


async def test_a_segment_whose_audio_fails_is_refused_and_logged() -> None:
    """The log names the item and the player, and the reason at the bottom of the chain."""
    rig = await _hls_rig()
    error = AudioError("Error while feeding audio to FFmpeg")
    error.__cause__ = AudioError("Spotify would not play spotify:track:aaa")

    with (
        patch.object(HlsStream, "segment", AsyncMock(side_effect=error)),
        pytest.raises(web.HTTPNotFound, match="No audio for segment 0"),
    ):
        await _fetch(rig.ctrl, "0.m4s")

    logged = rig.ctrl.logger.error.call_args.args
    assert logged == (
        "Error streaming QueueItem %s (%s) to %s: %s",
        rig.queue_item.name,
        rig.queue_item.uri,
        rig.player.display_name,
        error.__cause__,
    )
    await _release(rig.ctrl)


async def test_the_hls_streams_of_a_session_go_when_the_queue_moves_past_it() -> None:
    """A released HLS stream ends its encode, as a file does."""
    rig = await _hls_rig()
    await _fetch(rig.ctrl, "0.m4s")
    hls = _hls_stream(rig)
    assert hls.in_use

    await _release(rig.ctrl, "another session")

    assert rig.ctrl._hls_streams._streams == {}
    assert not hls.in_use


async def test_a_play_from_a_position_keeps_its_stream_when_its_repeat_loads() -> None:
    """The parts of a play from 10 s name its stream, also once the repeat that follows has one."""
    rig = SingleItemRig(make_tone(30), duration=30, output_format=FLAC_16, seek_position=10)
    serve_flac_as_hls(rig.ctrl, rig.player)
    set_repeat(rig, RepeatMode.ONE, crossfade=False)
    await rig.decode()
    second = rig.pcm_format.pcm_sample_size
    playlist = answered_body(await _fetch(rig.ctrl, "index.m3u8")).decode()
    init = answered_body(await _fetch(rig.ctrl, "init.mp4?start=10"))
    await _fetch(rig.ctrl, "0.m4s?start=10")
    # the repeat that follows is loaded from the start of the track, and its playlist fetched
    rig.queue_item.streamdetails.seek_position = 0  # type: ignore[union-attr]
    repeat = answered_body(await _fetch(rig.ctrl, "index.m3u8")).decode()

    segment = answered_body(await _fetch(rig.ctrl, "1.m4s?start=10"))
    first = answered_body(await _fetch(rig.ctrl, "0.m4s"))

    assert await decode_fmp4(init + segment) == rig.pcm[20 * second :]
    assert await decode_fmp4(init + first) == rig.pcm[: 10 * second]
    assert '#EXT-X-MAP:URI="init.mp4?start=10"' in playlist
    assert "\n1.m4s?start=10\n" in playlist
    # a stream from the start of the item lists its parts as it always did
    assert "?" not in repeat
    assert repeat.count(SEGMENT_SUFFIX) == 3
    await _release(rig.ctrl)


async def test_the_playlist_of_the_first_round_stays_that_of_the_play_its_player_is_in() -> None:
    """
    A speaker that reads the playlist of a play from 10 s again gets that play's.

    The next round of the repeat names a round of its own and gets the track from its start, as
    a playlist url that names no round does.
    """
    rig = SingleItemRig(make_tone(30), duration=30, output_format=FLAC_16, seek_position=10)
    serve_flac_as_hls(rig.ctrl, rig.player)
    set_repeat(rig, RepeatMode.ONE, crossfade=False)
    await rig.decode()
    first = answered_body(await _fetch(rig.ctrl, "index.m3u8?round=0")).decode()
    await _fetch(rig.ctrl, "0.m4s?start=10")
    # the repeat that follows is loaded from the start of the track, while the queue keeps the
    # start of the play that runs
    rig.queue_item.streamdetails.seek_position = 0  # type: ignore[union-attr]
    rig.queue_data.queue.current_item = rig.queue_item
    rig.running_play_start = 10

    again = answered_body(await _fetch(rig.ctrl, "index.m3u8?round=0")).decode()
    repeat = answered_body(await _fetch(rig.ctrl, "index.m3u8?round=1")).decode()
    unnamed = answered_body(await _fetch(rig.ctrl, "index.m3u8")).decode()

    assert again == first
    assert again.count(SEGMENT_SUFFIX) == 2
    assert "\n1.m4s?start=10\n" in again
    assert "?" not in repeat
    assert repeat.count(SEGMENT_SUFFIX) == 3
    assert unnamed == repeat
    await _release(rig.ctrl)


async def test_a_part_of_a_stream_that_is_gone_gets_the_stream_from_the_start_of_the_item() -> None:
    """A part only names the stream it belongs to: a player can not have one made from it."""
    rig = SingleItemRig(make_tone(30), duration=30, output_format=FLAC_16, seek_position=0)
    serve_flac_as_hls(rig.ctrl, rig.player)
    await rig.decode()
    second = rig.pcm_format.pcm_sample_size

    segment = answered_body(await _fetch(rig.ctrl, "1.m4s?start=10"))

    init = answered_body(await _fetch(rig.ctrl, "init.mp4?start=10"))
    assert await decode_fmp4(init + segment) == rig.pcm[10 * second : 20 * second]
    (key,) = rig.ctrl._hls_streams._streams[PLAYER_ID]
    assert key.start_position == 0
    assert rig.ctrl._hls_streams.get(PLAYER_ID, key).segment_count == 3
    await _release(rig.ctrl)


async def test_parts_that_name_starts_no_stream_has_make_no_streams_of_their_own() -> None:
    """Every part from a start no stream has goes to the one stream from the start of the item."""
    rig = await _hls_rig()
    starts = ["5", "10", "15", "30", "9" * 400, "-5", "abc", "", "1.5"]

    for start in starts:
        assert (await _fetch(rig.ctrl, f"0.m4s?start={start}")).status == 200
    assert (await _fetch(rig.ctrl, "init.mp4?start=20")).status == 200

    (key,) = rig.ctrl._hls_streams._streams[PLAYER_ID]
    assert key.start_position == 0
    await _release(rig.ctrl)


async def test_an_episode_waits_for_the_length_of_its_source_once() -> None:
    """The first request for the HLS stream of an episode fixes its length: only it waits."""
    rig = SingleItemRig(
        make_tone(12), duration=12, output_format=FLAC_16, media_type=MediaType.PODCAST_EPISODE
    )
    serve_flac_as_hls(rig.ctrl, rig.player)
    rig.ctrl.audio.get_audio_buffer = AsyncMock(return_value=rig.buffer)

    await rig.ctrl._wait_for_source_length(_request("index.m3u8"), rig.player, rig.queue_item)
    rig.ctrl._hls_streams.add(
        PLAYER_ID, KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0), MagicMock()
    )
    await rig.ctrl._wait_for_source_length(_request("0.m4s"), rig.player, rig.queue_item)

    rig.ctrl.audio.get_audio_buffer.assert_awaited_once()


@pytest.mark.parametrize("realtime", [False, True], ids=["read ahead", "at playback pace"])
async def test_a_mixed_track_is_cut_into_segments_from_its_mixes(
    realtime: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track with crossfade is the same audio as its file: both are cut from its mixes."""
    clock = ManualMonotonicTime()
    monkeypatch.setattr(hls_stream, "time", clock)
    tracks = make_mixed_pair(PCM_16, JOIN_SECONDS + 0.37)

    async def _rig(output_format: AudioFormat) -> CrossfadeQueueRig:
        rig = CrossfadeQueueRig(
            tracks,
            output_format=output_format,
            pcm_format=PCM_16,
            crossfade_mode=CrossfadeMode.STANDARD_CROSSFADE,
        )
        await rig.decode()
        return rig

    with patch(
        "music_assistant.controllers.streams.controller.output_pacing_args", return_value=[]
    ):
        file_rig = await _rig(WAV_16)
        _, file = await file_rig.fetch("a")
    hls_rig = await _rig(FLAC_16)
    serve_flac_as_hls(hls_rig.ctrl, hls_rig.player)
    streamdetails = hls_rig.items["a"].streamdetails
    assert streamdetails is not None
    streamdetails.is_realtime = realtime

    playlist = await _fetch(hls_rig.ctrl, "index.m3u8", item_id="a")
    init = answered_body(await _fetch(hls_rig.ctrl, "init.mp4", item_id="a"))
    segments = []
    for index in range(answered_body(playlist).decode().count(".m4s")):
        segments.append(answered_body(await _fetch(hls_rig.ctrl, f"{index}.m4s", item_id="a")))
        # the player plays each segment while it fetches the next
        clock.now += _target_duration(playlist)

    hls = hls_rig.ctrl._hls_streams.get(PLAYER_ID, KeptStreamKey(SESSION_ID, QUEUE_ID, "a", 0))
    assert isinstance(hls, HlsStream)
    assert hls.mix is not None
    assert hls.segment_seconds == (2 if realtime else 10)
    assert await decode_fmp4(init + b"".join(segments)) == file[HEADER_SIZE:]
    assert hls_rig.passes == [None]
    await _release(hls_rig.ctrl)


@pytest.mark.parametrize(("needs_short", "seconds"), [(True, 2), (False, 10)])
async def test_a_player_that_needs_short_segments_gets_them_of_every_source(
    needs_short: bool, seconds: int
) -> None:
    """A track that is read ahead goes out in short segments to a player that needs those."""
    rig = await _hls_rig(25)
    rig.player.needs_short_hls_segments = needs_short

    playlist = await _fetch(rig.ctrl, "index.m3u8")
    init = answered_body(await _fetch(rig.ctrl, "init.mp4"))
    segment = answered_body(await _fetch(rig.ctrl, "1.m4s"))

    assert _target_duration(playlist) == seconds
    second = rig.pcm_format.pcm_sample_size
    assert await decode_fmp4(init + segment) == rig.pcm[seconds * second : 2 * seconds * second]
    await _release(rig.ctrl)


@pytest.mark.parametrize("sample_rate", [44100, 96000, 192000])
async def test_a_bluesound_player_gets_short_segments_in_every_sample_rate(
    sample_rate: int,
) -> None:
    """A track goes out in short segments to a Bluesound player, whatever its sample rate."""
    rig = SingleItemRig(
        b"",
        duration=25,
        pcm_format=AudioFormat(
            content_type=ContentType.PCM_S24LE, sample_rate=sample_rate, bit_depth=24
        ),
        output_format=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=24
        ),
    )
    serve_flac_as_hls(rig.ctrl, rig.player)
    bluesound = BluesoundPlayer.__new__(BluesoundPlayer)
    rig.player.needs_short_hls_segments = bluesound.needs_short_hls_segments

    playlist = await _fetch(rig.ctrl, "index.m3u8")

    assert _target_duration(playlist) == 2
    await _release(rig.ctrl)


async def test_the_first_segment_of_a_source_at_playback_pace_needs_a_few_seconds() -> None:
    """A speaker gets the first segment of a just-in-time source once it delivered 3 seconds."""
    rig = await _realtime_rig(3)

    # the speaker plays it from its start: it does not wait for the segment after it
    segment = await asyncio.wait_for(_fetch(rig.ctrl, "0.m4s"), SONOS_SEGMENT_WAIT)

    init = await _fetch(rig.ctrl, "init.mp4")
    second = rig.pcm_format.pcm_sample_size
    assert await decode_fmp4(answered_body(init) + answered_body(segment)) == rig.pcm[: 2 * second]
    assert _target_duration(await _fetch(rig.ctrl, "index.m3u8")) == 2
    await _release(rig.ctrl)


async def test_a_seek_past_a_source_at_playback_pace_does_not_wait_for_the_encode_that_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker that seeks ahead of what the source delivered gets the source opened there."""
    clock = ManualMonotonicTime()
    monkeypatch.setattr(hls_stream, "time", clock)
    # the speaker played nine seconds of the 21 the source delivered, and seeks to 30 seconds
    rig = await _realtime_rig(21)
    seconds = _target_duration(await _fetch(rig.ctrl, "index.m3u8"))
    await _fetch(rig.ctrl, "0.m4s")
    clock.now += 9

    segment = await asyncio.wait_for(_fetch(rig.ctrl, f"{30 // seconds}.m4s"), SONOS_SEGMENT_WAIT)

    init = answered_body(await _fetch(rig.ctrl, "init.mp4"))
    second = rig.pcm_format.pcm_sample_size
    assert (
        await decode_fmp4(init + answered_body(segment))
        == rig.pcm[30 * second : (30 + seconds) * second]
    )
    # a new encode from a second before the segment, in place of the one that waited
    assert rig.encodes == 2
    assert rig.ctrl.audio.get_queue_item_stream.call_args.kwargs["seek_position_ms"] == 29000
    assert rig.buffer.users == ()
    await _release(rig.ctrl)


async def test_a_seek_past_a_source_at_playback_pace_keeps_the_next_segment_in_hand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker that seeks into the middle of a segment gets it once the next one is there."""
    clock = ManualMonotonicTime()
    monkeypatch.setattr(hls_stream, "time", clock)
    passes = asyncio.Semaphore(0)
    rig = await _realtime_rig(21, passes)
    await _fetch(rig.ctrl, "0.m4s")
    clock.now += 9
    # the speaker seeks to 41 seconds: the source opens a second before segment 20, and
    # delivers it and the second after it
    asked = asyncio.ensure_future(_fetch(rig.ctrl, "20.m4s"))
    for _ in range(3):
        passes.release()

    done, _ = await asyncio.wait({asked}, timeout=1)
    assert not done
    # the source delivers segment 21, and then nothing more for now
    for _ in range(2):
        passes.release()
    segment = await asyncio.wait_for(asked, SONOS_SEGMENT_WAIT)
    following = await asyncio.wait_for(_fetch(rig.ctrl, "21.m4s"), 1)

    init = answered_body(await _fetch(rig.ctrl, "init.mp4"))
    second = rig.pcm_format.pcm_sample_size
    audio = await decode_fmp4(init + answered_body(segment) + answered_body(following))
    assert audio == rig.pcm[40 * second : 44 * second]
    assert rig.encodes == 2
    await _release(rig.ctrl)
