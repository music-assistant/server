"""
Tests for the routes when a player reads a stream without a length in blocks.

A Cambridge Audio NP30 reads the stream of a live source as it reads a file: it asks for
bytes 0-127999, then for 127871-127999, then for 0-127999 again, and goes on in blocks of
128000 bytes. Of a station in WAV it asks for 0-127999 twice and then for 12-127999, behind
the RIFF header. Such a player gets every part it asks for of one stream, and the header of
a WAV stream declares the sizes that stream declares. Every other request is answered as
for any player. A player that read all its stream declares asks for no more: the station or
the source then starts again.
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
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.streams.block_stream import IDLE_TIMEOUT
from music_assistant.controllers.streams.controller import StreamsController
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
    from collections.abc import AsyncGenerator

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession

pytestmark = pytest.mark.usefixtures("virtual_clock")

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
MP3_FORMAT = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16, channels=2)
# twelve hours of MP3 at 320 kbps: the length a stream without one declares
DECLARED_SIZE = 1_728_000_000
# audio in which every place differs from the places around it
AUDIO = bytes(place % 251 for place in range(600_000))
# what the Cambridge Audio NP30 asks of a stream before it plays, and the two blocks after
NP30_REQUESTS = ("0-127999", "127871-127999", "0-127999", "128000-255999", "256000-383999")
WAV_FORMAT = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=2)
# 12170 seconds of WAV at 44.1 kHz and 16 bits: what a stream in it declares, below 2 GiB
WAV_DECLARED_SIZE = 2_146_788_044
# what the NP30 asks of a station in WAV before it plays, and the block after
NP30_WAV_REQUESTS = ("0-127999", "0-127999", "12-127999", "128000-255999")
# the size a stream of WAV at 44.1 kHz declares when it is read in blocks, by its bit depth
WAV_DECLARED_SIZES = {16: WAV_DECLARED_SIZE, 24: 2_146_964_444}
FLAC_FORMAT = AudioFormat(
    content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2
)
FLAC_DECLARED_SIZE = 2_147_468_727
# a size that a test can read up to: three blocks of the NP30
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
    player.playback_quirks = {PlaybackQuirk.READS_STREAMS_IN_BLOCKS}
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
) -> tuple[web.StreamResponse, bytes]:
    """
    Let the player fetch the stream of a live source, and return the response and its body.

    :param ctrl: The streams controller.
    :param session: The session of the source.
    :param byte_range: The value of the Range header, if the request has one.
    :param wanted: The bytes after which the player hangs up, None for all it gets.
    :param fmt: The format the url of the stream names.
    """
    download = Download(wanted)
    request = make_mocked_request(
        "GET",
        f"/source/{session.playback_session_id}/{OWNER_ID}/{CONSUMER_ID}.{fmt}",
        headers={"Range": byte_range} if byte_range else None,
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
    player.playback_quirks = {PlaybackQuirk.READS_STREAMS_IN_BLOCKS}
    encoder = _Encoder(endless=endless)
    monkeypatch.setattr(
        "music_assistant.controllers.streams.controller.get_ffmpeg_stream", encoder.run
    )
    return ctrl, player, encoder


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
    Let the streams that are read in blocks declare a size that a test can read up to.

    :param monkeypatch: The fixture that stands in for the declared size.
    """
    for module in ("controller", "live_sources"):
        monkeypatch.setattr(
            f"music_assistant.controllers.streams.{module}.declared_block_stream_size",
            lambda _output_format: SMALL_DECLARED_SIZE,
        )


def _queue_that_decides_for_real(ctrl: Any) -> MagicMock:
    """
    Let the queue of a radio rig decide for real whether it restarts a stream.

    :param ctrl: The streams controller of the rig.
    :return: The restart of the queue, which is called once the queue decided to restart.
    """
    queues = ctrl.mass.player_queues
    queue_data = queues.queue_data.return_value
    queue_data.queue.current_item = queue_data.items[0]
    queues._queue_data = {QUEUE_ID: queue_data}
    queues.mass = ctrl.mass
    ctrl.mass.streams = ctrl
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    for name in ("restart_lost_flow_stream", "_lost_flow_stream_restartable"):
        setattr(queues, name, partial(getattr(PlayerQueuesController, name), queues))
    restart: MagicMock = queues._restart_lost_flow_stream
    return restart


def _expected_part(byte_range: str) -> tuple[str, bytes]:
    """
    Return the Content-Range and the body a block of the stream is answered with.

    :param byte_range: The bytes the player asks for, as `first-last`.
    """
    first, last = (int(end) for end in byte_range.split("-"))
    return f"bytes {first}-{last}/{DECLARED_SIZE}", AUDIO[first : last + 1]


async def test_a_live_source_read_in_blocks_is_one_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The requests of the NP30 are each answered with their part of one stream of the source."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    bodies = []

    for byte_range in NP30_REQUESTS:
        content_range, part = _expected_part(byte_range)
        # the player reads the bytes it asked for, whatever it is answered with
        resp, body = await _fetch_source(ctrl, session, f"bytes={byte_range}", wanted=len(part))
        assert resp.status == 206
        assert resp.headers["Content-Range"] == content_range
        assert resp.content_length == len(part)
        assert resp.headers["Content-Type"] == "audio/mpeg"
        assert body == part
        bodies.append(body)

    # the source was selected once and its encode runs on, with the stream counted as playing
    provider.on_source_selected.assert_awaited_once()
    provider.on_source_unselected.assert_not_awaited()
    assert encoder.starts == 1
    assert ctrl._active_output_streams == 1
    assert bodies[0] + bodies[3] + bodies[4] == AUDIO[:384_000]
    ctrl.logger.info.assert_called_once()
    assert ctrl.logger.info.call_args.args[1:] == ("Renderer", "Spotify Connect", DECLARED_SIZE)
    # one line for every block, with what was asked and what was sent
    block_lines = [
        logged.args[1:5]
        for logged in ctrl.logger.debug.call_args_list
        if logged.args[0].startswith("Block")
    ]
    path = f"/source/{session.playback_session_id}/{OWNER_ID}/{CONSUMER_ID}.mp3"
    assert block_lines == [
        (byte_range, path, len(body), len(body))
        for byte_range, body in zip(NP30_REQUESTS, bodies, strict=True)
    ]

    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)

    provider.on_source_unselected.assert_awaited_once()
    ctrl.mass.players.deselect_source.assert_not_awaited()
    assert ctrl._active_output_streams == 0


async def test_requests_that_come_while_the_source_opens_share_its_one_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that does not wait for the answer to its first request starts one stream."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)

    async def _select(*_args: Any) -> None:
        await asyncio.sleep(1)

    provider.on_source_selected.side_effect = _select

    answers = await asyncio.gather(
        *(_fetch_source(ctrl, session, f"bytes={byte_range}") for byte_range in NP30_REQUESTS[:3])
    )

    for byte_range, (resp, body) in zip(NP30_REQUESTS, answers, strict=False):
        assert resp.status == 206
        assert body == _expected_part(byte_range)[1]
    provider.on_source_selected.assert_awaited_once()
    assert encoder.starts == 1
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


async def test_a_live_source_no_longer_read_lets_its_source_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that stops asking for blocks releases the source, and a new play selects it."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    await _fetch_source(ctrl, session, "bytes=0-127999")

    await asyncio.sleep(IDLE_TIMEOUT + 1)
    assert encoder.closed == 1

    provider.on_source_unselected.assert_awaited_once()
    assert ctrl._active_output_streams == 0
    # the stream ends where the player is
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch_source(ctrl, session, "bytes=128000-255999")
    assert refusal.value.headers["Content-Range"] == "bytes */128000"
    assert encoder.starts == 1

    resp, body = await _fetch_source(ctrl, session, "bytes=0-127999")

    assert resp.status == 206
    assert body == AUDIO[:128_000]
    assert encoder.starts == 2
    assert provider.on_source_selected.await_count == 2
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


async def test_a_live_source_in_wav_declares_a_size_a_file_reader_can_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live source in WAV declares a size below 2 GiB, as a station in WAV does."""
    ctrl, _provider, _player, session, encoder = _live_source_rig(monkeypatch)
    ctrl.audio.get_output_format.return_value = WAV_FORMAT
    # a filter, so the audio of the source goes through the encoder
    ctrl.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=["volume=0.5"])

    resp, body = await _fetch_source(ctrl, session, "bytes=0-127999", wanted=128_000, fmt="wav")

    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{WAV_DECLARED_SIZE}"
    assert body == AUDIO[:128_000]
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


@pytest.mark.parametrize(
    ("byte_range", "reads_in_blocks"),
    [
        (None, True),
        # a player that continues a stream it lost, as a Cast receiver does
        ("bytes=0-", True),
        ("bytes=128000-", True),
        # a player of another protocol that names both ends
        ("bytes=0-127999", False),
    ],
    ids=["no_range", "open_from_the_start", "open_from_an_offset", "another_protocol"],
)
async def test_any_other_request_for_a_live_source_gets_a_stream_of_its_own(
    monkeypatch: pytest.MonkeyPatch, byte_range: str | None, reads_in_blocks: bool
) -> None:
    """Every such request selects the source and is answered with the stream from its start."""
    ctrl, provider, player, session, encoder = _live_source_rig(monkeypatch, endless=False)
    player.playback_quirks = {PlaybackQuirk.READS_STREAMS_IN_BLOCKS} if reads_in_blocks else set()

    for _ in range(2):
        resp, body = await _fetch_source(ctrl, session, byte_range)
        assert resp.status == 200
        assert "Content-Range" not in resp.headers
        assert resp.content_length is None
        assert body == AUDIO

    assert encoder.starts == 2
    assert provider.on_source_selected.await_count == 2
    assert provider.on_source_unselected.await_count == 2
    ctrl.logger.info.assert_not_called()


async def test_a_radio_station_read_in_blocks_is_one_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The blocks a player asks for of a station are the parts of one stream of it."""
    ctrl, player, encoder = _radio_rig(monkeypatch)
    # titles framed into the stream would shift the place of every byte after them
    player.icy_metadata = IcyMetadata.BASIC
    stream_claim = MagicMock()
    ctrl.audio.claim_item.side_effect = lambda _item, _session, why: (
        stream_claim if why.startswith("block stream") else MagicMock()
    )
    bodies = []

    for byte_range in NP30_REQUESTS:
        content_range, part = _expected_part(byte_range)
        # the player reads the bytes it asked for, whatever it is answered with
        resp, body = await _fetch_station(ctrl, f"bytes={byte_range}", wanted=len(part))
        assert resp.status == 206
        assert resp.headers["Content-Range"] == content_range
        assert resp.content_length == len(part)
        assert resp.headers["icy-name"] == "Station"
        assert "icy-metaint" not in resp.headers
        assert body == part
        bodies.append(body)

    assert encoder.starts == 1
    assert bodies[0] + bodies[3] + bodies[4] == AUDIO[:384_000]
    # the queue heard once that the station is loaded, and no request counts as a lost stream
    ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once()
    ctrl.mass.player_queues.restart_lost_flow_stream.assert_not_called()
    ctrl.logger.info.assert_called_once()
    assert ctrl.logger.info.call_args.args[1:] == ("Player", "Station", DECLARED_SIZE)
    stream_claim.assert_not_called()

    ctrl.release_queue_streams(QUEUE_ID, None)
    await _released(encoder)

    stream_claim.assert_called_once()
    assert ctrl._active_output_streams == 0
    assert not ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)


async def test_a_station_in_wav_read_in_blocks_declares_a_size_a_file_reader_can_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The requests of the NP30 for a station in WAV are parts of one stream below 2 GiB."""
    ctrl, _player, encoder = _radio_rig(monkeypatch, WAV_FORMAT)
    bodies = []

    for byte_range in NP30_WAV_REQUESTS:
        first, last = (int(end) for end in byte_range.split("-"))
        resp, body = await _fetch_station(
            ctrl, f"bytes={byte_range}", wanted=last - first + 1, fmt="wav"
        )
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes {byte_range}/{WAV_DECLARED_SIZE}"
        assert resp.content_length == last - first + 1
        assert body == AUDIO[first : last + 1]
        bodies.append(body)

    # a size that a reader which counts in 32 bits with a sign can hold
    assert WAV_DECLARED_SIZE < 2**31
    assert encoder.starts == 1
    assert bodies[2] + bodies[3] == AUDIO[12:256_000]
    # a part that starts behind the header is no request to continue a lost stream
    ctrl.mass.player_queues.restart_lost_flow_stream.assert_not_called()
    ctrl.release_queue_streams(QUEUE_ID, None)
    await _released(encoder)


@pytest.mark.parametrize(
    ("byte_range", "reads_in_blocks", "media_type"),
    [
        (None, True, MediaType.RADIO),
        ("bytes=0-", True, MediaType.RADIO),
        ("bytes=0-127999", False, MediaType.RADIO),
        # only the stream of a station is read in blocks, no other item without a length
        ("bytes=0-127999", True, MediaType.TRACK),
    ],
    ids=["no_range", "open_from_the_start", "another_protocol", "no_station"],
)
async def test_any_other_request_for_a_queue_item_gets_a_stream_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    byte_range: str | None,
    reads_in_blocks: bool,
    media_type: MediaType,
) -> None:
    """Every such request starts an encode and is answered with the stream from its start."""
    ctrl, player, encoder = _radio_rig(monkeypatch)
    player.playback_quirks = {PlaybackQuirk.READS_STREAMS_IN_BLOCKS} if reads_in_blocks else set()
    ctrl.mass.player_queues.get_item.return_value.streamdetails.media_type = media_type

    for _ in range(2):
        # a station has no end: the player hangs up after the bytes of two blocks
        resp, body = await _fetch_station(ctrl, byte_range, wanted=256_000)
        assert resp.status == 200
        assert "Content-Range" not in resp.headers
        assert resp.content_length is None
        assert body == AUDIO[:256_000]

    assert encoder.starts == encoder.closed == 2
    ctrl.logger.info.assert_not_called()


@pytest.mark.parametrize(
    ("bit_depth", "filter_params", "asks_zero_size"),
    [(16, [], False), (24, [], False), (16, ["volume=0.5"], False), (16, [], True)],
    ids=["passed_through", "passed_through_24_bit", "encoded", "player_that_asks_zero"],
)
async def test_the_wav_header_of_a_live_source_read_in_blocks_declares_the_size_of_its_stream(
    monkeypatch: pytest.MonkeyPatch, bit_depth: int, filter_params: list[str], asks_zero_size: bool
) -> None:
    """The header says what the stream says over HTTP, so a player that reads a file finds one."""
    declared = WAV_DECLARED_SIZES[bit_depth]
    ctrl, player, session, encoder = _wav_live_source_rig(monkeypatch, bit_depth, filter_params)
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)

    resp, body = await _fetch_source(ctrl, session, "bytes=0-127999", wanted=128_000, fmt="wav")

    assert resp.headers["Content-Range"] == f"bytes 0-127999/{declared}"
    assert _wav_header_sizes(body) == (declared - 8, declared - 44)
    assert body[44:] == AUDIO[: 128_000 - 44]
    # what the NP30 asks next: all that follows the RIFF header, in one request
    resp, body = await _fetch_source(
        ctrl, session, f"bytes=12-{declared - 1}", wanted=200_000, fmt="wav"
    )
    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes 12-{declared - 1}/{declared}"
    assert resp.content_length == declared - 12
    assert body[32:] == AUDIO[: 200_000 - 32]
    assert encoder.starts == 1
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


@pytest.mark.parametrize(
    ("bit_depth", "asks_zero_size"),
    [(16, False), (24, False), (16, True)],
    ids=["16_bit", "24_bit", "player_that_asks_zero"],
)
async def test_the_wav_header_of_a_station_read_in_blocks_declares_the_size_of_its_stream(
    monkeypatch: pytest.MonkeyPatch, bit_depth: int, asks_zero_size: bool
) -> None:
    """The header says what the stream says over HTTP, so a player that reads a file finds one."""
    declared = WAV_DECLARED_SIZES[bit_depth]
    ctrl, player, encoder = _radio_rig(monkeypatch, _wav_format(bit_depth))
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_station(ctrl, "bytes=0-127999", wanted=128_000, fmt="wav")

    assert resp.headers["Content-Range"] == f"bytes 0-127999/{declared}"
    assert _wav_header_sizes(body) == (declared - 8, declared - 44)
    assert body[44:] == AUDIO[: 128_000 - 44]
    # what the NP30 asks next: all that follows the RIFF header, in one request
    resp, body = await _fetch_station(ctrl, f"bytes=12-{declared - 1}", wanted=200_000, fmt="wav")
    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes 12-{declared - 1}/{declared}"
    assert resp.content_length == declared - 12
    assert body[32:] == AUDIO[: 200_000 - 32]
    assert encoder.starts == 1
    ctrl.release_queue_streams(QUEUE_ID, None)
    await _released(encoder)


async def test_a_live_source_in_flac_read_in_blocks_is_what_its_encode_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream in another format than WAV has no such header: nothing is added to it."""
    ctrl, _provider, _player, session, encoder = _live_source_rig(monkeypatch)
    ctrl.audio.get_output_format.return_value = FLAC_FORMAT
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_source(ctrl, session, "bytes=0-127999", wanted=128_000, fmt="flac")

    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes 0-127999/{FLAC_DECLARED_SIZE}"
    assert body == AUDIO[:128_000]
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


@pytest.mark.parametrize("asks_zero_size", [False, True])
async def test_the_wav_header_of_a_live_source_outside_blocks_declares_no_size(
    monkeypatch: pytest.MonkeyPatch, asks_zero_size: bool
) -> None:
    """A WAV stream that is not read in blocks has no length, said the way its player takes it."""
    ctrl, player, session, _encoder = _wav_live_source_rig(monkeypatch, 16, [])
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)

    resp, body = await _fetch_source(ctrl, session, None, wanted=128_000, fmt="wav")

    assert resp.status == 200
    assert _wav_header_sizes(body) == (0xFFFFFFFF, 0 if asks_zero_size else 0xFFFFFFFF)


@pytest.mark.parametrize("asks_zero_size", [False, True])
async def test_the_wav_header_of_a_station_outside_blocks_declares_no_size(
    monkeypatch: pytest.MonkeyPatch, asks_zero_size: bool
) -> None:
    """A WAV stream that is not read in blocks has no length, said the way its player takes it."""
    ctrl, player, encoder = _radio_rig(monkeypatch, WAV_FORMAT)
    if asks_zero_size:
        player.playback_quirks.add(PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE)
    _encode_for_real(monkeypatch, encoder)

    resp, body = await _fetch_station(ctrl, None, wanted=128_000, fmt="wav")

    assert resp.status == 200
    assert _wav_header_sizes(body) == (0xFFFFFFFF, 0 if asks_zero_size else 0xFFFFFFFF)


async def test_a_station_read_up_to_the_size_it_declares_starts_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that read all its stream declares asks for no more: its queue restarts, once."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)

    # the first block, the look at the end before the player plays, and the block after
    await _fetch_station(ctrl, "bytes=0-127999", wanted=128_000)
    _resp, body = await _fetch_station(ctrl, "bytes=383872-383999")
    assert body == bytes(128)
    await _fetch_station(ctrl, "bytes=128000-255999", wanted=128_000)
    restart.assert_not_called()

    resp, body = await _fetch_station(ctrl, "bytes=256000-383999", wanted=128_000)

    restart.assert_called_once_with(
        QUEUE_ID, SESSION_ID, only_while_playing=False, queue_item_id=ITEM_ID
    )
    assert resp.headers["Content-Range"] == f"bytes 256000-383999/{SMALL_DECLARED_SIZE}"
    assert body == AUDIO[256_000:384_000]
    # the player asks for its last bytes again, and for what would come after them
    _resp, body = await _fetch_station(ctrl, "bytes=383872-383999")
    assert body == AUDIO[383_872:384_000]
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch_station(ctrl, "bytes=384000-511999")
    assert refusal.value.headers["Content-Range"] == f"bytes */{SMALL_DECLARED_SIZE}"
    restart.assert_called_once()
    # the restart plays a new session, which lets the stream of this one go
    ctrl.mass.player_queues.queue_data.return_value.session_id = "next-session"
    await _released(encoder)


async def test_a_station_read_out_stays_stopped_on_a_queue_that_a_command_halted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that came while the player read its last block is not undone by a restart."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)
    for byte_range in ("0-127999", "128000-255999"):
        await _fetch_station(ctrl, f"bytes={byte_range}", wanted=128_000)

    ctrl.mass.player_queues.queue_data.return_value.halted_by_command = True
    _resp, body = await _fetch_station(ctrl, "bytes=256000-383999", wanted=128_000)

    assert body == AUDIO[256_000:384_000]
    restart.assert_not_called()
    ctrl.release_queue_streams(QUEUE_ID, None)
    await _released(encoder)


async def test_a_station_whose_queue_moved_on_during_the_last_block_does_not_start_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue that plays another session lets the stream go: its last block ends short."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)
    for byte_range in ("0-127999", "128000-255999"):
        await _fetch_station(ctrl, f"bytes={byte_range}", wanted=128_000)
    last_block = asyncio.create_task(_fetch_station(ctrl, "bytes=256000-383999"))
    await asyncio.sleep(0.1)

    ctrl.mass.player_queues.queue_data.return_value.session_id = "next-session"
    _resp, body = await last_block

    assert len(body) < 128_000
    restart.assert_not_called()
    await _released(encoder)
    # and a request for the session that no longer plays is turned away at the door
    with pytest.raises(web.HTTPNotFound):
        await _fetch_station(ctrl, "bytes=256000-383999")


async def test_a_station_that_ended_for_want_of_requests_does_not_start_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that stopped asking let the station go: a late last block restarts nothing."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    restart = _queue_that_decides_for_real(ctrl)
    for byte_range in ("0-127999", "128000-255999"):
        await _fetch_station(ctrl, f"bytes={byte_range}", wanted=128_000)

    await asyncio.sleep(IDLE_TIMEOUT + 1)
    assert encoder.closed == 1
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch_station(ctrl, "bytes=256000-383999")

    assert refusal.value.headers["Content-Range"] == "bytes */256000"
    restart.assert_not_called()


async def test_a_live_source_read_up_to_the_size_it_declares_is_selected_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that read all its stream declares gets the source again, once."""
    ctrl, _provider, _player, session, encoder = _live_source_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    select = ctrl.mass.players._handle_select_source = AsyncMock()

    # the first block, the look at the end before the player plays, and the block after
    await _fetch_source(ctrl, session, "bytes=0-127999", wanted=128_000)
    _resp, body = await _fetch_source(ctrl, session, "bytes=383872-383999")
    assert body == bytes(128)
    await _fetch_source(ctrl, session, "bytes=128000-255999", wanted=128_000)
    select.assert_not_awaited()

    resp, body = await _fetch_source(ctrl, session, "bytes=256000-383999", wanted=128_000)

    select.assert_awaited_once_with(OWNER_ID, session.active_source)
    # under the lock of the player the source plays on, as any command for it
    ctrl.mass.players.get_group_and_player_lock.assert_called_once_with(OWNER_ID)
    assert resp.headers["Content-Range"] == f"bytes 256000-383999/{SMALL_DECLARED_SIZE}"
    assert body == AUDIO[256_000:384_000]
    # the player asks for its last bytes again
    _resp, body = await _fetch_source(ctrl, session, "bytes=383872-383999")
    assert body == AUDIO[383_872:384_000]
    select.assert_awaited_once()
    ctrl.release_live_source_streams(OWNER_ID)
    await _released(encoder)


async def test_a_live_source_read_out_is_not_selected_again_once_its_session_moved_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command that took the player while the select waited for its lock keeps the player."""
    ctrl, _provider, _player, session, encoder = _live_source_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    select = ctrl.mass.players._handle_select_source = AsyncMock()

    def _select_another(*_args: Any) -> None:
        # what a select of the source does: the url of its stream names a new selection
        session.playback_session_id = "next-selection"

    lock = ctrl.mass.players.get_group_and_player_lock.return_value
    lock.__aenter__.side_effect = _select_another
    for byte_range in ("0-127999", "128000-255999"):
        await _fetch_source(ctrl, session, f"bytes={byte_range}", wanted=128_000)

    _resp, body = await _fetch_source(ctrl, session, "bytes=256000-383999", wanted=128_000)

    assert body == AUDIO[256_000:384_000]
    lock.__aenter__.assert_awaited_once()
    select.assert_not_awaited()
    await _released(encoder)


async def test_a_live_source_that_ended_for_want_of_requests_is_not_selected_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that stopped asking let the source go: a late last block selects nothing."""
    ctrl, _provider, _player, session, encoder = _live_source_rig(monkeypatch)
    _declare_a_small_size(monkeypatch)
    select = ctrl.mass.players._handle_select_source = AsyncMock()
    for byte_range in ("0-127999", "128000-255999"):
        await _fetch_source(ctrl, session, f"bytes={byte_range}", wanted=128_000)

    await asyncio.sleep(IDLE_TIMEOUT + 1)
    assert encoder.closed == 1
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch_source(ctrl, session, "bytes=256000-383999")

    assert refusal.value.headers["Content-Range"] == "bytes */256000"
    select.assert_not_awaited()


async def test_a_station_whose_source_ended_is_read_to_its_end_before_its_queue_moves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The blocks the stream still keeps are answered, and only the one after them is refused."""
    ctrl, _player, encoder = _radio_rig(monkeypatch, endless=False)
    await _fetch_station(ctrl, "bytes=0-127999", wanted=128_000)

    # the source ends while its player still reads behind it, as that of a short clip does
    await asyncio.sleep(20)
    assert encoder.closed == 1
    assert ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    for first in range(128_000, len(AUDIO), 128_000):
        resp, body = await _fetch_station(ctrl, f"bytes={first}-{first + 127_999}")
        last = min(first + 128_000, len(AUDIO)) - 1
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes {first}-{last}/{len(AUDIO)}"
        assert body == AUDIO[first : last + 1]
    ctrl.mass.player_queues.move_past_ended_item.assert_not_called()

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await _fetch_station(ctrl, f"bytes={len(AUDIO)}-{len(AUDIO) + 127_999}")

    ctrl.mass.player_queues.move_past_ended_item.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )
    assert encoder.starts == 1


async def test_a_station_whose_stream_closed_after_its_source_ended_moves_its_queue_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block of a stream that no longer keeps anything is refused, as for any ended station."""
    ctrl, _player, encoder = _radio_rig(monkeypatch, endless=False)
    await _fetch_station(ctrl, "bytes=0-127999", wanted=128_000)

    await asyncio.sleep(20 + IDLE_TIMEOUT)
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await _fetch_station(ctrl, "bytes=128000-255999")

    ctrl.mass.player_queues.move_past_ended_item.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )
    assert encoder.starts == 1


async def test_a_live_source_taken_over_is_read_no_further_by_its_block_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer request takes the source: the encode of the block stream ends at its next chunk."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)
    # a renderer that looks at the first bytes of a stream before it asks for all of it
    await _fetch_source(ctrl, session, "bytes=0-1")
    selected_for_blocks = provider.on_source_selected.await_args.args[3]
    await asyncio.sleep(0.1)
    plain = asyncio.create_task(_fetch_source(ctrl, session, None, wanted=30_000))

    # the encode of the block stream writes its next chunk 0.15 seconds after that, and the
    # stream looks 0.4 seconds after it whether it is still wanted
    await asyncio.sleep(0.2)

    assert (encoder.starts, encoder.closed) == (2, 1)
    provider.on_source_unselected.assert_awaited_once_with("main", OWNER_ID, selected_for_blocks)
    resp, _body = await plain
    assert resp.status == 200
    assert provider.on_source_unselected.await_count == 2
    assert ctrl._active_output_streams == 0


async def test_a_plain_request_for_a_station_ends_the_block_stream_of_its_player(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player has one stream of a station at a time: the newer request wins at once."""
    ctrl, _player, encoder = _radio_rig(monkeypatch)
    # a renderer that looks at the first bytes of a stream before it asks for all of it
    await _fetch_station(ctrl, "bytes=0-1")
    # a probe ends nothing: the look after it is one at the same stream
    await _fetch_station(ctrl, None, method="HEAD")
    await _fetch_station(ctrl, "bytes=0-1")
    assert (encoder.starts, encoder.closed) == (1, 0)

    plain = asyncio.create_task(_fetch_station(ctrl, None, wanted=30_000))
    await asyncio.sleep(0.1)

    # the encode of the block stream ended, and that of the plain stream runs
    assert (encoder.starts, encoder.closed) == (2, 1)
    resp, body = await plain
    assert resp.status == 200
    assert body == AUDIO[:30_000]
    assert ctrl._active_output_streams == 0
    # the block stream is gone: its next block is one of a stream that does not run
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await _fetch_station(ctrl, "bytes=128000-255999")


async def test_a_live_source_taken_over_before_its_block_stream_starts_is_unselected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that ends before its encode wrote anything gives the selection it holds back."""
    ctrl, provider, _player, session, encoder = _live_source_rig(monkeypatch)

    async def _taken_over(**_kwargs: Any) -> AudioFormat:
        # a newer request claims the source while this one works out its formats
        session.stream_session_id = "newer-request"
        return PCM_FORMAT

    ctrl.audio.select_pcm_format = AsyncMock(side_effect=_taken_over)

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await _fetch_source(ctrl, session, "bytes=0-127999")
    await asyncio.sleep(1)

    provider.on_source_selected.assert_awaited_once()
    selected = provider.on_source_selected.await_args.args[3]
    provider.on_source_unselected.assert_awaited_once_with("main", OWNER_ID, selected)
    # the source stays on its player, where the newer request has it
    ctrl.mass.players.deselect_source.assert_not_awaited()
    assert encoder.starts == encoder.closed
    assert ctrl._active_output_streams == 0
