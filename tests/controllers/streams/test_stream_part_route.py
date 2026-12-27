"""
Tests for the routes when a player asks for a stream without a length as a part of a file.

A Cambridge Audio NP30 asks for a radio station or a live source as it asks for a file. Of a
stream in WAV it asks for bytes 0-127999, then for the whole file from byte 0, then for all
that follows the RIFF chunk of its header (from byte 12), and it plays from that last
response. Of a stream in FLAC it asks for bytes 0-127999 and then for the whole file. Each
such request is answered with those bytes of a stream of its own, as a part of a file of a
declared size. Every other request is answered as for any player.
"""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, MediaType, PlaybackState
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.declared_length import asked_stream_part
from music_assistant.controllers.streams.kept_streams import KeptStreams
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.common import pass_live_dsp_through
from tests.controllers.streams.route_rig import Download
from tests.controllers.streams.test_audio_source_route import (
    CONSUMER_ID,
    OWNER_ID,
    _controller,
    _session,
)
from tests.controllers.streams.test_ended_radio_request import (
    ITEM_ID,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    _radio_controller,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession

pytestmark = pytest.mark.usefixtures("virtual_clock")

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
MP3_FORMAT = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16, channels=2)
# twelve hours of MP3 at 320 kbps: the size a stream in it declares
MP3_DECLARED_SIZE = 1_728_000_000
# audio in which every place differs from the places around it
AUDIO = bytes(place % 251 for place in range(600_000))
WAV_FORMAT = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=2)
# 12170 seconds of WAV at 44.1 kHz and 16 bits: the size of the file a part is of, below 2 GiB
WAV_DECLARED_SIZE = 2_146_788_044
# the size of that file for a stream of WAV at 44.1 kHz, by its bit depth
WAV_DECLARED_SIZES = {16: WAV_DECLARED_SIZE, 24: 2_146_964_444}
# FLAC at 44.1 kHz and 16 bits, with the bit rate the format of a stream is resolved with
FLAC_FORMAT = AudioFormat(
    content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2, bit_rate=1054
)
# 16299 seconds at that bit rate: the size an NP30 was seen to ask the whole file with
FLAC_DECLARED_SIZE = 2_147_393_250
# what the NP30 asks of a stream first, in any format
FIRST_BYTES = "bytes=0-127999"
# a size that a test can read up to
SMALL_DECLARED_SIZE = 384_000


class _Encoder:
    """Stands in for the encoder: it writes the audio at the pace of an MP3 stream."""

    def __init__(self, *, endless: bool) -> None:
        """
        Initialize the encoder.

        :param endless: Whether the source goes on after the audio, as a live source does.
        """
        self.starts = 0
        self.closed = 0
        self._endless = endless

    async def run(self, **_kwargs: Any) -> AsyncGenerator[bytes]:
        """Yield the audio in chunks of a quarter of a second."""
        self.starts += 1
        try:
            for start in range(0, len(AUDIO), 10_000):
                yield AUDIO[start : start + 10_000]
                await asyncio.sleep(0.25)
            if self._endless:
                await asyncio.Event().wait()
        finally:
            self.closed += 1


class _FfmpegProcess:
    """Stands in for the ffmpeg process of an encode, which delivers audio without a header."""

    stdin_feeder_exception = None
    returncode = 0
    concat_error = False

    def __init__(self, encoder: _Encoder) -> None:
        """
        Initialize the process.

        :param encoder: The encoder whose audio the process writes.
        """
        self._audio = encoder.run()

    async def __aenter__(self) -> Self:
        """Start the process."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """End the process."""
        await self._audio.aclose()

    def iter_any(self) -> AsyncGenerator[bytes]:
        """Return what the process writes."""
        return self._audio


def _encode_for_real(monkeypatch: pytest.MonkeyPatch, encoder: _Encoder) -> None:
    """
    Let a rig encode for real, with only the ffmpeg process stood in for.

    The encode writes the header of a WAV stream itself, and ffmpeg delivers the audio.

    :param monkeypatch: The fixture that stands in for the ffmpeg process.
    :param encoder: The encoder whose audio the process writes.
    """
    for module in ("controller", "live_sources"):
        monkeypatch.setattr(
            f"music_assistant.controllers.streams.{module}.get_ffmpeg_stream", get_ffmpeg_stream
        )
    monkeypatch.setattr(
        "music_assistant.helpers.ffmpeg.FFMpeg", lambda **_kwargs: _FfmpegProcess(encoder)
    )


def _wav_format(bit_depth: int) -> AudioFormat:
    """
    Return the format of a WAV stream at 44.1 kHz.

    :param bit_depth: The bit depth of the stream.
    """
    return AudioFormat(
        content_type=ContentType.WAV, sample_rate=44100, bit_depth=bit_depth, channels=2
    )


def _wav_header_sizes(body: bytes) -> tuple[int, int]:
    """
    Return the sizes that the plain WAV header at the start of a stream declares.

    :param body: The first bytes of the stream.
    :return: The size of the RIFF chunk and the size of the audio.
    """
    assert body[:4] == b"RIFF"
    assert body[8:16] == b"WAVEfmt "
    assert body[36:40] == b"data"
    return int.from_bytes(body[4:8], "little"), int.from_bytes(body[40:44], "little")


def _wav_data_size_behind_the_riff_chunk(body: bytes) -> int:
    """
    Return the size of the audio that a plain WAV header declares, read from its byte 12 on.

    :param body: The bytes of the stream from byte 12 on.
    """
    assert body[:4] == b"fmt "
    assert body[24:28] == b"data"
    return int.from_bytes(body[28:32], "little")


def _live_source_rig(
    monkeypatch: pytest.MonkeyPatch, *, endless: bool = True
) -> tuple[Any, MagicMock, MagicMock, AudioSourceSession, _Encoder]:
    """
    Build a streams controller that serves a live source as MP3 to a player.

    :param monkeypatch: The fixture that stands in for the encoder.
    :param endless: Whether the source goes on after the audio of the test.
    :return: The controller, the plugin of the source, the protocol of the player, the session
        of the source and the encoder.
    """
    session = _session()
    session.streamdetails = MagicMock()
    ctrl, provider, player, _store = _controller(session)
    player.display_name = "Renderer"
    player.playback_quirks = {PlaybackQuirk.REQUIRES_CONTENT_RANGE}
    player.live_stream_head_start.return_value = None
    player.group_members = []
    ctrl.audio = MagicMock()
    ctrl.audio.select_pcm_format = AsyncMock(return_value=PCM_FORMAT)
    ctrl.audio.get_output_format = AsyncMock(return_value=MP3_FORMAT)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    pass_live_dsp_through(ctrl.audio)
    encoder = _Encoder(endless=endless)
    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.get_ffmpeg_stream", encoder.run
    )
    return ctrl, provider, player, session, encoder


def _wav_live_source_rig(
    monkeypatch: pytest.MonkeyPatch, bit_depth: int, filter_params: list[str]
) -> tuple[Any, MagicMock, AudioSourceSession, _Encoder]:
    """
    Build a streams controller that serves a live source as WAV, with the header of it.

    :param monkeypatch: The fixture that stands in for the ffmpeg process.
    :param bit_depth: The bit depth the source is read and sent in.
    :param filter_params: The filters of the player: with none the audio of the source is
        passed through, with any it is encoded.
    :return: The controller, the protocol of the player, the session of the source and the
        encoder.
    """
    ctrl, _provider, player, session, encoder = _live_source_rig(monkeypatch)
    ctrl.audio.select_pcm_format.return_value = AudioFormat(
        content_type=ContentType.from_bit_depth(bit_depth),
        sample_rate=44100,
        bit_depth=bit_depth,
        channels=2,
    )
    ctrl.audio.get_output_format.return_value = _wav_format(bit_depth)
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=filter_params)
    if not filter_params:
        ctrl.audio.get_audio_source_stream = MagicMock(side_effect=lambda **_kwargs: encoder.run())
    _encode_for_real(monkeypatch, encoder)
    return ctrl, player, session, encoder


async def _fetch_source(
    ctrl: Any,
    session: AudioSourceSession,
    byte_range: str | None,
    *,
    wanted: int | None = None,
    fmt: str = "mp3",
    method: str = "GET",
    titles: bool = False,
) -> tuple[web.StreamResponse, bytes]:
    """
    Let the player fetch the stream of a live source, and return the response and its body.

    :param ctrl: The streams controller.
    :param session: The session of the source.
    :param byte_range: The value of the Range header, if the request has one.
    :param wanted: The bytes after which the player hangs up, None for all it gets.
    :param fmt: The format the url of the stream names.
    :param method: The method of the request.
    :param titles: Whether the player asks for the titles of the source in its stream.
    """
    download = Download(wanted)
    request = make_mocked_request(
        method,
        f"/source/{session.playback_session_id}/{OWNER_ID}/{CONSUMER_ID}.{fmt}",
        headers=({"Icy-MetaData": "1"} if titles else {})
        | ({"Range": byte_range} if byte_range else {}),
        match_info={
            "session_id": session.playback_session_id,
            "source_player_id": OWNER_ID,
            "player_id": CONSUMER_ID,
            "fmt": fmt,
        },
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )
    resp = await ctrl.serve_audio_source_stream(request)
    return resp, bytes(download.body)


def _radio_rig(
    monkeypatch: pytest.MonkeyPatch,
    output_format: AudioFormat = MP3_FORMAT,
    *,
    endless: bool = True,
) -> tuple[Any, MagicMock, _Encoder]:
    """
    Build a streams controller that serves a radio station to a player.

    :param monkeypatch: The fixture that stands in for the encoder.
    :param output_format: The format the station goes out in.
    :param endless: Whether the station goes on after the audio of the test.
    :return: The controller, the protocol of the player and the encoder.
    """
    ctrl = _radio_controller()
    ctrl.audio.get_output_format.return_value = output_format
    ctrl._file_streams = KeptStreams()
    ctrl._hls_streams = KeptStreams()
    ctrl._live_hls_streams = KeptStreams()
    queue_data = ctrl.mass.player_queues.queue_data.return_value
    ctrl.mass.player_queues.queue_data_or_none.return_value = queue_data
    player = ctrl.mass.players.get_output_protocol.return_value
    player.playback_quirks = {PlaybackQuirk.REQUIRES_CONTENT_RANGE}
    encoder = _Encoder(endless=endless)
    monkeypatch.setattr(
        "music_assistant.controllers.streams.controller.get_ffmpeg_stream", encoder.run
    )
    return ctrl, player, encoder


def _show_titles(ctrl: Any, player: MagicMock) -> None:
    """
    Let the player of a radio rig ask for the titles of the station in its stream.

    :param ctrl: The streams controller of the rig.
    :param player: The protocol of the player.
    """
    player.icy_metadata = IcyMetadata.BASIC
    # the station reports no title of its own, so its stream shows its name
    ctrl._audio_analysis = MagicMock()
    ctrl._audio_analysis.shown_stream_metadata.return_value = None


async def _fetch_station(
    ctrl: Any,
    byte_range: str | None,
    *,
    wanted: int | None = None,
    fmt: str = "mp3",
    method: str = "GET",
) -> tuple[web.StreamResponse, bytes]:
    """
    Let the player fetch the stream of the radio station, and return the response and its body.

    :param ctrl: The streams controller.
    :param byte_range: The value of the Range header, if the request has one.
    :param wanted: The bytes after which the player hangs up, None for all it gets.
    :param fmt: The format the url of the stream names.
    :param method: The method of the request.
    """
    download = Download(wanted)
    request = make_mocked_request(
        method,
        f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.{fmt}",
        # the player asks for the titles of the station in its stream
        headers={"Icy-MetaData": "1"} | ({"Range": byte_range} if byte_range else {}),
        match_info={
            "session_id": SESSION_ID,
            "queue_id": QUEUE_ID,
            "queue_item_id": ITEM_ID,
            "player_id": PLAYER_ID,
            "fmt": fmt,
        },
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )
    resp = await StreamsController.serve_queue_item_stream(ctrl, request)
    return resp, bytes(download.body)


async def _released(encoder: _Encoder) -> None:
    """
    Wait until the encodes of the streams that were released have ended, which takes no time.

    :param encoder: The encoder of the rig.
    """
    loop = asyncio.get_running_loop()
    released_at = loop.time()
    while encoder.closed < encoder.starts:
        await asyncio.sleep(0.1)
    assert loop.time() - released_at < 1


def _declare_a_small_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Let the file a part is of declare a size that a test can read up to.

    :param monkeypatch: The fixture that stands in for the declared size.
    """
    monkeypatch.setattr(
        "music_assistant.controllers.streams.declared_length.declared_stream_size",
        lambda _output_format, _max_bytes: SMALL_DECLARED_SIZE,
    )


def _queue_that_decides_for_real(ctrl: Any) -> MagicMock:
    """
    Let the queue of a radio rig decide for real whether it restarts a stream.

    Its player is available and plays the queue.

    :param ctrl: The streams controller of the rig.
    :return: The restart of the queue, which is called once the queue decided to restart.
    """
    queues = ctrl.mass.player_queues
    queue_data = queues.queue_data.return_value
    queue_data.queue.current_item = queue_data.items[0]
    queues._queue_data = {QUEUE_ID: queue_data}
    queues.mass = ctrl.mass
    ctrl.mass.streams = ctrl
    owner = ctrl.mass.players.get_player.return_value
    owner.offline_by_power_control = False
    owner.available = True
    owner.playback_state = PlaybackState.PLAYING
    owner.active_source = QUEUE_ID
    owner.extra_data = {}
    for name in (
        "restart_lost_flow_stream",
        "_lost_flow_stream_restartable",
        "_player_plays_queue",
    ):
        setattr(queues, name, partial(getattr(PlayerQueuesController, name), queues))
    restart: MagicMock = queues._restart_lost_flow_stream
    return restart


def _whole(size: int) -> str:
    """
    Return the range the NP30 asks the whole file with.

    :param size: The size the file declares.
    """
    return f"bytes=0-{size - 1}"


def _behind_the_riff_chunk(size: int) -> str:
    """
    Return the range the NP30 plays a WAV file from: all that follows its RIFF chunk.

    :param size: The size the file declares.
    """
    return f"bytes=12-{size - 1}"


async def _answer(fetch: Awaitable[tuple[web.StreamResponse, bytes]]) -> tuple[Any, ...]:
    """
    Return what a request is answered with: a response with its body, or a refusal.

    :param fetch: The request, as `_fetch_station` or `_fetch_source` makes it.
    :return: The status, the headers other than the date, the declared length and the body.
    """
    try:
        resp, body = await fetch
    except web.HTTPException as refusal:
        resp, body = refusal, b""
    headers = {name: value for name, value in resp.headers.items() if name != "Date"}
    return resp.status, headers, resp.content_length, body


async def test_a_station_in_wav_plays_from_the_requests_of_the_np30(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each of its three requests gets a stream of its own, and the last one plays."""
    ctrl, player, encoder = _radio_rig(monkeypatch, WAV_FORMAT)
    # titles framed into the stream would shift the place of every byte after them
    _show_titles(ctrl, player)
    # a player that plays: a stream it hangs up on is watched, and may restart its queue
    player.player.stop_called = False
    player.needs_poll = False
    player.can_restart_lost_stream = AsyncMock(return_value=True)
    _encode_for_real(monkeypatch, encoder)
    restart = _queue_that_decides_for_real(ctrl)
    grace_ends = partial(
        ctrl._queue_stream_requests._restart_lost_stream_unless_reopened,
        QUEUE_ID,
        SESSION_ID,
        PLAYER_ID,
        ITEM_ID,
    )

    resp, body = await _fetch_station(ctrl, FIRST_BYTES, fmt="wav")

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{WAV_DECLARED_SIZE}"
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["icy-name"] == "Station"
    assert "icy-metaint" not in resp.headers
    assert _wav_header_sizes(body) == (WAV_DECLARED_SIZE - 8, WAV_DECLARED_SIZE - 44)
    assert body[44:] == AUDIO[: 128_000 - 44]
    # the part is whole, so its connection is left as it is
    assert resp.keep_alive
    # the whole file, of which the player reads the start again and hangs up
    resp, body = await _fetch_station(ctrl, _whole(WAV_DECLARED_SIZE), wanted=114_732, fmt="wav")
    assert (resp.status, resp.content_length) == (206, WAV_DECLARED_SIZE)
    assert resp.headers["Content-Range"] == (f"bytes 0-{WAV_DECLARED_SIZE - 1}/{WAV_DECLARED_SIZE}")
    assert body[44:] == AUDIO[: 114_732 - 44]
    assert resp.keep_alive is False
    ctrl.mass.call_later.assert_called_once()
    # and all that follows the RIFF chunk, which starts inside the bytes it holds: no request
    # to continue the stream it lost, but the response it plays from
    plays = asyncio.create_task(
        _fetch_station(ctrl, _behind_the_riff_chunk(WAV_DECLARED_SIZE), wanted=300_000, fmt="wav")
    )
    await asyncio.sleep(1)
    await grace_ends()
    restart.assert_not_called()
    resp, body = await plays
    assert (resp.status, resp.content_length) == (206, WAV_DECLARED_SIZE - 12)
    assert resp.headers["Content-Range"] == (
        f"bytes 12-{WAV_DECLARED_SIZE - 1}/{WAV_DECLARED_SIZE}"
    )
    assert _wav_data_size_behind_the_riff_chunk(body) == WAV_DECLARED_SIZE - 44
    assert body[32:] == AUDIO[: 300_000 - 32]

    # a stream per request, each ended with its request, and the station plays on
    assert (encoder.starts, encoder.closed) == (3, 3)
    assert ctrl._active_output_streams == 0
    assert not ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    ctrl.mass.player_queues.move_past_ended_item.assert_not_called()
    restart.assert_not_called()
    # a player that is gone for good has its queue restart, as with any stream of a station
    await grace_ends()
    restart.assert_called_once()


async def test_a_station_in_flac_is_answered_as_the_np30_asks_for_a_file_in_flac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first bytes and then the whole file from its start, each a stream of its own."""
    ctrl, _player, encoder = _radio_rig(monkeypatch, FLAC_FORMAT)
    restart = _queue_that_decides_for_real(ctrl)

    resp, body = await _fetch_station(ctrl, FIRST_BYTES, fmt="flac")

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{FLAC_DECLARED_SIZE}"
    assert body == AUDIO[:128_000]
    resp, body = await _fetch_station(ctrl, _whole(FLAC_DECLARED_SIZE), wanted=300_000, fmt="flac")
    assert (resp.status, resp.content_length) == (206, FLAC_DECLARED_SIZE)
    assert body == AUDIO[:300_000]
    assert (encoder.starts, encoder.closed) == (2, 2)
    assert not ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    restart.assert_not_called()


async def test_a_live_source_in_wav_plays_from_the_requests_of_the_np30(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each of its three requests selects the source for a stream of its own, and lets it go."""
    ctrl, _player, session, encoder = _wav_live_source_rig(monkeypatch, 16, [])
    provider = ctrl.mass.get_provider.return_value

    resp, body = await _fetch_source(ctrl, session, FIRST_BYTES, wanted=98_348, fmt="wav")

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{WAV_DECLARED_SIZE}"
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert _wav_header_sizes(body) == (WAV_DECLARED_SIZE - 8, WAV_DECLARED_SIZE - 44)
    assert body[44:] == AUDIO[: 98_348 - 44]
    resp, body = await _fetch_source(
        ctrl, session, _whole(WAV_DECLARED_SIZE), wanted=98_348, fmt="wav"
    )
    assert (resp.status, resp.content_length) == (206, WAV_DECLARED_SIZE)
    assert body[44:] == AUDIO[: 98_348 - 44]
    resp, body = await _fetch_source(
        ctrl, session, _behind_the_riff_chunk(WAV_DECLARED_SIZE), wanted=300_000, fmt="wav"
    )
    assert (resp.status, resp.content_length) == (206, WAV_DECLARED_SIZE - 12)
    assert resp.headers["Content-Range"] == (
        f"bytes 12-{WAV_DECLARED_SIZE - 1}/{WAV_DECLARED_SIZE}"
    )
    assert body[32:] == AUDIO[: 300_000 - 32]

    assert (encoder.starts, encoder.closed) == (3, 3)
    assert provider.on_source_selected.await_count == 3
    assert provider.on_source_unselected.await_count == 3
    assert ctrl._active_output_streams == 0


async def test_a_live_source_in_flac_plays_from_the_requests_of_the_np30(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first bytes and then the whole file from its start, which it plays from."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    ctrl.audio.get_output_format.return_value = FLAC_FORMAT
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_source(ctrl, session, FIRST_BYTES, wanted=76_247, fmt="flac")

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{FLAC_DECLARED_SIZE}"
    assert body == AUDIO[:76_247]
    resp, body = await _fetch_source(
        ctrl, session, _whole(FLAC_DECLARED_SIZE), wanted=300_000, fmt="flac"
    )
    assert (resp.status, resp.content_length) == (206, FLAC_DECLARED_SIZE)
    assert resp.headers["Content-Range"] == (
        f"bytes 0-{FLAC_DECLARED_SIZE - 1}/{FLAC_DECLARED_SIZE}"
    )
    assert body == AUDIO[:300_000]
    assert (encoder.starts, encoder.closed) == (2, 2)
    assert provider.on_source_selected.await_count == 2
    assert provider.on_source_unselected.await_count == 2


async def test_a_live_source_asked_again_ends_the_part_that_was_being_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer request takes the source over: the older part ends short and closes."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    older = asyncio.create_task(_fetch_source(ctrl, session, _whole(MP3_DECLARED_SIZE)))
    await asyncio.sleep(1)

    newer, body = await _fetch_source(ctrl, session, _whole(MP3_DECLARED_SIZE), wanted=100_000)
    resp, older_body = await older

    assert body == AUDIO[:100_000]
    assert 0 < len(older_body) < 100_000
    assert resp.keep_alive is False
    assert newer.status == resp.status == 206
    assert (encoder.starts, encoder.closed) == (2, 2)
    assert provider.on_source_selected.await_count == 2
    assert provider.on_source_unselected.await_count == 2


async def test_a_part_of_one_byte_is_answered_as_a_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shortest part a player can ask for is the first byte of the stream."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    source_ctrl, provider, _source_player, session, source_encoder = _live_source_rig(monkeypatch)

    station = await _fetch_station(ctrl, "bytes=0-0")
    source = await _fetch_source(source_ctrl, session, "bytes=0-0")

    for resp, body in (station, source):
        assert (resp.status, resp.content_length) == (206, 1)
        assert resp.headers["Content-Range"] == f"bytes 0-0/{MP3_DECLARED_SIZE}"
        assert body == AUDIO[:1]
        assert resp.keep_alive
    assert (encoder.starts, encoder.closed) == (1, 1)
    assert (source_encoder.starts, source_encoder.closed) == (1, 1)
    assert provider.on_source_selected.await_count == 1
    assert provider.on_source_unselected.await_count == 1


async def test_a_range_with_a_number_too_long_to_read_is_answered_as_a_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number of 5000 digits names no place in a file: the request is one for the stream."""
    ctrl, _player, _encoder = _radio_rig(monkeypatch)
    source_ctrl, provider, _source_player, session, _source_encoder = _live_source_rig(monkeypatch)
    byte_range = f"bytes=0-{'9' * 5000}"

    station, _body = await _fetch_station(ctrl, byte_range, wanted=128_000)
    source, _body = await _fetch_source(source_ctrl, session, byte_range, wanted=128_000)

    assert (station.status, station.content_length) == (200, None)
    assert (source.status, source.content_length) == (200, None)
    # the source played, so it stays on its player
    assert provider.on_source_selected.await_count == 1
    assert provider.on_source_unselected.await_count == 1
    source_ctrl.mass.players.deselect_source.assert_not_awaited()


async def test_what_a_request_asks_for_is_decided_before_its_live_source_is_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request selects its source only once it is known how it is answered."""
    ctrl, provider, _player, session, _encoder = _live_source_rig(monkeypatch)
    selected_before: list[int] = []

    def _decide(request: web.Request, player: MagicMock) -> range | None:
        selected_before.append(provider.on_source_selected.await_count)
        return asked_stream_part(request, player)

    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_sources.asked_stream_part", _decide
    )

    resp, _body = await _fetch_source(ctrl, session, FIRST_BYTES)

    assert resp.status == 206
    assert selected_before == [0]
    assert provider.on_source_selected.await_count == 1


async def test_a_part_has_the_headers_of_its_stream_but_the_one_that_announces_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that asks for titles is told of a part what it is told of the stream."""
    ctrl, player, _encoder = _radio_rig(monkeypatch)
    _show_titles(ctrl, player)
    source_ctrl, _provider, source_player, session, _source_encoder = _live_source_rig(monkeypatch)
    source_player.icy_metadata = IcyMetadata.BASIC

    answers = [
        (
            await _fetch_station(ctrl, None, wanted=128_000),
            await _fetch_station(ctrl, FIRST_BYTES),
        ),
        (
            await _fetch_source(source_ctrl, session, None, wanted=128_000, titles=True),
            await _fetch_source(source_ctrl, session, FIRST_BYTES, titles=True),
        ),
    ]

    for (stream, _stream_body), (part, part_body) in answers:
        assert (stream.status, part.status) == (200, 206)
        # no titles are framed into a part
        assert part_body == AUDIO[:128_000]
        stream_headers = {name.lower(): value for name, value in stream.headers.items()}
        part_headers = {name.lower(): value for name, value in part.headers.items()}
        # the titles go into a stream that has no length, a part has a length and no titles
        assert set(stream_headers) - set(part_headers) == {"icy-metaint", "transfer-encoding"}
        assert set(part_headers) - set(stream_headers) == {
            "accept-ranges",
            "content-range",
            "content-length",
        }
        assert {"icy-name", "icy-description", "icy-version", "icy-logo"} <= set(part_headers)
        for name in set(stream_headers) & set(part_headers) - {"date"}:
            assert part_headers[name] == stream_headers[name]


@pytest.mark.parametrize("fmt", ["mp3", "wav"])
async def test_the_unit_of_a_range_is_read_in_any_case(
    monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    """A player that writes the unit with a capital asks for the same part."""
    ctrl, _player, _encoder = _radio_rig(monkeypatch)
    source_ctrl, _provider, _source_player, session, _source_encoder = _live_source_rig(monkeypatch)

    station, _body = await _fetch_station(ctrl, "Bytes=0-127999", fmt=fmt)
    source, _body = await _fetch_source(source_ctrl, session, "Bytes=0-127999", fmt=fmt)

    assert (station.status, station.content_length) == (206, 128_000)
    assert (source.status, source.content_length) == (206, 128_000)


# requests of another shape, each after a stream of which the player got 256,000 bytes, and
# the status a station answers them with
OTHER_REQUESTS = [
    ("GET", None, "mp3", 200),
    ("GET", "bytes=0-", "mp3", 200),
    # a player that continues a stream it lost, as a Cast receiver does
    ("GET", "bytes=128000-", "mp3", 416),
    # a look at the end of a file
    ("GET", "bytes=-128", "mp3", 200),
    # further on a new stream is not the file the player read before
    ("GET", "bytes=128000-255999", "mp3", 416),
    ("GET", "bytes=127871-127999", "wav", 416),
    ("GET", "bytes=44-127999", "wav", 416),
    # only a WAV stream starts with a header that is written here
    ("GET", "bytes=12-127999", "mp3", 416),
    ("HEAD", FIRST_BYTES, "mp3", 200),
]
OTHER_REQUEST_IDS = [
    "no_range",
    "open_from_the_start",
    "open_from_an_offset",
    "suffix",
    "further_on",
    "further_on_in_wav",
    "behind_the_wav_header",
    "inside_no_header_in_mp3",
    "probe",
]


@pytest.mark.parametrize(
    ("method", "byte_range", "fmt", "status"), OTHER_REQUESTS, ids=OTHER_REQUEST_IDS
)
async def test_any_other_request_for_a_station_is_answered_as_for_any_player(
    monkeypatch: pytest.MonkeyPatch, method: str, byte_range: str | None, fmt: str, status: int
) -> None:
    """Only the start of a stream is answered as a part: the rest is what any player gets."""
    answers = []
    for quirks in ({PlaybackQuirk.REQUIRES_CONTENT_RANGE}, set()):
        ctrl, player, encoder = _radio_rig(monkeypatch)
        player.playback_quirks = quirks
        _show_titles(ctrl, player)
        await _fetch_station(ctrl, None, wanted=256_000, fmt=fmt)
        answers.append(
            await _answer(_fetch_station(ctrl, byte_range, wanted=256_000, fmt=fmt, method=method))
        )
        assert encoder.starts == encoder.closed

    assert answers[0] == answers[1]
    answered, headers, content_length, _body = answers[0]
    # the stream without a length, with its titles, or the refusal to continue one that was lost
    assert answered == status
    assert (content_length is None) == (status == 200)
    assert ("icy-metaint" in headers) == (status == 200)
    assert "Accept-Ranges" not in headers


@pytest.mark.parametrize(
    ("method", "byte_range", "fmt", "_station_status"), OTHER_REQUESTS, ids=OTHER_REQUEST_IDS
)
async def test_any_other_request_for_a_live_source_is_answered_as_for_any_player(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    byte_range: str | None,
    fmt: str,
    _station_status: int,
) -> None:
    """Only the start of a stream is answered as a part: the rest is what any player gets."""
    answers = []
    selections = []
    for quirks in ({PlaybackQuirk.REQUIRES_CONTENT_RANGE}, set()):
        ctrl, provider, player, session, encoder = _live_source_rig(monkeypatch)
        player.playback_quirks = quirks
        await _fetch_source(ctrl, session, None, wanted=256_000, fmt=fmt)
        answers.append(
            await _answer(
                _fetch_source(ctrl, session, byte_range, wanted=256_000, fmt=fmt, method=method)
            )
        )
        assert encoder.starts == encoder.closed
        selections.append(
            (provider.on_source_selected.await_count, provider.on_source_unselected.await_count)
        )

    assert answers[0] == answers[1]
    assert selections[0] == selections[1]
    answered, headers, content_length, _body = answers[0]
    # a stream without a length from its start
    assert (answered, content_length) == (200, None)
    assert "Accept-Ranges" not in headers
    assert "Content-Range" not in headers


async def test_only_a_station_is_answered_as_a_part_on_the_route_of_a_queue_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track that plays as a stream stays a stream, whatever its player asks of it."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    ctrl.mass.player_queues.get_item.return_value.streamdetails.media_type = MediaType.TRACK

    resp, body = await _fetch_station(ctrl, FIRST_BYTES, wanted=256_000)

    assert (resp.status, resp.content_length) == (200, None)
    assert "Content-Range" not in resp.headers
    assert body == AUDIO[:256_000]
    assert encoder.starts == encoder.closed == 1


async def test_a_player_that_also_needs_a_length_gets_a_part_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part has its own length and is not held open; the stream itself declares twelve hours."""
    ctrl, player, _encoder = _radio_rig(monkeypatch, WAV_FORMAT)
    player.playback_quirks.add(PlaybackQuirk.REQUIRES_CONTENT_LENGTH)
    held_open = ctrl._queue_stream_requests.finish_item_stream = AsyncMock()

    resp, _body = await _fetch_station(ctrl, FIRST_BYTES, fmt="wav")

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{WAV_DECLARED_SIZE}"
    held_open.assert_not_awaited()
    resp, _body = await _fetch_station(ctrl, None, wanted=128_000, fmt="wav")
    # more than a reader of files counts, as for every player that needs a length
    assert (resp.status, resp.content_length) == (200, 44 + 12 * 3600 * 176_400)
    held_open.assert_awaited_once()


async def test_a_live_source_for_a_player_that_also_needs_a_length_is_a_part_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part has its own length; the stream itself declares twelve hours."""
    ctrl, _provider, player, session, _encoder = _live_source_rig(monkeypatch)
    player.playback_quirks.add(PlaybackQuirk.REQUIRES_CONTENT_LENGTH)

    resp, _body = await _fetch_source(ctrl, session, FIRST_BYTES)

    assert (resp.status, resp.content_length) == (206, 128_000)
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{MP3_DECLARED_SIZE}"
    resp, _body = await _fetch_source(ctrl, session, None, wanted=128_000)
    assert (resp.status, resp.content_length) == (200, MP3_DECLARED_SIZE)


@pytest.mark.parametrize(
    ("bit_depth", "filter_params", "asks_zero_size"),
    [(16, [], False), (24, [], False), (16, ["volume=0.5"], False), (16, [], True)],
    ids=["passed_through", "passed_through_24_bit", "encoded", "player_that_asks_zero"],
)
async def test_the_wav_header_of_a_live_source_as_a_part_declares_the_size_of_the_file(
    monkeypatch: pytest.MonkeyPatch, bit_depth: int, filter_params: list[str], asks_zero_size: bool
) -> None:
    """The header says what the response says over HTTP, so a player that reads a file finds one."""
    declared = WAV_DECLARED_SIZES[bit_depth]
    ctrl, player, session, encoder = _wav_live_source_rig(monkeypatch, bit_depth, filter_params)
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)

    resp, body = await _fetch_source(ctrl, session, FIRST_BYTES, fmt="wav")

    assert resp.headers["Content-Range"] == f"bytes 0-127999/{declared}"
    assert _wav_header_sizes(body) == (declared - 8, declared - 44)
    assert body[44:] == AUDIO[: 128_000 - 44]
    resp, body = await _fetch_source(
        ctrl, session, _behind_the_riff_chunk(declared), wanted=200_000, fmt="wav"
    )
    assert resp.headers["Content-Range"] == f"bytes 12-{declared - 1}/{declared}"
    assert resp.content_length == declared - 12
    assert _wav_data_size_behind_the_riff_chunk(body) == declared - 44
    assert body[32:] == AUDIO[: 200_000 - 32]
    assert (encoder.starts, encoder.closed) == (2, 2)


@pytest.mark.parametrize(
    ("bit_depth", "asks_zero_size"),
    [(16, False), (24, False), (16, True)],
    ids=["16_bit", "24_bit", "player_that_asks_zero"],
)
async def test_the_wav_header_of_a_station_as_a_part_declares_the_size_of_the_file(
    monkeypatch: pytest.MonkeyPatch, bit_depth: int, asks_zero_size: bool
) -> None:
    """The header says what the response says over HTTP, so a player that reads a file finds one."""
    declared = WAV_DECLARED_SIZES[bit_depth]
    ctrl, player, encoder = _radio_rig(monkeypatch, _wav_format(bit_depth))
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_station(ctrl, FIRST_BYTES, fmt="wav")

    assert resp.headers["Content-Range"] == f"bytes 0-127999/{declared}"
    assert _wav_header_sizes(body) == (declared - 8, declared - 44)
    assert body[44:] == AUDIO[: 128_000 - 44]
    assert (encoder.starts, encoder.closed) == (1, 1)


@pytest.mark.parametrize("asks_zero_size", [False, True])
async def test_the_wav_header_of_a_live_source_as_a_stream_declares_no_size(
    monkeypatch: pytest.MonkeyPatch, asks_zero_size: bool
) -> None:
    """A WAV stream that is no part of a file has no length, said the way its player takes it."""
    ctrl, player, session, _encoder = _wav_live_source_rig(monkeypatch, 16, [])
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)

    resp, body = await _fetch_source(ctrl, session, None, wanted=128_000, fmt="wav")

    assert resp.status == 200
    assert _wav_header_sizes(body) == (0xFFFFFFFF, 0 if asks_zero_size else 0xFFFFFFFF)


@pytest.mark.parametrize("asks_zero_size", [False, True])
async def test_the_wav_header_of_a_station_as_a_stream_declares_no_size(
    monkeypatch: pytest.MonkeyPatch, asks_zero_size: bool
) -> None:
    """A WAV stream that is no part of a file has no length, said the way its player takes it."""
    ctrl, player, encoder = _radio_rig(monkeypatch, WAV_FORMAT)
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_station(ctrl, None, wanted=128_000, fmt="wav")

    assert resp.status == 200
    assert _wav_header_sizes(body) == (0xFFFFFFFF, 0 if asks_zero_size else 0xFFFFFFFF)


@pytest.mark.parametrize(
    ("on_the_device", "restarts"),
    [
        ({}, 1),
        ({"playback_state": PlaybackState.PAUSED}, 0),
        ({"active_source": "another_source"}, 0),
    ],
    ids=["plays", "paused", "another_source"],
)
async def test_a_station_read_up_to_the_size_of_the_file_starts_again_while_it_plays(
    monkeypatch: pytest.MonkeyPatch, on_the_device: dict[str, Any], restarts: int
) -> None:
    """
    A player that read the whole file asks for no more: its queue restarts, once.

    Not after a pause or another source chosen on the device, which a restart would undo.
    """
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)
    await _fetch_station(ctrl, FIRST_BYTES)
    restart.assert_not_called()
    reads_the_file = asyncio.create_task(_fetch_station(ctrl, _whole(SMALL_DECLARED_SIZE)))
    await asyncio.sleep(5)
    assert not reads_the_file.done()
    # what happens on the device while it reads the last bytes of the file
    for name, state in on_the_device.items():
        setattr(ctrl.mass.players.get_player.return_value, name, state)

    resp, body = await reads_the_file

    assert (resp.status, resp.content_length) == (206, SMALL_DECLARED_SIZE)
    assert body == AUDIO[:SMALL_DECLARED_SIZE]
    assert restart.call_count == restarts
    if restarts:
        restart.assert_called_once_with(
            QUEUE_ID, SESSION_ID, only_while_playing=True, queue_item_id=ITEM_ID
        )
    # the response is whole, and the station did not end
    assert resp.keep_alive
    assert not ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    ctrl.mass.player_queues.move_past_ended_item.assert_not_called()
    await _released(encoder)


async def test_a_station_read_out_stays_stopped_on_a_queue_that_a_command_halted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that came while the player read its last bytes is not undone by a restart."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)
    ctrl.mass.player_queues.queue_data.return_value.halted_by_command = True

    _resp, body = await _fetch_station(ctrl, _whole(SMALL_DECLARED_SIZE))

    assert body == AUDIO[:SMALL_DECLARED_SIZE]
    restart.assert_not_called()
    await _released(encoder)


async def test_a_live_source_read_up_to_the_size_of_the_file_ends_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source is let go with the request, and nothing selects it again."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    select = ctrl.mass.players._handle_select_source = AsyncMock()

    resp, body = await _fetch_source(ctrl, session, _whole(SMALL_DECLARED_SIZE))

    assert (resp.status, resp.content_length) == (206, SMALL_DECLARED_SIZE)
    assert body == AUDIO[:SMALL_DECLARED_SIZE]
    assert resp.keep_alive
    select.assert_not_awaited()
    await _released(encoder)
    assert provider.on_source_selected.await_count == 1
    assert provider.on_source_unselected.await_count == 1
    select.assert_not_awaited()
    ctrl.mass.players.select_source.assert_not_called()


async def test_a_station_that_ends_inside_a_part_closes_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that was told more bytes than it gets would wait: the response closes."""
    ctrl, _player, encoder = _radio_rig(monkeypatch, endless=False)

    resp, body = await _fetch_station(ctrl, _whole(MP3_DECLARED_SIZE))

    assert (resp.status, resp.content_length) == (206, MP3_DECLARED_SIZE)
    assert body == AUDIO
    assert resp.keep_alive is False
    # the station ended, as it does for any player: its queue moves on at the next request
    assert ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    with pytest.raises(web.HTTPNotFound):
        await _fetch_station(ctrl, FIRST_BYTES)
    ctrl.mass.player_queues.move_past_ended_item.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )
    assert (encoder.starts, encoder.closed) == (1, 1)


async def test_a_live_source_that_ends_inside_a_part_closes_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that was told more bytes than it gets would wait: the response closes."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch, endless=False)

    resp, body = await _fetch_source(ctrl, session, _whole(MP3_DECLARED_SIZE))

    assert (resp.status, resp.content_length) == (206, MP3_DECLARED_SIZE)
    assert body == AUDIO
    assert resp.keep_alive is False
    assert (encoder.starts, encoder.closed) == (1, 1)
    assert provider.on_source_selected.await_count == 1
    assert provider.on_source_unselected.await_count == 1
