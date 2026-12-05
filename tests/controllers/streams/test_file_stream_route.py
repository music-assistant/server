"""Tests for the stream route when a player fetches a track as a file."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from itertools import pairwise
from types import MethodType
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer, make_mocked_request
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    RepeatMode,
    StreamType,
)
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import DLNA_CONTENT_FEATURES, DLNA_CONTENT_FEATURES_FILE
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams import file_stream
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.file_stream import (
    HEAD_SIZE,
    MAX_FILL_SECONDS,
    PRECISE_LENGTH_MARGIN,
    FileStream,
    mp3_frame_count,
    mp3_frame_offset,
)
from music_assistant.controllers.streams.kept_streams import KeptStreams
from music_assistant.helpers.ffmpeg import check_ffmpeg_version, get_ffmpeg_stream
from music_assistant.models.player_protocol import PlayerProtocol
from tests.common import hold_loop_clock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Iterator

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
ITEM_ID = "item1"
BASE_URL = "http://192.168.1.10:8097"
# the address of the player, and of a second speaker that asks for the same file
PLAYER_ADDRESS, OTHER_ADDRESS = "192.168.1.20", "192.168.1.21"
PCM_16 = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
WAV_16 = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
BYTES_PER_SECOND = 44100 * 4
HEADER_SIZE = 44
KIB_16 = 16384
MP3_44K = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16)
MP3_48K = AudioFormat(content_type=ContentType.MP3, sample_rate=48000, bit_depth=16)
MP3_BYTES_PER_SECOND = 40000
# the 49 frames an encode of an MP3 at 44.1 kHz can start on every time: their bytes and time
MP3_BLOCK_SIZE, MP3_BLOCK_MS = 51200, 1280


def _protocol(**attributes: Any) -> MagicMock:
    """
    Return a player protocol with the given attributes, which picks its deliveries for real.

    :param attributes: The attributes of the protocol.
    """
    protocol = MagicMock(**attributes)
    protocol.deliveries_for = MethodType(PlayerProtocol.deliveries_for, protocol)
    return protocol


def _tone(seconds: float, pcm_format: AudioFormat = PCM_16) -> bytes:
    """
    Make audio that differs from one moment to the next, with tones over the whole spectrum.

    :param seconds: Length of the audio.
    :param pcm_format: The format of the audio, 16 or 24 bit.
    """
    rate = pcm_format.sample_rate
    time = np.arange(round(seconds * rate)) / rate
    signal = sum(
        np.sin(2 * np.pi * frequency * time + phase) * (1 + 0.5 * np.sin(2 * np.pi * beat * time))
        for frequency, phase, beat in ((110, 0.0, 0.31), (990, 1.0, 0.47), (6200, 2.0, 0.73))
    )
    signal = signal / 4.5 * 0.25 + np.random.default_rng(7).normal(0, 0.01, len(time))
    stereo = np.stack([signal, signal[::-1]], axis=1)
    if pcm_format.bit_depth == 16:
        return (stereo * 32767).astype("<i2").tobytes()
    samples = (stereo * 8388607).astype("<i4")
    return samples.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()


async def _no_audio() -> AsyncGenerator[bytes]:
    """Yield nothing."""
    nothing: tuple[bytes, ...] = ()
    for chunk in nothing:
        yield chunk


class _Download:
    """One request of a player, which hangs up once it has the bytes it wants."""

    def __init__(
        self, wanted: int | None = None, stall_at: int | None = None, address: str = PLAYER_ADDRESS
    ) -> None:
        """
        Initialize the download.

        :param wanted: The bytes after which the player hangs up, None for all it gets.
        :param stall_at: The bytes after which the player stops reading until `resume` is set.
        :param address: The address the request comes from.
        """
        self._wanted = wanted
        self._stall_at = stall_at
        self.body = bytearray()
        # the bytes handed to the player: those it got, and the write that is under way
        self.handed = 0
        self.transport = Mock()
        self.transport.get_extra_info.return_value = None
        self.transport.is_closing.return_value = False
        self.transport.abort.side_effect = self.hang_up
        self.protocol = Mock()
        self.protocol.peername = (address, 49152)
        self.writer = Mock()
        self.writer.write_headers = AsyncMock()
        self.writer.write = AsyncMock(side_effect=self._write)
        self.writer.write_eof = AsyncMock()
        self.writer.drain = AsyncMock()
        self.stalled = asyncio.Event()
        self.resume = asyncio.Event()

    @property
    def connected(self) -> bool:
        """Return whether the player still holds its connection."""
        return self.protocol.transport is not None

    def hang_up(self) -> None:
        """Close the connection, as a player does when it pauses or seeks."""
        # what aiohttp does as soon as it reads the close
        self.protocol.transport = None

    async def _write(self, data: bytes) -> None:
        self.handed = len(self.body) + len(data)
        if self._stall_at is not None and len(self.body) >= self._stall_at:
            self.stalled.set()
            await self.resume.wait()
        if not self.connected:
            raise ConnectionResetError("Cannot write to closing transport")
        self.body += data
        if self._wanted is not None and len(self.body) >= self._wanted:
            del self.body[self._wanted :]
            self.hang_up()


def _run_as_task(target: Any, **_kwargs: Any) -> Any:
    """Run a coroutine as a task, as the server does, and leave what a mock made alone."""
    return asyncio.ensure_future(target) if asyncio.iscoroutine(target) else MagicMock()


class _Rig:
    """A streams controller that serves one track from a decoded buffer to one player."""

    def __init__(
        self,
        pcm: bytes,
        *,
        duration: int,
        pcm_format: AudioFormat = PCM_16,
        output_format: AudioFormat = WAV_16,
        filter_params: tuple[str, ...] = (),
        seek_position: int = 0,
        media_type: MediaType = MediaType.TRACK,
    ) -> None:
        """
        Initialize the rig.

        :param pcm: The decoded audio of the whole track.
        :param duration: The duration of the track as its provider gives it.
        :param pcm_format: Format of the decoded audio.
        :param output_format: Format the player gets.
        :param filter_params: The filters of the player.
        :param seek_position: The position the queue item starts at.
        :param media_type: The kind of media the queue item is.
        """
        self.pcm = pcm
        self.pcm_format = pcm_format
        self.fmt = output_format.content_type.value
        self.buffer = AudioBuffer(pcm_format)
        self.queue_item = QueueItem(
            queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name=ITEM_ID, duration=duration
        )
        self.queue_item.streamdetails = StreamDetails(
            provider="local--1",
            item_id=ITEM_ID,
            audio_format=AudioFormat(content_type=ContentType.FLAC),
            media_type=media_type,
            stream_type=StreamType.LOCAL_FILE,
            path="/music/item1.flac",
            duration=duration,
            allow_seek=True,
        )
        self.queue_item.streamdetails.seek_position = seek_position
        self.queue_item.streamdetails.buffer = self.buffer
        self.queue_data = PlayerQueueData(
            queue=MagicMock(
                queue_id=QUEUE_ID, display_name="Queue", repeat_mode=RepeatMode.OFF, items=3
            ),
            items=[self.queue_item],
            session_id=SESSION_ID,
        )
        self.player = _protocol(
            protocol_id=PLAYER_ID,
            group_members=[],
            fetches_files=True,
            requires_complete_files=False,
        )
        self.player.get_supported_sample_rates.return_value = [(44100, 16), (48000, 24)]
        # the pacing arguments of every encode that was started
        self.pacing: list[list[str]] = []

        ctrl = self.ctrl = MagicMock()
        ctrl.base_url = BASE_URL
        ctrl._open_item_streams = {}
        ctrl._ended_item_streams = {}
        ctrl._active_output_streams = 0
        ctrl._requested_item_ids.return_value = set()
        ctrl._release_abandoned_item_sources = AsyncMock()
        ctrl._file_streams = KeptStreams()
        ctrl._delivery_choices = {}
        ctrl._lossy_sources = {}
        # bind the real methods: the mocked self would silently swallow them otherwise
        for name in (
            "resolve_stream_url",
            "serves_as_file",
            "stream_url_serves_as_file",
            "item_delivery",
            "_can_deliver",
            "_can_be_served_in_parts",
            "_fades_into_next_item",
            "_plays_again_with_its_mixes",
            "_fits_in_file",
            "_delivery_choice",
            "_settle_delivery",
            "sent_in_parts",
            "_source_is_lossy",
            "_item_codec",
            "_streams_as_hls",
            "_goes_out_as_hls",
            "_item_audio_input",
            "_select_item_crossfade_mode",
            "_serve_file",
            "_declared_length",
            "_send_file_part",
            "_encode_file",
            "_part_audio_input",
            "_player_encode",
            "_log_cut_off",
            "_wait_for_source_length",
        ):
            setattr(ctrl, name, MethodType(getattr(StreamsController, name), ctrl))
        ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
        ctrl.mass.player_queues.get.return_value = self.queue_data.queue
        ctrl.mass.player_queues.queue_data.return_value = self.queue_data
        ctrl.mass.player_queues.get_item.return_value = self.queue_item
        ctrl.mass.players.get_output_protocol.return_value = self.player
        ctrl.mass.config.get_raw_core_config_value.return_value = 8
        ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
        ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
        ctrl.audio.item_output_format.return_value = output_format
        ctrl.audio.fade_into_pending.return_value = False
        ctrl.audio.get_player_output_plan.return_value = MagicMock(
            filter_params=list(filter_params)
        )
        ctrl.audio.get_queue_item_stream = MagicMock(side_effect=self._item_stream)
        # a source that is asked to open has nothing more to tell, unless a test lets it
        ctrl.audio.get_audio_buffer = AsyncMock(return_value=self.buffer)
        ctrl.mass.create_task = MagicMock(side_effect=_run_as_task)

    @property
    def encodes(self) -> int:
        """Return how many encodes were started."""
        return int(self.ctrl.audio.get_queue_item_stream.call_count)

    @property
    def file(self) -> FileStream:
        """Return the file the player fetches the track as."""
        (file,) = self.ctrl._file_streams._streams[PLAYER_ID].values()
        assert isinstance(file, FileStream)
        return file

    async def decode(self, *, finished: bool = True) -> None:
        """
        Put the audio of the track in its buffer.

        :param finished: Whether the source was read out, so the buffer knows it holds it all.
        """
        second = self.pcm_format.pcm_sample_size
        for start in range(0, len(self.pcm), second):
            await self.buffer._put(self.pcm[start : start + second])
        if finished:
            await self.buffer._set_eof()

    def request(
        self,
        byte_range: str | None = None,
        *,
        method: str = "GET",
        wanted: int | None = None,
        stall_at: int | None = None,
        address: str = PLAYER_ADDRESS,
    ) -> tuple[web.Request, _Download]:
        """
        Build a request of the player for the track.

        :param byte_range: The value of its Range header, if it has one.
        :param method: The method of the request.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        :param stall_at: The bytes after which the player stops reading for a while.
        :param address: The address the request comes from.
        """
        download = _Download(wanted, stall_at, address)
        request = make_mocked_request(
            method,
            f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.{self.fmt}",
            headers={"Range": byte_range} if byte_range else None,
            match_info={
                "session_id": SESSION_ID,
                "queue_id": QUEUE_ID,
                "queue_item_id": ITEM_ID,
                "player_id": PLAYER_ID,
                "fmt": self.fmt,
            },
            writer=download.writer,
            protocol=download.protocol,
            transport=download.transport,
        )
        return request, download

    async def fetch(
        self, byte_range: str | None = None, *, method: str = "GET", wanted: int | None = None
    ) -> tuple[web.StreamResponse, bytes]:
        """
        Let the player fetch the track, or a part of it, and return the response and its body.

        :param byte_range: The value of the Range header, if the request has one.
        :param method: The method of the request.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        """
        request, download = self.request(byte_range, method=method, wanted=wanted)
        resp = await StreamsController.serve_queue_item_stream(self.ctrl, request)
        return resp, bytes(download.body)

    async def fetch_from(
        self, address: str, byte_range: str | None = None, *, wanted: int | None = None
    ) -> bytes:
        """
        Let a player at another address fetch the track, or a part of it, and return the body.

        :param address: The address the request comes from.
        :param byte_range: The value of the Range header, if the request has one.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        """
        request, download = self.request(byte_range, wanted=wanted, address=address)
        await StreamsController.serve_queue_item_stream(self.ctrl, request)
        return bytes(download.body)

    def _item_stream(
        self, queue_item: QueueItem, pcm_format: AudioFormat, seek_position_ms: int, **kwargs: Any
    ) -> AsyncGenerator[bytes]:
        assert queue_item is self.queue_item
        if not kwargs["consumer_connected"]():
            # nothing is read for a player that has gone, and that is no failure
            return _no_audio()
        return self.buffer.get_stream(
            output_format=pcm_format, seek_position_ms=seek_position_ms, exact_seek=True
        )


@pytest.fixture
def rig() -> _Rig:
    """Return a rig with a track of twelve seconds, which is a little over two megabytes."""
    return _Rig(_tone(12), duration=12)


@pytest.fixture
def passthrough_encoder(rig: _Rig) -> Iterator[list[list[str]]]:
    """Hand the audio to the player as it comes, and return the pacing of every encode."""

    async def _passthrough(
        audio_input: AsyncGenerator[bytes], extra_input_args: list[str], **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        rig.pacing.append(extra_input_args)
        async with aclosing(audio_input):
            async for chunk in audio_input:
                yield chunk

    with (
        patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _passthrough),
        patch("music_assistant.controllers.streams.file_stream.PROBE_GRACE", 0.05),
    ):
        yield rig.pacing


def _burst(pacing: list[str]) -> float:
    """Return the seconds of audio an encode hands over at once when it starts."""
    assert pacing[:2] == ["-readrate", "1.0"]
    assert pacing[4:] == ["-readrate_catchup", "2"]
    assert pacing[2] == "-readrate_initial_burst"
    return float(pacing[3])


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_plain_request_gets_the_whole_file(rig: _Rig) -> None:
    """A request without a range gets the header and the whole track, with its length."""
    await rig.decode()

    resp, body = await rig.fetch()

    assert resp.status == 200
    assert resp.content_length == len(body) == HEADER_SIZE + len(rig.pcm)
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["contentFeatures.dlna.org"] == DLNA_CONTENT_FEATURES_FILE
    assert resp.headers["Content-Type"].startswith("audio/wav")
    assert "Content-Range" not in resp.headers
    assert body[:4] == b"RIFF"
    assert body[HEADER_SIZE:] == rig.pcm
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(QUEUE_ID, ITEM_ID)
    assert rig.ctrl._active_output_streams == 0
    assert rig.ctrl._open_item_streams == {}


@pytest.mark.usefixtures("passthrough_encoder")
async def test_no_part_of_a_resumed_track_fades_in(rig: _Rig) -> None:
    """A resumed track is a file without its fade-in, from the request that settles it."""
    streamdetails = rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.fade_in = True
    fade_in_per_encode: list[bool] = []

    def _item_stream(queue_item: QueueItem, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        assert queue_item.streamdetails is not None
        fade_in_per_encode.append(queue_item.streamdetails.fade_in)
        return rig._item_stream(queue_item, *args, **kwargs)

    rig.ctrl.audio.get_queue_item_stream.side_effect = _item_stream
    await rig.decode()

    await rig.fetch(method="HEAD")
    # a probe settles nothing
    assert streamdetails.fade_in
    first, _ = await rig.fetch(f"bytes={100 * KIB_16}-")
    second, _ = await rig.fetch()

    assert (first.status, second.status) == (206, 200)
    assert fade_in_per_encode
    assert not any(fade_in_per_encode)


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    ("byte_range", "first", "last"),
    [
        ("bytes=0-", 0, None),
        # where a Sonos asks to go on, and where a WiiM lands after a seek
        (f"bytes={100 * KIB_16}-", 100 * KIB_16, None),
        ("bytes=1500001-", 1500001, None),
        ("bytes=1800000-1899999", 1800000, 1899999),
        ("bytes=20-99", 20, 99),
        ("bytes=-128", HEADER_SIZE + 12 * BYTES_PER_SECOND - 128, None),
    ],
)
async def test_a_range_request_gets_that_part_of_the_file(
    rig: _Rig, byte_range: str, first: int, last: int | None
) -> None:
    """Every part is cut out of the same file, whatever byte it starts on."""
    await rig.decode()
    _, whole_file = await rig.fetch()
    size = len(whole_file)
    last = size - 1 if last is None else last

    resp, body = await rig.fetch(byte_range)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes {first}-{last}/{size}"
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.content_length == last - first + 1
    assert body == whole_file[first : last + 1]


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("past_the_end", [0, 5000])
async def test_a_part_at_or_past_the_end_is_refused_with_the_size(
    rig: _Rig, past_the_end: int
) -> None:
    """A range that starts at or past the end gets a 416 that tells the size of the file."""
    await rig.decode()
    size = HEADER_SIZE + len(rig.pcm)

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={size + past_the_end}-")

    assert refusal.value.headers["Content-Range"] == f"bytes */{size}"
    assert rig.encodes == 0


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("byte_range", [None, "bytes=100000-"])
async def test_a_head_request_gets_the_length_without_opening_the_track(
    rig: _Rig, byte_range: str | None
) -> None:
    """A HEAD request is answered like its GET, without a body and without any audio read."""
    await rig.decode()
    size = HEADER_SIZE + len(rig.pcm)

    resp, body = await rig.fetch(byte_range, method="HEAD")

    assert resp.status == (206 if byte_range else 200)
    assert resp.content_length == (size - 100000 if byte_range else size)
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert body == b""
    assert rig.encodes == 0
    rig.ctrl.audio.claim_item.assert_not_called()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_went_out_as_a_file_once_its_audio_was_asked_for(rig: _Rig) -> None:
    """A request for the audio settles that the track went out as a file, for its session only."""
    await rig.decode()

    await rig.fetch(method="HEAD")
    assert rig.ctrl.sent_in_parts(QUEUE_ID, ITEM_ID) is False

    await rig.fetch()
    assert rig.ctrl.sent_in_parts(QUEUE_ID, ITEM_ID) is True

    rig.queue_data.session_id = "sess2"
    assert rig.ctrl.sent_in_parts(QUEUE_ID, ITEM_ID) is False


def _play(rig: _Rig, queue_item: QueueItem) -> None:
    """
    Let the queue of the rig play the given item, and run what the stream hands to the loop.

    :param rig: The rig.
    :param queue_item: The item the queue plays now.
    """
    rig.queue_data.queue.current_item = queue_item
    rig.ctrl.mass.loop = asyncio.get_running_loop()


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("byte_range", [None, f"bytes={100 * KIB_16}-", "bytes=-128"])
async def test_a_player_that_asks_again_for_the_file_it_plays_is_heard(
    rig: _Rig, byte_range: str | None
) -> None:
    """A player that comes back for the file of the item it plays has resumed or seeked."""
    await rig.decode()
    _play(rig, rig.queue_item)

    await rig.fetch()
    await asyncio.sleep(0)
    rig.player.on_file_requested_again.assert_not_called()

    await rig.fetch(byte_range)
    await asyncio.sleep(0)
    rig.player.on_file_requested_again.assert_called_once_with()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_fetched_ahead_again_is_no_resume_or_seek(rig: _Rig) -> None:
    """A player that asks again for the file of the next item does not resume or seek."""
    await rig.decode()
    _play(rig, QueueItem(queue_id=QUEUE_ID, queue_item_id="item0", name="item0", duration=60))

    await rig.fetch()
    await rig.fetch("bytes=-128")
    await asyncio.sleep(0)

    rig.player.on_file_requested_again.assert_not_called()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_head_or_refused_request_again_is_no_resume_or_seek(rig: _Rig) -> None:
    """A HEAD request and a part past the end that gets a 416 do not count as a request again."""
    await rig.decode()
    _play(rig, rig.queue_item)
    await rig.fetch()

    await rig.fetch(f"bytes={100 * KIB_16}-", method="HEAD")
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await rig.fetch(f"bytes={HEADER_SIZE + len(rig.pcm)}-")
    await asyncio.sleep(0)

    rig.player.on_file_requested_again.assert_not_called()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_asked_under_a_group_id_outlives_a_change_of_its_leader(rig: _Rig) -> None:
    """
    The file a url of a group names stays the same when another leader renders it.

    The url names the group; the protocol of its leader renders the file and gets the callbacks.
    """
    await rig.decode()
    _play(rig, rig.queue_item)
    old_leader = _protocol(
        protocol_id="old_leader",
        group_members=[],
        fetches_files=True,
        requires_complete_files=False,
    )
    new_leader = _protocol(
        protocol_id="new_leader",
        group_members=[],
        fetches_files=True,
        requires_complete_files=False,
    )
    rig.ctrl.mass.players.get_output_protocol.return_value = old_leader
    resp, whole_file = await rig.fetch()

    rig.ctrl.mass.players.get_output_protocol.return_value = new_leader
    again, start = await rig.fetch("bytes=0-", wanted=KIB_16)
    await asyncio.sleep(0)

    assert again.headers["Content-Range"] == f"bytes 0-{len(whole_file) - 1}/{resp.content_length}"
    assert start == whole_file[:KIB_16]
    assert rig.encodes == 1
    assert rig.ctrl.audio.get_player_output_plan.call_args.kwargs["protocol_id"] == "old_leader"
    assert list(rig.ctrl._file_streams._streams) == [PLAYER_ID]
    old_leader.on_file_requested_again.assert_not_called()
    new_leader.on_file_requested_again.assert_called_once_with()


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_parts_of_a_file_after_a_change_of_its_leader_get_the_dsp_of_the_new_leader(
    rig: _Rig,
) -> None:
    """A part encoded after the group got another leader is processed for that leader."""
    await rig.decode()
    _play(rig, rig.queue_item)
    old_leader = _protocol(
        protocol_id="old_leader",
        group_members=[],
        fetches_files=True,
        requires_complete_files=False,
    )
    new_leader = _protocol(
        protocol_id="new_leader",
        group_members=[],
        fetches_files=True,
        requires_complete_files=False,
    )
    rig.ctrl.mass.players.get_output_protocol.return_value = old_leader
    await rig.fetch()

    rig.ctrl.mass.players.get_output_protocol.return_value = new_leader
    await rig.fetch(f"bytes={HEAD_SIZE}-")

    assert rig.encodes == 2
    assert rig.ctrl.audio.get_player_output_plan.call_args.kwargs["protocol_id"] == "new_leader"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_player_that_does_not_fetch_files_keeps_its_stream(rig: _Rig) -> None:
    """Without the property a range is not answered, and no length or part is announced."""
    await rig.decode()
    rig.player.fetches_files = False
    rig.player.requires_content_length = False

    resp, _ = await rig.fetch("bytes=100000-", method="HEAD")

    assert resp.status == 200
    assert resp.content_length is None
    assert resp.headers["Accept-Ranges"] == "none"
    assert resp.headers["contentFeatures.dlna.org"] == DLNA_CONTENT_FEATURES
    assert "Content-Range" not in resp.headers


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_that_ends_short_of_its_declared_length(rig: _Rig) -> None:
    """The body ends where the audio ends, and from then on the file has its real size."""
    rig.pcm = rig.pcm[: round(11.6 * BYTES_PER_SECOND)]
    # not decoded to its end yet, so the file declares the duration plus a second
    await rig.decode(finished=False)
    declared = HEADER_SIZE + 13 * BYTES_PER_SECOND
    real = HEADER_SIZE + len(rig.pcm)

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert head.content_length == resp.content_length == declared
    assert len(body) == real
    assert body[HEADER_SIZE:] == rig.pcm
    # no silence was added, so the connection is closed on the missing rest
    assert not resp.keep_alive

    for start in (real, declared - 1):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
            await rig.fetch(f"bytes={start}-")
        assert refusal.value.headers["Content-Range"] == f"bytes */{real}"

    resp, tail = await rig.fetch(f"bytes={real - 5000}-")
    assert resp.headers["Content-Range"] == f"bytes {real - 5000}-{real - 1}/{real}"
    assert tail == body[-5000:]


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_part_that_starts_past_the_real_end_finds_that_end(rig: _Rig) -> None:
    """A player that asks for a part the audio never reaches gets nothing, and then the size."""
    rig.pcm = rig.pcm[: round(11.6 * BYTES_PER_SECOND)]
    await rig.decode(finished=False)
    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    real = HEADER_SIZE + len(rig.pcm)

    _, body = await rig.fetch(f"bytes={real + 40000}-")

    assert body == b""
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"


async def _short_track(rig: _Rig) -> tuple[int, int]:
    """
    Let a player that needs complete files ask for a track that ends before its declared length.

    :param rig: The rig.
    :return: The size the file declares, and the offset in it where its audio ends.
    """
    rig.player.requires_complete_files = True
    rig.pcm = rig.pcm[: round(11.6 * BYTES_PER_SECOND)]
    # not decoded to its end yet, so the file declares the duration plus a second
    await rig.decode(finished=False)
    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    return HEADER_SIZE + 13 * BYTES_PER_SECOND, HEADER_SIZE + len(rig.pcm)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_that_must_be_complete_is_filled_up_with_silence(rig: _Rig) -> None:
    """For a player that needs complete files, silence follows audio that ends early."""
    declared, real = await _short_track(rig)

    resp, body = await rig.fetch()

    assert resp.content_length == len(body) == declared
    assert body[HEADER_SIZE:real] == rig.pcm
    assert body[real:] == bytes(declared - real)
    # the body has the length it announced, so the connection stays
    assert resp.keep_alive
    # the file keeps the size it declared
    head, _ = await rig.fetch(method="HEAD")
    assert head.content_length == declared
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={declared}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{declared}"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_part_past_the_audio_of_a_file_that_must_be_complete_is_silence(rig: _Rig) -> None:
    """A part at or past where the audio ended is silence, and reads nothing of the track."""
    declared, real = await _short_track(rig)
    _, body = await rig.fetch()
    encodes = rig.encodes

    for start in (real, real + 40001, declared - 1):
        resp, part = await rig.fetch(f"bytes={start}-")
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes {start}-{declared - 1}/{declared}"
        assert part == bytes(declared - start)
    assert rig.encodes == encodes

    # a part that starts in the audio gets what is left of it, and the silence after it
    _, tail = await rig.fetch(f"bytes={real - 5000}-")
    assert tail == body[real - 5000 :]
    _, part = await rig.fetch(f"bytes={real - 5000}-{real + 99}")
    assert part == body[real - 5000 : real + 100]


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_part_the_audio_never_reaches_of_a_file_that_must_be_complete(rig: _Rig) -> None:
    """A player that asks first for a part past the end of the audio gets that part as silence."""
    declared, real = await _short_track(rig)
    start = real + 40000

    resp, body = await rig.fetch(f"bytes={start}-")

    assert resp.status == 206
    assert resp.content_length == len(body) == declared - start
    assert body == bytes(declared - start)
    assert resp.keep_alive
    resp, _ = await rig.fetch(f"bytes={real}-")
    assert resp.headers["Content-Range"] == f"bytes {real}-{declared - 1}/{declared}"


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("ending", ["audio-taken-away", "player-gone", "session-replaced"])
async def test_an_encode_that_ends_for_another_reason_is_not_filled_up(
    rig: _Rig, ending: str
) -> None:
    """Only audio that was read to its end for a player that stayed is followed by silence."""
    declared, real = await _short_track(rig)
    part = None if ending != "player-gone" else f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND}-"
    request, download = rig.request(part, stall_at=3 * BYTES_PER_SECOND)
    if ending == "player-gone":
        # nothing is read for a player that hung up before its encode started
        download.hang_up()
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    if ending != "player-gone":
        await download.stalled.wait()
        if ending == "audio-taken-away":
            await rig.buffer.clear()
        else:
            rig.queue_data.session_id = "sess2"
        download.resume.set()
    resp = await task

    assert len(download.body) < real
    assert not resp.keep_alive
    assert rig.file.size == declared
    assert rig.file.audio_end is None


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_that_misses_too_much_is_not_filled_up() -> None:
    """A track that is far shorter than its item lists ends where its audio does."""
    rig = _Rig(_tone(12), duration=12 + MAX_FILL_SECONDS)
    rig.player.requires_complete_files = True
    await rig.decode(finished=False)
    declared = HEADER_SIZE + (13 + MAX_FILL_SECONDS) * BYTES_PER_SECOND
    real = HEADER_SIZE + len(rig.pcm)

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert head.content_length == resp.content_length == declared
    assert body[HEADER_SIZE:] == rig.pcm
    assert rig.file.audio_end is None
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_that_misses_the_most_it_is_filled_up_with() -> None:
    """A file that misses exactly as much as is filled up still reaches its declared size."""
    rig = _Rig(_tone(12), duration=11 + MAX_FILL_SECONDS)
    rig.player.requires_complete_files = True
    await rig.decode(finished=False)
    declared = HEADER_SIZE + (12 + MAX_FILL_SECONDS) * BYTES_PER_SECOND
    real = HEADER_SIZE + len(rig.pcm)

    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert resp.content_length == len(body) == declared
    assert body[real:] == bytes(declared - real)
    assert rig.file.audio_end == real


@pytest.mark.usefixtures("passthrough_encoder")
async def test_more_audio_than_declared_is_cut_off() -> None:
    """A track that runs longer than its file declared ends at the declared length."""
    rig = _Rig(_tone(12), duration=10)
    await rig.decode(finished=False)
    # its source reports no length, so the file declares the duration plus a second
    declared = HEADER_SIZE + 11 * BYTES_PER_SECOND
    # the file is made before the track is decoded to its end
    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()

    resp, body = await rig.fetch()

    assert resp.content_length == len(body) == declared
    assert body[HEADER_SIZE:] == rig.pcm[: 11 * BYTES_PER_SECOND]
    rig.ctrl.logger.debug.assert_any_call(
        "%s has %s%s seconds more audio than its file declared, which is cut off",
        ITEM_ID,
        "",
        1.0,
    )


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_that_holds_all_of_its_audio_reports_nothing_cut_off(rig: _Rig) -> None:
    """Only audio past the declared length is reported as cut off."""
    await rig.decode()

    await rig.fetch()

    assert not any(
        "cut off" in call.args[0] for call in rig.ctrl.logger.debug.call_args_list if call.args
    )


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_that_is_longer_than_its_item_lists_plays_to_its_end() -> None:
    """A file is as long as the audio its source reports, whatever duration its item lists."""
    rig = _Rig(_tone(12.4), duration=8)
    rig.buffer.source_duration = 12
    await rig.decode(finished=False)
    declared = HEADER_SIZE + 13 * BYTES_PER_SECOND
    real = HEADER_SIZE + len(rig.pcm)
    request, download = rig.request(stall_at=3 * BYTES_PER_SECOND)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await download.stalled.wait()

    # the source is read out while the player fetches the file
    await rig.buffer._set_eof()
    download.resume.set()
    resp = await task

    assert resp.content_length == declared
    assert bytes(download.body[HEADER_SIZE:]) == rig.pcm
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_whose_source_reports_a_fraction_declares_little_more_than_it_has() -> None:
    """A length with a fraction of a second gets a small margin instead of a second."""
    rig = _Rig(_tone(12.4), duration=12)
    rig.buffer.source_duration = 12.4
    await rig.decode(finished=False)
    declared = HEADER_SIZE + round((12.4 + PRECISE_LENGTH_MARGIN) * 44100) * 4
    real = HEADER_SIZE + len(rig.pcm)

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert head.content_length == resp.content_length == declared
    assert body[HEADER_SIZE:] == rig.pcm
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_track_that_is_shorter_than_its_item_lists_ends_where_its_audio_ends() -> None:
    """Of the duration of an item and the length of its source the longer one is declared."""
    rig = _Rig(_tone(8.4), duration=12)
    rig.buffer.source_duration = 8
    await rig.decode(finished=False)
    declared = HEADER_SIZE + 13 * BYTES_PER_SECOND
    real = HEADER_SIZE + len(rig.pcm)

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert head.content_length == resp.content_length == declared
    assert body[HEADER_SIZE:] == rig.pcm
    assert not resp.keep_alive
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    ("byte_range", "wanted"),
    [
        # the header of the file, and gone
        (None, HEADER_SIZE),
        # gone before anything of the part was sent
        (f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND}-", 0),
    ],
)
async def test_a_request_of_a_player_that_has_gone_keeps_the_size(
    rig: _Rig, byte_range: str | None, wanted: int
) -> None:
    """An encode that reads nothing, because its player hung up, is not the end of the track."""
    await rig.decode()
    size = HEADER_SIZE + len(rig.pcm)
    request, download = rig.request(byte_range, wanted=wanted)
    if not wanted:
        download.hang_up()

    await StreamsController.serve_queue_item_stream(rig.ctrl, request)

    assert rig.encodes == 1

    resp, _ = await rig.fetch(method="HEAD")
    assert resp.content_length == size
    _, body = await rig.fetch(f"bytes={size - 5000}-")
    assert body == rig.pcm[-5000:]


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_fetched_to_its_end_was_served_to_its_end(rig: _Rig) -> None:
    """A player that got the last byte of the file got all of the track."""
    await rig.decode()

    # a player that pauses halfway hangs up
    await rig.fetch(wanted=HEADER_SIZE + 6 * BYTES_PER_SECOND)
    rig.ctrl._mark_served_to_end.assert_not_called()

    # the rest of it, as a player asks for it after a pause
    await rig.fetch(f"bytes={HEADER_SIZE + len(rig.pcm) - 5000}-")
    rig.ctrl._mark_served_to_end.assert_called_once_with(QUEUE_ID, SESSION_ID, ITEM_ID)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_whose_audio_ends_short_was_served_to_its_real_end(rig: _Rig) -> None:
    """A track that ends before its declared length was all sent once its audio ran out."""
    rig.pcm = rig.pcm[: round(11.6 * BYTES_PER_SECOND)]
    await rig.decode()

    await rig.fetch()

    rig.ctrl._mark_served_to_end.assert_called_once_with(QUEUE_ID, SESSION_ID, ITEM_ID)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_whose_source_failed_was_not_served_to_its_end(rig: _Rig) -> None:
    """Audio that breaks off is no end of the track."""
    await rig.decode()

    async def _failing_stream(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield rig.pcm[:BYTES_PER_SECOND]
        raise AudioError("the source broke off")

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_failing_stream)

    await rig.fetch()

    rig.ctrl._mark_served_to_end.assert_not_called()


@pytest.mark.usefixtures("unpaced_encoder")
async def test_a_look_for_a_tag_at_the_end_of_an_mp3_is_no_end_of_the_track() -> None:
    """The last bytes of an MP3 that a renderer reads before it plays carry none of the audio."""
    rig = _Rig(_tone(12), duration=12, output_format=MP3_44K)
    size = mp3_frame_offset(mp3_frame_count(13 * 44100), 44100)

    await rig.fetch(f"bytes={size - 128}-")

    rig.ctrl._mark_served_to_end.assert_not_called()


async def test_a_track_that_stops_before_its_end_keeps_its_declared_size(rig: _Rig) -> None:
    """Audio that is taken away is not the end of the track."""
    await rig.decode(finished=False)
    declared = HEADER_SIZE + 13 * BYTES_PER_SECOND
    request, download = rig.request(stall_at=3 * BYTES_PER_SECOND)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await download.stalled.wait()

    # the queue gives up the audio of the track while the player reads it
    await rig.buffer.clear()
    download.resume.set()
    await task

    assert len(download.body) < declared
    resp, _ = await rig.fetch(method="HEAD")
    assert resp.content_length == declared


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_source_that_fails_ends_the_body_and_leaves_the_declared_size(rig: _Rig) -> None:
    """Audio that breaks off is reported, and says nothing about where the track ends."""
    await rig.decode()
    size = HEADER_SIZE + len(rig.pcm)

    async def _failing_stream(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield rig.pcm[:BYTES_PER_SECOND]
        raise AudioError("the source broke off")

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_failing_stream)

    resp, body = await rig.fetch()

    assert len(body) == HEADER_SIZE + BYTES_PER_SECOND
    assert not resp.keep_alive
    rig.ctrl.logger.error.assert_called_once()
    assert rig.ctrl._active_output_streams == 0
    resp, _ = await rig.fetch(method="HEAD")
    assert resp.content_length == size


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_of_an_item_that_starts_at_a_position() -> None:
    """After a seek by Music Assistant the file is the rest of the track."""
    rig = _Rig(_tone(12), duration=12, seek_position=5)
    await rig.decode()
    rest = rig.pcm[5 * BYTES_PER_SECOND :]

    resp, body = await rig.fetch()
    _, part = await rig.fetch(f"bytes={HEADER_SIZE + 4 * BYTES_PER_SECOND + 2}-")

    assert resp.content_length == HEADER_SIZE + len(rest)
    assert body[HEADER_SIZE:] == rest
    assert part == rest[4 * BYTES_PER_SECOND + 2 :]


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_from_a_position_of_a_track_that_is_longer_than_its_item_lists() -> None:
    """After a seek by Music Assistant the file is what the source has left of the track."""
    rig = _Rig(_tone(12.4), duration=8, seek_position=5)
    rig.buffer.source_duration = 12
    await rig.decode(finished=False)
    rest = rig.pcm[5 * BYTES_PER_SECOND :]

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    _, body = await rig.fetch()

    assert head.content_length == HEADER_SIZE + (13 - 5) * BYTES_PER_SECOND
    assert body[HEADER_SIZE:] == rest


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_second_request_ends_the_encode_of_the_first(rig: _Rig) -> None:
    """A player that asks for another part has left the part it was reading."""
    await rig.decode()
    first_request, first = rig.request(stall_at=3 * BYTES_PER_SECOND)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, first_request))
    await first.stalled.wait()
    first.transport.abort.assert_not_called()

    resp, body = await rig.fetch(f"bytes={100 * KIB_16}-")

    first.transport.abort.assert_called_once()
    first.resume.set()
    first_resp = await task
    assert resp.content_length == len(body)
    assert len(first.body) < HEADER_SIZE + len(rig.pcm)
    assert not first_resp.keep_alive
    assert rig.encodes == 2
    assert rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_speaker_that_asks_for_the_same_file_ends_no_encode_of_another(
    rig: _Rig,
) -> None:
    """A speaker that leaves a group asks for its own part twice, and the new leader reads on."""
    await rig.decode()
    _, whole_file = await rig.fetch()
    seek = 100 * KIB_16
    leader_request, leader = rig.request(f"bytes={seek}-", stall_at=BYTES_PER_SECOND)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, leader_request))
    await leader.stalled.wait()

    for leaving_at in (seek + 10 * KIB_16, seek + 19 * KIB_16):
        await rig.fetch_from(OTHER_ADDRESS, f"bytes={leaving_at}-", wanted=KIB_16)

    leader.transport.abort.assert_not_called()
    leader.resume.set()
    resp = await task
    assert bytes(leader.body) == whole_file[seek:]
    assert resp.keep_alive
    assert rig.ctrl._active_output_streams == 0


@pytest.fixture
def long_rig() -> _Rig:
    """Return a rig with a track of a hundred seconds."""
    return _Rig(_tone(100), duration=100)


class _Speakers:
    """The requests of several speakers for one file, each answered beside the others."""

    def __init__(self, rig: _Rig) -> None:
        """
        Initialize the speakers.

        :param rig: The rig that serves the file.
        """
        self._rig = rig
        self.downloads: list[_Download] = []
        self._tasks: list[asyncio.Task[web.StreamResponse]] = []

    async def ask(
        self, address: str, start: int | None, *, reads: int | None = 0, wanted: int | None = None
    ) -> _Download:
        """
        Let a speaker ask for the file from an offset, and read some of it.

        :param address: The address of the speaker.
        :param start: Offset in the file its part starts at, None for a request without a range.
        :param reads: The bytes after which it stops reading for a while, None to read on.
        :param wanted: The bytes after which it hangs up, None for all it gets.
        """
        request, download = self._rig.request(
            f"bytes={start}-" if start is not None else None,
            wanted=wanted,
            stall_at=reads,
            address=address,
        )
        task = asyncio.create_task(
            StreamsController.serve_queue_item_stream(self._rig.ctrl, request)
        )
        self.downloads.append(download)
        self._tasks.append(task)
        waits = [asyncio.create_task(download.stalled.wait()), task]
        done, _ = await asyncio.wait(waits, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        waits[0].cancel()
        assert done, "the speaker neither stopped reading nor got its part"
        return download

    async def read_on(self) -> None:
        """Let every speaker read on to the end of its part."""
        for download in self.downloads:
            download.resume.set()
        await asyncio.wait_for(asyncio.gather(*self._tasks), 10)


def _second(seconds: float) -> int:
    """
    Return the offset in a 16 bit file of a moment in it.

    :param seconds: The moment, in seconds from the start of the audio.
    """
    return HEADER_SIZE + round(seconds * 44100) * 4


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_change_of_leader_as_measured_ends_no_encode_of_the_other_speaker(
    long_rig: _Rig,
) -> None:
    """The requests of a group that changes its leader all start in what the file has sent."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    # the old leader read the file from its start, up to about 7.46 megabytes
    downloading = await speakers.ask(PLAYER_ADDRESS, None, reads=7461308)

    # the new coordinator asks for its part, the old leader for where its download stopped,
    # and both once more
    first = await speakers.ask(OTHER_ADDRESS, 5816320)
    again = await speakers.ask(PLAYER_ADDRESS, 7461308, reads=145776)
    part = await speakers.ask(OTHER_ADDRESS, 5816320)
    rest = await speakers.ask(PLAYER_ADDRESS, 7607084)

    # every request ended the one before it of its own speaker, and none of the other
    aborts = [download.transport.abort.call_count for download in speakers.downloads]
    assert aborts == [1, 1, 1, 0, 0]
    await speakers.read_on()
    assert not first.body
    assert bytes(part.body) == long_rig.pcm[5816320 - HEADER_SIZE :]
    assert bytes(rest.body) == long_rig.pcm[7607084 - HEADER_SIZE :]
    assert len(again.body) < len(long_rig.pcm) - 7461308
    assert len(downloading.body) < len(long_rig.pcm)
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    ("asked", "reads_beside"),
    [
        ("where the first speaker started", True),
        ("between the two speakers", True),
        ("where the speaker that passed has got", True),
        ("the byte after the last one handed out", True),
        ("a frame before the first speaker started", False),
        ("a frame past the last byte handed out", False),
    ],
)
async def test_a_speaker_reads_beside_the_others_from_what_the_file_has_sent(
    long_rig: _Rig, asked: str, reads_beside: bool
) -> None:
    """A request for a part that no speaker was sent ends the encodes that run."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    # a speaker stands still two seconds into its part, and one that passed it twenty
    started, passed = _second(10), _second(11)
    await speakers.ask(PLAYER_ADDRESS, started, reads=2 * BYTES_PER_SECOND)
    ahead = await speakers.ask(OTHER_ADDRESS, passed, reads=20 * BYTES_PER_SECOND)
    start = {
        "where the first speaker started": started,
        "between the two speakers": _second(20),
        "where the speaker that passed has got": passed + len(ahead.body),
        "the byte after the last one handed out": passed + ahead.handed,
        "a frame before the first speaker started": started - 4,
        "a frame past the last byte handed out": passed + ahead.handed + 4,
    }[asked]

    third = await speakers.ask("192.168.1.22", start, reads=None)

    assert bytes(third.body) == long_rig.pcm[start - HEADER_SIZE :]
    aborted = [download.transport.abort.called for download in speakers.downloads]
    assert aborted == [not reads_beside, not reads_beside, False]
    await speakers.read_on()
    complete = [
        bytes(download.body) == long_rig.pcm[begin - HEADER_SIZE :]
        for download, begin in zip(speakers.downloads, (started, passed, start), strict=True)
    ]
    assert complete == [reads_beside, reads_beside, True]
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_speaker_asks_again_for_bytes_of_a_write_that_did_not_return(
    long_rig: _Rig,
) -> None:
    """What was handed to a connection may have reached its speaker, also when the write fails."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    reading = await speakers.ask(PLAYER_ADDRESS, _second(10), reads=5 * BYTES_PER_SECOND)
    beside = await speakers.ask(OTHER_ADDRESS, _second(11))
    under_way = reading.handed - len(reading.body)
    assert under_way > 4

    # its connection breaks while a write is under way, of which it got the first half
    reading.hang_up()
    stopped = _second(10) + len(reading.body) + under_way // 8 * 4
    again = await speakers.ask(PLAYER_ADDRESS, stopped, reads=None)

    beside.transport.abort.assert_not_called()
    assert bytes(again.body) == long_rig.pcm[stopped - HEADER_SIZE :]
    await speakers.read_on()
    assert bytes(beside.body) == long_rig.pcm[11 * BYTES_PER_SECOND :]


@pytest.mark.usefixtures("passthrough_encoder")
async def test_speakers_spread_over_a_track_leave_one_encode(long_rig: _Rig) -> None:
    """A file is no way to read several parts of a track at once, each at playback speed."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    for number, second in enumerate((2, 34, 66, 98)):
        await speakers.ask(f"192.168.1.{20 + number}", _second(second))

    assert [download.connected for download in speakers.downloads] == [False, False, False, True]
    await speakers.read_on()
    assert [bool(download.body) for download in speakers.downloads] == [False, False, False, True]
    assert bytes(speakers.downloads[-1].body) == long_rig.pcm[98 * BYTES_PER_SECOND :]
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
async def test_speakers_that_ask_just_ahead_of_each_other_leave_one_encode(
    long_rig: _Rig,
) -> None:
    """Speakers that stay close together and each ask past what the others were sent gain nothing."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    start = _second(10)
    for number in range(6):
        download = await speakers.ask(
            f"192.168.1.{20 + number % 3}", start, reads=2 * BYTES_PER_SECOND
        )
        # the next speaker asks a second past what this one was handed
        start += download.handed + BYTES_PER_SECOND

        connected = [download.connected for download in speakers.downloads]
        assert connected == [False] * number + [True]

    await speakers.read_on()
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("hangs_up", [True, False])
async def test_a_speaker_asks_for_the_start_of_a_file_that_another_one_seeked_in(
    long_rig: _Rig, hangs_up: bool
) -> None:
    """A look at the start that is dropped ends nothing; a speaker that reads on from it takes over."""
    megabyte = 1024 * 1024
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    # a speaker read the first megabytes, and then seeked by itself
    await speakers.ask(PLAYER_ADDRESS, None, reads=None, wanted=2 * megabyte)
    seeked = await speakers.ask(PLAYER_ADDRESS, _second(50), reads=2 * BYTES_PER_SECOND)

    start = await speakers.ask(
        OTHER_ADDRESS, None, reads=megabyte, wanted=KIB_16 if hangs_up else None
    )

    if hangs_up:
        # and its own part, which the first speaker was sent, is read beside that one
        await speakers.ask(OTHER_ADDRESS, _second(51))
    assert seeked.transport.abort.called is not hangs_up
    await speakers.read_on()
    assert (len(start.body) == HEADER_SIZE + len(long_rig.pcm)) is not hangs_up
    assert (bytes(seeked.body) == long_rig.pcm[50 * BYTES_PER_SECOND :]) is hangs_up


@pytest.mark.usefixtures("passthrough_encoder")
async def test_speakers_read_beside_each_other_again_after_one_took_the_file_over(
    long_rig: _Rig,
) -> None:
    """A speaker that a take-over ended asks again for where it was, and the other for its part."""
    megabyte = 1024 * 1024
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    # the old leader read the first megabytes, seeked by itself and has nine seconds from there
    await speakers.ask(PLAYER_ADDRESS, None, reads=None, wanted=2 * megabyte)
    seeked = await speakers.ask(PLAYER_ADDRESS, _second(50), reads=9 * BYTES_PER_SECOND)
    # the new coordinator asks for the start first, and holds that request too long
    start = await speakers.ask(OTHER_ADDRESS, None, reads=megabyte)
    seeked.transport.abort.assert_called_once()

    # the old leader asks again for where its download stopped, the coordinator for its part
    stopped = _second(50) + len(seeked.body)
    again = await speakers.ask(PLAYER_ADDRESS, stopped)
    part = await speakers.ask(OTHER_ADDRESS, _second(52))

    assert start.transport.abort.called
    again.transport.abort.assert_not_called()
    part.transport.abort.assert_not_called()
    await speakers.read_on()
    assert bytes(again.body) == long_rig.pcm[stopped - HEADER_SIZE :]
    assert bytes(part.body) == long_rig.pcm[52 * BYTES_PER_SECOND :]
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
async def test_speakers_that_take_a_file_back_in_turn_leave_one_encode(long_rig: _Rig) -> None:
    """What a file had sent before a take-over is no second place to read at the same time."""
    await long_rig.decode()
    speakers = _Speakers(long_rig)
    # three speakers with a part of their own each, which ask again for where they were
    reached = {f"192.168.1.{20 + number}": _second(10 + 30 * number) for number in range(3)}
    first, second, third = reached
    turns = (first, second, first, second, third, second, third, first, third, first)
    for turn, address in enumerate(turns):
        download = await speakers.ask(address, reached[address], reads=2 * BYTES_PER_SECOND)
        reached[address] += len(download.body)

        connected = [download.connected for download in speakers.downloads]
        assert connected == [False] * turn + [True]

    await speakers.read_on()
    assert long_rig.ctrl._active_output_streams == 0


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_start_of_a_file_is_answered_from_memory(rig: _Rig) -> None:
    """A player that asks for the start again and drops that request costs no encode."""
    await rig.decode()
    _, whole_file = await rig.fetch()

    # a Sonos asks from the start before it resumes or seeks, and hangs up at once
    _, probe = await rig.fetch(wanted=KIB_16)
    # a WiiM reads up to 750 KiB of the start first
    _, read_ahead = await rig.fetch("bytes=0-", wanted=750 * 1024)
    _, inside = await rig.fetch("bytes=300000-399999")

    assert probe == whole_file[:KIB_16]
    assert read_ahead == whole_file[: 750 * 1024]
    assert inside == whole_file[300000:400000]
    assert rig.encodes == 1


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_queue_is_told_of_every_part_that_is_encoded(rig: _Rig) -> None:
    """A player that seeks or plays a track again gets its next track handed over again."""
    await rig.decode()
    loaded = rig.ctrl.mass.player_queues.track_loaded_in_buffer
    await rig.fetch()
    assert loaded.call_count == 1

    # the start again, dropped at once: nothing is encoded for it
    await rig.fetch(wanted=KIB_16)
    assert loaded.call_count == 1

    await rig.fetch(f"bytes={100 * KIB_16}-")
    await rig.fetch()

    assert loaded.call_count == 3
    loaded.assert_called_with(QUEUE_ID, ITEM_ID)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_player_that_reads_on_past_the_start_gets_an_encode(rig: _Rig) -> None:
    """What memory does not hold is encoded for a player that stays."""
    await rig.decode()
    _, whole_file = await rig.fetch()

    _, again = await rig.fetch()
    _, from_inside = await rig.fetch("bytes=1000000-")

    assert again == whole_file
    assert from_inside == whole_file[1000000:]
    assert rig.encodes == 3


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_restart_goes_on_when_the_request_before_it_ends(rig: _Rig) -> None:
    """A player that starts the file over and then drops the request it had gets all of it."""
    await rig.decode()
    first_request, first = rig.request(stall_at=3 * BYTES_PER_SECOND)
    first_task = asyncio.create_task(
        StreamsController.serve_queue_item_stream(rig.ctrl, first_request)
    )
    await first.stalled.wait()

    restart_request, restart = rig.request("bytes=0-")
    restart_task = asyncio.create_task(
        StreamsController.serve_queue_item_stream(rig.ctrl, restart_request)
    )
    await asyncio.sleep(0.01)
    first.hang_up()
    first.resume.set()
    await first_task
    await restart_task

    assert bytes(restart.body[HEADER_SIZE:]) == rig.pcm
    assert rig.encodes == 2


@pytest.mark.usefixtures("passthrough_encoder", "virtual_clock")
async def test_a_request_that_waits_after_the_start_leaves_the_file_to_a_newer_one(
    rig: _Rig,
) -> None:
    """A player that asks for its real part while its request for the start is open gets that."""
    await rig.decode()
    _, whole_file = await rig.fetch()
    start_request, start = rig.request("bytes=0-")
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, start_request))
    await asyncio.sleep(0.01)

    part_request, part = rig.request(f"bytes={100 * KIB_16}-", stall_at=0)
    part_task = asyncio.create_task(
        StreamsController.serve_queue_item_stream(rig.ctrl, part_request)
    )
    await task

    # the request for the start went no further than memory, and left the other one alone
    assert len(start.body) == 1024 * 1024
    assert part.connected
    part.resume.set()
    await part_task
    assert bytes(part.body) == whole_file[100 * KIB_16 :]
    assert rig.encodes == 2


class _Clock:
    """The clock of the files of a test, which moves only when the test moves it."""

    def __init__(self) -> None:
        """Initialize the clock."""
        self.now = 1000.0

    def monotonic(self) -> float:
        """Return the time."""
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Return the clock that the files of a test read."""
    clock = _Clock()
    monkeypatch.setattr(file_stream, "time", clock)
    return clock


async def _serve(rig: _Rig, request: web.Request) -> None:
    """
    Let the rig answer a request of a player.

    :param rig: The rig that serves the file.
    :param request: The request.
    """
    await StreamsController.serve_queue_item_stream(rig.ctrl, request)


@pytest.mark.usefixtures("passthrough_encoder", "clock")
async def test_every_encode_is_paced_with_its_burst_and_the_run_in_on_top(rig: _Rig) -> None:
    """The first request gets the head start of the file, and the dropped run-in costs none of it."""
    await rig.decode()
    seek = HEADER_SIZE + 6 * BYTES_PER_SECOND + BYTES_PER_SECOND // 2

    await rig.fetch(wanted=KIB_16)
    await rig.fetch(f"bytes={seek}-", wanted=KIB_16)

    # the first second went out in one write, and an encode starts a whole second before its
    # part: 1.5 s that the player never gets
    assert [_burst(pacing) for pacing in rig.pacing] == [60, 60 - 1 + 1.5]


def _hold_audio(rig: _Rig, until: asyncio.Event, error: AudioError | None = None) -> None:
    """
    Let every encode wait for its audio, as it does while ffmpeg starts.

    :param rig: The rig whose encodes wait.
    :param until: Set when the audio comes.
    :param error: What the source of the first encode raises then, instead of its audio.
    """
    item_stream = rig.ctrl.audio.get_queue_item_stream.side_effect
    errors = [error] if error is not None else []

    async def _held(**kwargs: Any) -> AsyncGenerator[bytes]:
        async with aclosing(item_stream(**kwargs)) as audio:
            await until.wait()
            if errors:
                raise errors.pop()
            async for chunk in audio:
                yield chunk

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_held)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_request_dropped_before_its_audio_costs_nothing(rig: _Rig, clock: _Clock) -> None:
    """A player that hangs up before an encode hands it anything leaves the next one all it had."""
    await rig.decode()
    seek = f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND + BYTES_PER_SECOND // 2}-"

    for _ in range(6):
        request, download = rig.request(seek)
        download.hang_up()
        await _serve(rig, request)
        clock.now += 0.02
    await rig.fetch(seek, wanted=KIB_16)

    assert [_burst(pacing) for pacing in rig.pacing] == [61.5] * 7


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize("ending", ["cancel", "disconnect", "error"])
async def test_an_encode_that_ends_before_its_audio_costs_nothing(
    rig: _Rig, clock: _Clock, ending: str
) -> None:
    """Cancelled, left by its player or failed: an encode without audio sent nothing."""
    await rig.decode()
    seek = f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND + BYTES_PER_SECOND // 2}-"
    started = asyncio.Event()
    _hold_audio(rig, started, AudioError("the source broke off") if ending == "error" else None)

    request, download = rig.request(seek)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await asyncio.sleep(0.01)
    if ending == "cancel":
        task.cancel()
    elif ending == "disconnect":
        download.hang_up()
    started.set()
    await asyncio.gather(task, return_exceptions=True)
    clock.now += 0.02
    await rig.fetch(seek, wanted=KIB_16)

    assert not download.body
    assert [_burst(pacing) for pacing in rig.pacing] == [61.5, 61.5]


@pytest.mark.usefixtures("passthrough_encoder", "clock")
async def test_audio_handed_to_a_player_that_was_still_there_counts_as_sent(rig: _Rig) -> None:
    """The bytes of a write that fails as the player hangs up may have reached it."""
    await rig.decode()

    request, download = rig.request(
        f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND + BYTES_PER_SECOND // 2}-", stall_at=0
    )
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await download.stalled.wait()
    download.hang_up()
    download.resume.set()
    await task
    await rig.fetch(f"bytes={HEADER_SIZE + 9 * BYTES_PER_SECOND + BYTES_PER_SECOND // 2}-")

    # the half second up to the next whole second went out with the write that failed
    assert not download.body
    assert download.handed == BYTES_PER_SECOND // 2
    assert [_burst(pacing) for pacing in rig.pacing] == [61.5, 61]


async def test_a_new_leader_gets_what_the_file_has_sent_at_once_any_number_of_times(
    long_rig: _Rig, clock: _Clock, passthrough_encoder: list[list[str]]
) -> None:
    """The speaker that takes a group over asks a few seconds behind where the file has got."""
    long_rig.queue_item.streamdetails.is_realtime = True  # type: ignore[union-attr]
    await long_rig.decode()
    request, download = long_rig.request(wanted=_second(20))
    await _serve(long_rig, request)
    reached = len(download.body)

    for change in range(8):
        clock.now += 5
        start = reached - 3 * BYTES_PER_SECOND
        address = (OTHER_ADDRESS, PLAYER_ADDRESS)[change % 2]
        request, download = long_rig.request(
            f"bytes={start}-", wanted=8 * BYTES_PER_SECOND, address=address
        )
        await _serve(long_rig, request)
        reached = start + len(download.body)

    # the three seconds the file had sent and the run-in, and the credit the clock builds
    # once what the first leader read is paid off
    assert [_burst(pacing) for pacing in passthrough_encoder[1:]] == [
        *[pytest.approx(4)] * 6,
        pytest.approx(4.5),
        pytest.approx(5),
    ]


@pytest.mark.parametrize(
    ("is_realtime", "read", "credit"), [(False, 70, 34), (True, 22, 12)], ids=["60", "12"]
)
async def test_a_request_that_goes_on_after_a_pause_gets_the_credit_the_clock_built(
    long_rig: _Rig,
    clock: _Clock,
    passthrough_encoder: list[list[str]],
    is_realtime: bool,
    read: int,
    credit: float,
) -> None:
    """A tenth of a second builds per second since the first request, at most the head start."""
    long_rig.queue_item.streamdetails.is_realtime = is_realtime  # type: ignore[union-attr]
    await long_rig.decode()
    request, download = long_rig.request(wanted=_second(read))
    await _serve(long_rig, request)

    # ten seconds of listening and a pause of thirty
    clock.now += 40
    await long_rig.fetch(f"bytes={len(download.body)}-", wanted=KIB_16)

    assert _burst(passthrough_encoder[-1]) == pytest.approx(credit + 1)


async def test_a_seek_back_gets_what_was_sent_at_once_up_to_where_that_stretch_ends(
    long_rig: _Rig, clock: _Clock, passthrough_encoder: list[list[str]]
) -> None:
    """Audio that left before goes as fast as the player takes it, the rest within the allowance."""
    long_rig.queue_item.streamdetails.is_realtime = True  # type: ignore[union-attr]
    await long_rig.decode()
    request, _ = long_rig.request(wanted=_second(30))
    await _serve(long_rig, request)
    clock.now += 30
    await long_rig.fetch(f"bytes={_second(70)}-", wanted=5 * BYTES_PER_SECOND)

    await long_rig.fetch(f"bytes={_second(10)}-", wanted=KIB_16)

    # the twenty seconds up to where the first stretch ends, the ten seconds of credit left
    # for what follows it, and the run-in
    assert _burst(passthrough_encoder[-1]) == pytest.approx(20 + 10 + 1)


async def test_a_seek_forward_into_audio_never_sent_gets_only_the_credit_there_is(
    long_rig: _Rig, clock: _Clock, passthrough_encoder: list[list[str]]
) -> None:
    """Right after a start the head start is spent, so a seek forward gets what the clock built."""
    long_rig.queue_item.streamdetails.is_realtime = True  # type: ignore[union-attr]
    await long_rig.decode()
    request, _ = long_rig.request(wanted=_second(12))
    await _serve(long_rig, request)
    clock.now += 2

    await long_rig.fetch(f"bytes={_second(60)}-", wanted=KIB_16)

    assert _burst(passthrough_encoder[-1]) == pytest.approx(2.2 + 1)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_an_encode_reads_the_track_a_second_before_its_part(rig: _Rig) -> None:
    """The audio before a part lets the filters settle, and is read from the exact position."""
    rig.queue_item.streamdetails.seek_position = 3  # type: ignore[union-attr]
    await rig.decode()

    await rig.fetch(f"bytes={HEADER_SIZE + 6 * BYTES_PER_SECOND + 100}-", wanted=KIB_16)

    stream = rig.ctrl.audio.get_queue_item_stream.call_args.kwargs
    assert stream["seek_position_ms"] == (3 + 5) * 1000
    assert stream["session_id"] == SESSION_ID


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_stream_ends_when_its_session_is_no_longer_current(rig: _Rig) -> None:
    """A file stream stops like any other when the queue moves to another session."""
    await rig.decode()
    request, download = rig.request(stall_at=3 * BYTES_PER_SECOND)
    task = asyncio.create_task(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await download.stalled.wait()

    rig.queue_data.session_id = "sess2"
    download.resume.set()
    resp = await task

    assert len(download.body) < HEADER_SIZE + len(rig.pcm)
    assert not resp.keep_alive


def _complete_files(
    rig: _Rig, *, gapless: bool = False, crossfade: bool = False, fade_pending: bool = False
) -> None:
    """
    Let the player of a rig need complete files.

    :param rig: The rig.
    :param gapless: Whether the player plays gapless, so its tracks can be mixed.
    :param crossfade: Whether the queue fades its tracks into each other.
    :param fade_pending: Whether the item before has mixed a fade into the track.
    """
    rig.player.requires_complete_files = True
    rig.player.supported_features = {PlayerFeature.GAPLESS_PLAYBACK} if gapless else set()
    if crossfade:
        rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    rig.ctrl.audio.fade_into_pending.return_value = fade_pending


def _repeat(rig: _Rig, repeat_mode: RepeatMode, *, crossfade: bool, items: int = 1) -> None:
    """
    Let the queue of a rig repeat.

    :param rig: The rig.
    :param repeat_mode: What the queue repeats.
    :param crossfade: Whether the queue fades its tracks into each other.
    :param items: The number of items of the queue.
    """
    queue = rig.queue_data.queue
    queue.repeat_mode, queue.items = repeat_mode, items
    if crossfade:
        rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE


@pytest.mark.parametrize(
    ("change", "served_as_file"),
    [
        (lambda _rig: None, True),
        (lambda rig: setattr(rig.player, "fetches_files", False), False),
        (lambda rig: setattr(rig.queue_item, "duration", None), False),
        (lambda rig: setattr(rig.queue_item.streamdetails, "media_type", MediaType.RADIO), False),
        (lambda rig: rig.queue_item.extra_attributes.update(playback_speed=1.25), False),
        (lambda rig: rig.queue_item.extra_attributes.update(playback_speed=1.0), True),
        # a track that is mixed with its neighbours is a file as well
        (
            lambda rig: setattr(
                rig.ctrl.get_crossfade_mode, "return_value", CrossfadeMode.STANDARD_CROSSFADE
            ),
            True,
        ),
        (
            lambda rig: setattr(
                rig.ctrl.get_crossfade_mode, "return_value", CrossfadeMode.SMART_CROSSFADE
            ),
            True,
        ),
        (lambda rig: setattr(rig.ctrl.audio.fade_into_pending, "return_value", True), True),
        # a track that repeats is a file, unless the play before it left its mixes in that file
        (lambda rig: _repeat(rig, RepeatMode.ONE, crossfade=False), True),
        (lambda rig: _repeat(rig, RepeatMode.ONE, crossfade=True), False),
        (lambda rig: _repeat(rig, RepeatMode.ALL, crossfade=True, items=2), False),
        (lambda rig: _repeat(rig, RepeatMode.ALL, crossfade=True, items=3), True),
        # a file with a mix ends early, which a player that needs complete files does not take
        (_complete_files, True),
        (lambda rig: _complete_files(rig, crossfade=True), True),
        (lambda rig: _complete_files(rig, gapless=True, crossfade=True), False),
        (lambda rig: _complete_files(rig, fade_pending=True), False),
        # the fade-in of a resume gives way to the file
        (lambda rig: setattr(rig.queue_item.streamdetails, "fade_in", True), True),
        (lambda rig: setattr(rig.queue_item.streamdetails, "tail_overlap", Mock()), False),
        (lambda rig: setattr(rig.queue_item.streamdetails, "allow_seek", False), False),
        # the next track is asked about before its stream details are there
        (lambda rig: setattr(rig.queue_item, "streamdetails", None), False),
        (lambda rig: setattr(rig.ctrl.mass.player_queues.get, "return_value", None), False),
    ],
    ids=[
        "track",
        "player-fetches-no-files",
        "no-duration",
        "radio",
        "playback-speed",
        "normal-speed",
        "crossfade",
        "smart-fade",
        "fade-into-the-item-pending",
        "repeat-one",
        "repeat-one-with-crossfade",
        "repeat-of-two-with-crossfade",
        "repeat-of-three-with-crossfade",
        "complete-files",
        "complete-files-with-crossfade-not-gapless",
        "complete-files-with-crossfade",
        "complete-files-with-fade-pending",
        "fade-in",
        "voice-over",
        "not-seekable",
        "no-stream-details",
        "no-queue",
    ],
)
def test_what_is_served_as_a_file(rig: _Rig, change: Any, served_as_file: bool) -> None:
    """Only a track at normal speed, without a voice-over, is served as a file."""
    change(rig)

    assert rig.ctrl.serves_as_file(rig.player, rig.queue_item, ContentType.WAV) is served_as_file


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    "returns",
    [
        lambda rig: _repeat(rig, RepeatMode.ONE, crossfade=True),
        lambda rig: _repeat(rig, RepeatMode.ALL, crossfade=True, items=2),
    ],
    ids=["repeat-one", "repeat-of-two"],
)
async def test_a_track_that_plays_again_in_its_session_gets_no_file_with_its_old_mixes(
    rig: _Rig, returns: Any
) -> None:
    """What a request was answered with does not cover the next play of a track that repeats."""
    rig.player.requires_content_length = False
    await rig.decode()
    first, _ = await rig.fetch()

    # the queue starts to repeat with crossfade while the track plays as a file
    returns(rig)
    again, _ = await rig.fetch(method="HEAD")

    assert first.headers["Accept-Ranges"] == "bytes"
    assert again.content_length is None
    assert again.headers["Accept-Ranges"] == "none"
    assert not rig.ctrl.serves_as_file(rig.player, rig.queue_item, ContentType.WAV)


@pytest.mark.parametrize(
    ("codec", "served_as_file"),
    [
        (ContentType.WAV, True),
        (ContentType.MP3, True),
        (ContentType.FLAC, False),
        (ContentType.AAC, False),
        (ContentType.PCM_S16LE, False),
    ],
)
def test_only_wav_and_mp3_are_served_as_a_file(
    rig: _Rig, codec: ContentType, served_as_file: bool
) -> None:
    """A codec whose size is not known up front keeps today's stream."""
    assert rig.ctrl.serves_as_file(rig.player, rig.queue_item, codec) is served_as_file


def test_a_track_without_stream_details_can_be_served_as_a_file(rig: _Rig) -> None:
    """A track that is enqueued before its stream details are resolved counts as a file."""
    rig.queue_item.media_item = MagicMock(media_type=MediaType.TRACK)
    rig.queue_item.streamdetails = None

    assert rig.ctrl.serves_as_file(rig.player, rig.queue_item, ContentType.WAV)


@pytest.mark.parametrize(
    ("url", "served_as_file"),
    [
        (f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.wav", True),
        (f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.mp3", True),
        (f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac", False),
        (f"{BASE_URL}/flow/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.wav", False),
        (f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/pos/3/{PLAYER_ID}.wav", True),
        (f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/pos/x/{PLAYER_ID}.wav", False),
        (f"{BASE_URL}/announcement/{PLAYER_ID}.wav", False),
        ("http://radio.example.com/stream.wav", False),
    ],
    ids=[
        "single-wav",
        "single-mp3",
        "single-flac",
        "flow",
        "queue-position",
        "no-position",
        "announcement",
        "foreign",
    ],
)
def test_a_stream_url_tells_whether_it_is_answered_as_a_file(
    rig: _Rig, url: str, served_as_file: bool
) -> None:
    """Whoever hands a URL to a player can tell beforehand how it will be answered."""
    assert rig.ctrl.stream_url_serves_as_file(url) is served_as_file


def test_a_stream_url_of_an_unknown_player_or_item_is_no_file(rig: _Rig) -> None:
    """A URL that names a player or an item that is gone is not answered as a file."""
    url = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.wav"

    rig.ctrl.mass.players.get_output_protocol.return_value = None
    assert not rig.ctrl.stream_url_serves_as_file(url)

    rig.ctrl.mass.players.get_output_protocol.return_value = rig.player
    rig.ctrl.mass.player_queues.get_item.return_value = None
    assert not rig.ctrl.stream_url_serves_as_file(url)


async def test_a_renderer_fetches_a_file_over_a_real_connection(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A renderer that hangs up, comes back for a part and asks again is answered as meant."""
    await rig.decode()

    async def _encoder(audio_input: AsyncGenerator[bytes], **_kwargs: Any) -> AsyncGenerator[bytes]:
        # in pieces and with a pause, so that a request is still being answered when the next comes
        async with aclosing(audio_input):
            async for chunk in audio_input:
                for start in range(0, len(chunk), KIB_16):
                    yield chunk[start : start + KIB_16]
                    await asyncio.sleep(0.002)

    async def _player_hangs_up(request: web.Request) -> bool:
        # the server sees a renderer hang up some rounds of the loop later: the clock holds
        # still until it has, so the probe cannot time out first, however long the loop stalls
        hold_loop_clock(monkeypatch, until=lambda: not file_stream.is_connected(request))
        return await file_stream.player_hangs_up(request)

    async def _route(request: web.Request) -> web.StreamResponse:
        return await StreamsController.serve_queue_item_stream(rig.ctrl, request)

    app = web.Application()
    app.router.add_route(
        "*", "/single/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}", _route
    )
    path = f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.wav"
    with (
        patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoder),
        patch("music_assistant.controllers.streams.controller.player_hangs_up", _player_hangs_up),
    ):
        async with TestServer(app) as server, aiohttp.ClientSession() as renderer:
            # as on our own webserver, a renderer that hangs up leaves its request running:
            # the probe has to notice it
            assert server.runner is not None
            assert server.runner.server is not None
            server.runner.server.handler_cancellation = False
            url = str(server.make_url(path))
            async with renderer.get(url) as resp:
                whole_file = await resp.read()
                assert resp.status == 200
                assert resp.content_length == len(whole_file) == HEADER_SIZE + len(rig.pcm)

            # the start again, dropped at once: a Sonos before it resumes or seeks
            async with renderer.get(url) as resp:
                assert await resp.content.readexactly(KIB_16) == whole_file[:KIB_16]
            # the start again, read for a while, then the part it wants: a WiiM that seeks
            async with renderer.get(url, headers={"Range": "bytes=0-"}) as resp:
                assert resp.status == 206
                await resp.content.readexactly(750 * 1024)
            await asyncio.sleep(0.5)
            assert rig.encodes == 1

            reading = await renderer.get(url, headers={"Range": f"bytes={100 * KIB_16}-"})
            assert await reading.content.readexactly(KIB_16)
            async with renderer.get(url, headers={"Range": f"bytes={110 * KIB_16}-"}) as resp:
                assert resp.headers["Content-Range"] == (
                    f"bytes {110 * KIB_16}-{len(whole_file) - 1}/{len(whole_file)}"
                )
                assert await resp.read() == whole_file[110 * KIB_16 :]
            # the part it was reading before ended there, short of its length
            with pytest.raises(aiohttp.ClientPayloadError):
                await reading.content.read()
            reading.close()
            assert rig.encodes == 3

            async with renderer.get(url, headers={"Range": f"bytes={len(whole_file)}-"}) as resp:
                assert resp.status == 416
                assert resp.headers["Content-Range"] == f"bytes */{len(whole_file)}"
            async with renderer.head(url) as resp:
                assert resp.status == 200
                assert resp.content_length == len(whole_file)
            assert rig.encodes == 3
    assert rig.ctrl._active_output_streams == 0
    assert rig.ctrl._open_item_streams == {}


def _samples(pcm: bytes) -> np.ndarray[Any, np.dtype[np.int32]]:
    """Return 16 bit audio as numbers."""
    return np.frombuffer(pcm, dtype="<i2").astype(np.int32)


# The most two encodes of the same audio differ by when they go from more bits to 16: each
# adds its own dither. A filter that has not settled at a join differs by fifty times that.
DITHER = 3

JOIN_CASES = {
    # nothing between the track and the player: the same bytes
    "source-format": (PCM_16, WAV_16, (), 0),
    "dither": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24),
        AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=16),
        (),
        DITHER,
    ),
    # filters carry what they heard before, which is what the run-in is for
    "equalizer": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=44100, bit_depth=24),
        WAV_16,
        ("lowshelf=f=120:g=4", "equalizer=f=1000:t=q:w=1.4:g=-5", "highshelf=f=8000:g=3"),
        DITHER,
    ),
    # a resampler does too, and an encode starts on a frame of both sample rates
    "resampled": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=96000, bit_depth=24),
        AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16),
        (),
        DITHER,
    ),
}


@pytest.mark.parametrize("case", JOIN_CASES)
async def test_parts_fetched_like_a_sonos_join_into_one_download(case: str) -> None:
    """
    The same offset always gives the same audio, whichever request it comes from.

    A Sonos puts the bytes of different requests next to each other at offsets it chooses:
    it keeps the start of the file, fetches a part further on for a seek ahead, and later
    asks to go on where its start ends, all on 16 KiB boundaries.
    """
    pcm_format, output_format, filter_params, tolerance = JOIN_CASES[case]
    await check_ffmpeg_version()
    pcm = _tone(20, pcm_format)
    size = HEADER_SIZE + 20 * output_format.pcm_sample_size
    kept, ahead = 30 * KIB_16, 150 * KIB_16
    assert kept < ahead < size

    async def _rig() -> _Rig:
        rig = _Rig(
            pcm,
            duration=20,
            pcm_format=pcm_format,
            output_format=output_format,
            filter_params=filter_params,
        )
        await rig.decode()
        return rig

    # the pace is not what this is about, and would make the test last as long as the track
    with patch(
        "music_assistant.controllers.streams.controller.output_pacing_args", return_value=[]
    ):
        resp, download = await (await _rig()).fetch()
        assert resp.content_length == len(download) == size

        sonos = await _rig()
        _, start = await sonos.fetch(wanted=kept)
        _, seek_ahead = await sonos.fetch(f"bytes={ahead}-")
        _, between = await sonos.fetch(f"bytes={kept}-", wanted=ahead - kept)
        assert sonos.encodes == 3

    joined = start + between + seek_ahead
    assert len(joined) == size
    assert joined[:HEADER_SIZE] == download[:HEADER_SIZE]
    if tolerance == 0:
        assert joined == download
        return
    difference = np.abs(_samples(joined[HEADER_SIZE:]) - _samples(download[HEADER_SIZE:]))
    assert difference.max() <= tolerance


@pytest.fixture
async def unpaced_encoder() -> AsyncIterator[list[list[str]]]:
    """
    Encode for real, as fast as the audio comes: at its pace a test lasts as long as its track.

    Yields the pacing arguments of every encode that was started.
    """
    await check_ffmpeg_version()
    pacing: list[list[str]] = []

    async def _unpaced(*, extra_input_args: list[str], **kwargs: Any) -> AsyncGenerator[bytes]:
        pacing.append(extra_input_args)
        async with aclosing(get_ffmpeg_stream(**kwargs)) as encoded:
            async for chunk in encoded:
                yield chunk

    with (
        patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _unpaced),
        patch("music_assistant.controllers.streams.file_stream.PROBE_GRACE", 0.05),
    ):
        yield pacing


async def _encode_mp3(pcm: bytes, pcm_format: AudioFormat = PCM_16) -> bytes:
    """
    Encode audio to MP3 in one go, with the encoder of a track that is served as a file.

    :param pcm: The audio.
    :param pcm_format: Format of the audio.
    """
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel",
        "error",
        *("-f", pcm_format.content_type.value, "-ar", str(pcm_format.sample_rate), "-ac", "2"),
        *("-i", "-", "-f", "mp3", "-b:a", "320k"),
        *("-write_xing", "0", "-id3v2_version", "0", "-reservoir", "0", "-"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    encoded, _ = await process.communicate(pcm)
    assert process.returncode == 0
    return encoded


def _mp3_frames(mp3: bytes, sample_rate: int) -> list[int]:
    """
    Return where every frame of an MP3 starts, as the frames themselves tell.

    :param mp3: An MP3 that is frames of 320 kbit/s from its first byte to its last.
    :param sample_rate: Sample rate of the MP3.
    """
    offsets: list[int] = []
    offset = 0
    while offset < len(mp3):
        header = mp3[offset : offset + 3]
        # MPEG-1 layer 3 at 320 kbit/s
        assert header[0] == 0xFF
        assert header[1] & 0xFE == 0xFA
        assert header[2] >> 4 == 14
        offsets.append(offset)
        # a frame says itself whether it is padded with a byte
        offset += 144 * 320000 // sample_rate + (header[2] >> 1 & 1)
    assert offset == len(mp3)
    return offsets


@pytest.mark.usefixtures("unpaced_encoder")
@pytest.mark.parametrize(
    ("pcm_format", "output_format", "samples"),
    [
        (PCM_16, MP3_44K, 460 * 1152),
        # audio that only just starts a frame gets that frame, and the one the encoder ends with
        (PCM_16, MP3_44K, 460 * 1152 + 20),
        (PCM_16, MP3_44K, 460 * 1152 + 600),
        (
            AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16),
            MP3_48K,
            500 * 1152 + 20,
        ),
    ],
    ids=["whole-frames", "just-past-a-frame", "half-a-frame", "48k"],
)
async def test_an_mp3_file_declares_the_size_it_is_encoded_to(
    pcm_format: AudioFormat, output_format: AudioFormat, samples: int
) -> None:
    """The size of an MP3 is known up front: its frames at a constant bit rate, and no more."""
    rate = output_format.sample_rate
    rig = _Rig(
        _tone(13, pcm_format)[: samples * 4],
        duration=samples // rate,
        pcm_format=pcm_format,
        output_format=output_format,
    )
    await rig.decode()
    encoded = await _encode_mp3(rig.pcm, pcm_format)

    head, _ = await rig.fetch(method="HEAD")
    resp, body = await rig.fetch()

    assert resp.status == 200
    assert head.content_length == resp.content_length == len(encoded)
    assert body == encoded
    assert resp.keep_alive
    assert resp.headers["Content-Type"].startswith("audio/mpeg")
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["contentFeatures.dlna.org"] == DLNA_CONTENT_FEATURES_FILE
    # no tag and no Xing header in front: every frame is one of the audio, where it should be
    frames = _mp3_frames(body, rate)
    assert len(frames) == mp3_frame_count(samples)
    assert frames == [mp3_frame_offset(frame, rate) for frame in range(len(frames))]
    assert b"Xing" not in body[: frames[1]]
    assert b"Info" not in body[: frames[1]]


async def test_a_part_from_the_middle_of_an_mp3(unpaced_encoder: list[list[str]]) -> None:
    """A part is the output of an encode that starts on a block of frames before it."""
    rig = _Rig(_tone(12), duration=12, output_format=MP3_44K, seek_position=3)
    await rig.decode()
    encoded = await _encode_mp3(rig.pcm[3 * BYTES_PER_SECOND :])
    # in frame 287: the block that starts on frame 245 leaves it more than a second
    first, last = 300001, 349999

    resp, body = await rig.fetch(f"bytes={first}-{last}")

    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes {first}-{last}/{len(encoded)}"
    assert resp.content_length == last - first + 1
    assert body == encoded[first : last + 1]
    stream = rig.ctrl.audio.get_queue_item_stream.call_args.kwargs
    assert stream["seek_position_ms"] == 3000 + 5 * MP3_BLOCK_MS
    # the output that is dropped costs the player none of its head start
    dropped = (first - 5 * MP3_BLOCK_SIZE) / MP3_BYTES_PER_SECOND
    assert [_burst(pacing) for pacing in unpaced_encoder] == [
        pytest.approx(60 + dropped, abs=0.001)
    ]
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(QUEUE_ID, ITEM_ID)


@pytest.mark.parametrize(
    ("byte_range", "length"),
    [("bytes={tail}-", 128), ("bytes=-128", 128), ("bytes={near_end}-{end}", 50)],
    ids=["from-the-tag", "last-bytes", "inside-the-tag"],
)
async def test_the_last_bytes_of_an_mp3_are_answered_without_its_audio(
    unpaced_encoder: list[list[str]], byte_range: str, length: int
) -> None:
    """A renderer looks for a tag at the end of an MP3 before it plays or seeks."""
    rig = _Rig(_tone(12), duration=12, output_format=MP3_44K)
    # nothing of the track is decoded yet, so the file declares the duration plus a second
    size = mp3_frame_offset(mp3_frame_count(13 * 44100), 44100)

    resp, body = await rig.fetch(
        byte_range.format(tail=size - 128, near_end=size - 100, end=size - 51)
    )

    assert resp.status == 206
    assert resp.headers["Content-Range"].endswith(f"/{size}")
    assert resp.content_length == len(body) == length
    assert body == bytes(length)
    assert rig.encodes == 0
    assert unpaced_encoder == []
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_not_called()


@pytest.mark.usefixtures("unpaced_encoder")
async def test_an_mp3_that_ends_short_of_its_declared_length() -> None:
    """The body ends with the last frame of the audio, and from then on the file has that size."""
    rig = _Rig(_tone(11.6), duration=12, output_format=MP3_44K)
    # not decoded to its end yet, so the file declares the duration plus a second
    await rig.decode(finished=False)
    declared = mp3_frame_offset(mp3_frame_count(13 * 44100), 44100)
    encoded = await _encode_mp3(rig.pcm)
    real = len(encoded)

    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    resp, body = await rig.fetch()

    assert head.content_length == resp.content_length == declared
    assert body == encoded
    # no silence was added, so the connection is closed on the missing rest
    assert not resp.keep_alive

    for start in (real, declared - 1):
        with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
            await rig.fetch(f"bytes={start}-")
        assert refusal.value.headers["Content-Range"] == f"bytes */{real}"
    resp, _ = await rig.fetch(method="HEAD")
    assert resp.content_length == real


@pytest.mark.usefixtures("unpaced_encoder")
async def test_a_look_for_a_tag_at_the_end_of_the_size_an_mp3_declared() -> None:
    """A renderer that got the declared size with the start looks for a tag at its end."""
    rig = _Rig(_tone(11.6), duration=12, output_format=MP3_44K)
    # not decoded to its end yet, so the file declares the duration plus a second
    await rig.decode(finished=False)
    declared = mp3_frame_offset(mp3_frame_count(13 * 44100), 44100)
    head, _ = await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    _, body = await rig.fetch()
    encodes = rig.encodes

    resp, tag = await rig.fetch(f"bytes={declared - 128}-")

    assert head.content_length == declared
    assert len(body) < declared
    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes {declared - 128}-{declared - 1}/{declared}"
    assert tag == bytes(128)
    assert rig.encodes == encodes


@pytest.mark.usefixtures("unpaced_encoder")
async def test_a_part_past_the_real_end_of_an_mp3_finds_that_end() -> None:
    """An encode that starts further on ends on the same last frame as one from the start."""
    rig = _Rig(_tone(11.6), duration=12, output_format=MP3_44K)
    await rig.decode(finished=False)
    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    encoded = await _encode_mp3(rig.pcm)
    real = len(encoded)

    _, tail = await rig.fetch(f"bytes={real - 30000}-")
    assert tail == encoded[-30000:]
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await rig.fetch(f"bytes={real}-")
    assert refusal.value.headers["Content-Range"] == f"bytes */{real}"

    # a player that asked for a part the audio never reaches
    late = _Rig(rig.pcm, duration=12, output_format=MP3_44K)
    await late.decode(finished=False)
    await late.fetch(method="HEAD")
    await late.buffer._set_eof()
    _, nothing = await late.fetch(f"bytes={real + 20000}-")
    assert nothing == b""
    head, _ = await late.fetch(method="HEAD")
    assert head.content_length == real


async def _decode_mp3(mp3: bytes) -> np.ndarray[Any, np.dtype[np.int16]]:
    """
    Decode an MP3 to 16 bit samples, with a decoder that gives up on a frame it cannot take.

    :param mp3: The MP3.
    """
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        *("-loglevel", "error", "-xerror", "-err_detect", "explode"),
        *("-f", "mp3", "-i", "-", "-f", "s16le", "-"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    decoded, complaints = await process.communicate(mp3)
    assert process.returncode == 0
    assert complaints == b""
    return np.frombuffer(decoded, dtype="<i2")


MP3_FILL_CASES = {
    "44.1k": (PCM_16, MP3_44K),
    # a resampler in front of the encoder: the silence starts where its output really ended
    "resampled": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=88200, bit_depth=24),
        MP3_48K,
    ),
}


async def _short_mp3(case: str, *, complete: bool) -> _Rig:
    """
    Let a player ask for an MP3 whose audio ends before its declared length.

    :param case: The formats of the track and of the file, from `MP3_FILL_CASES`.
    :param complete: Whether the player needs complete files.
    """
    pcm_format, output_format = MP3_FILL_CASES[case]
    rig = _Rig(
        _tone(11.6, pcm_format), duration=12, pcm_format=pcm_format, output_format=output_format
    )
    rig.player.requires_complete_files = complete
    # not decoded to its end yet, so the file declares the duration plus a second
    await rig.decode(finished=False)
    await rig.fetch(method="HEAD")
    await rig.buffer._set_eof()
    return rig


@pytest.mark.usefixtures("unpaced_encoder")
@pytest.mark.parametrize("case", MP3_FILL_CASES)
async def test_an_mp3_that_must_be_complete_is_filled_up_with_silent_frames(case: str) -> None:
    """
    For a player that needs complete files, frames of silence follow audio that ends early.

    They are whole frames where the file has its frames, marked as the encoder marks its own
    frames of silence, and a decoder takes every one of them.
    """
    rate = MP3_FILL_CASES[case][1].sample_rate
    frame_count = mp3_frame_count(13 * rate)
    declared = mp3_frame_offset(frame_count, rate)
    # a player that takes a file that ends early gets the audio, and no more
    _, audio = await (await _short_mp3(case, complete=False)).fetch()
    real = len(audio)

    resp, body = await (await _short_mp3(case, complete=True)).fetch()

    assert resp.content_length == len(body) == declared
    assert real < declared
    assert resp.keep_alive
    assert body[:real] == audio
    frames = _mp3_frames(body, rate)
    assert frames == [mp3_frame_offset(frame, rate) for frame in range(frame_count)]
    encoded_silence = await _encode_mp3(
        bytes(13 * rate * 4),
        AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=rate, bit_depth=16),
    )
    assert len(encoded_silence) == declared
    for start, stop in pairwise([*frames[frames.index(real) :], declared]):
        assert body[start : start + 4] == encoded_silence[start : start + 4]
        assert not any(body[start + 4 : stop])

    decoded, played = await _decode_mp3(body), await _decode_mp3(audio)
    assert len(decoded) == frame_count * 1152 * 2
    assert np.array_equal(decoded[: len(played)], played)
    # the last frame of the audio dies away in the frame after it
    assert not decoded[len(played) + 1152 * 2 :].any()


@pytest.mark.usefixtures("unpaced_encoder")
@pytest.mark.parametrize("case", MP3_FILL_CASES)
async def test_a_part_past_the_audio_of_an_mp3_that_must_be_complete_is_silence(case: str) -> None:
    """A part at or past where the audio ended is cut from the same frames of silence."""
    rig = await _short_mp3(case, complete=True)
    _, body = await rig.fetch()
    declared, real = len(body), rig.file.audio_end
    assert real is not None
    assert real < declared
    encodes = rig.encodes

    # on a frame, inside one, and near the end of the file
    for start in (real, real + 20000, declared - 5000):
        resp, part = await rig.fetch(f"bytes={start}-")
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes {start}-{declared - 1}/{declared}"
        assert part == body[start:]
    # there is no audio to read there
    assert rig.encodes == encodes
    # a part that starts in the audio is encoded to its end, and filled up as well
    _, tail = await rig.fetch(f"bytes={real - 30000}-")
    assert tail == body[real - 30000 :]

    # a player that asks first for a part the audio never reaches
    late = await _short_mp3(case, complete=True)
    resp, part = await late.fetch(f"bytes={real + 20000}-")
    assert resp.content_length == len(part)
    assert part == body[real + 20000 :]
    head, _ = await late.fetch(method="HEAD")
    assert head.content_length == declared


MP3_JOIN_CASES = {
    # nothing between the track and the encoder
    "source-format": (PCM_16, MP3_44K, ()),
    # audio of more than 16 bit goes to the encoder as it is: brought down to 16 bit first
    # it would get dither, which differs from one encode to the next
    "24-bit": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24),
        MP3_48K,
        ("volume=-6dB",),
    ),
    # a resampler in front of the encoder: an encode starts on a frame of both sample rates
    "resampled": (
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=88200, bit_depth=24),
        MP3_48K,
        (),
    ),
}


@pytest.mark.usefixtures("unpaced_encoder")
@pytest.mark.parametrize("case", MP3_JOIN_CASES)
async def test_parts_of_an_mp3_join_into_one_download(case: str) -> None:
    """
    The same offset gives the same bytes in an MP3, whichever request it comes from.

    Every part comes from an encoder that started by itself, on a block of frames a second
    or more before the part, and its frames are those of the file fetched in one go.
    """
    pcm_format, output_format, filter_params = MP3_JOIN_CASES[case]
    # a length that is no whole number of seconds, as tracks have
    pcm = _tone(20.37, pcm_format)
    kept, ahead = 8 * KIB_16, 30 * KIB_16

    async def _rig() -> _Rig:
        rig = _Rig(
            pcm,
            duration=20,
            pcm_format=pcm_format,
            output_format=output_format,
            filter_params=filter_params,
        )
        await rig.decode()
        return rig

    resp, download = await (await _rig()).fetch()
    assert resp.content_length == len(download)
    assert resp.keep_alive
    assert kept < ahead < len(download)

    # a Sonos keeps the start, fetches a part for a seek ahead, and asks to go on where
    # its start ends
    sonos = await _rig()
    _, start = await sonos.fetch(wanted=kept)
    _, seek_ahead = await sonos.fetch(f"bytes={ahead}-")
    _, between = await sonos.fetch(f"bytes={kept}-", wanted=ahead - kept)
    assert sonos.encodes == 3
    assert start + between + seek_ahead == download

    # a WiiM asks for the byte it seeks to, wherever in a frame that is
    wiim = await _rig()
    for offset in (100001, 3 * len(download) // 4, len(download) - 5000):
        _, part = await wiim.fetch(f"bytes={offset}-")
        assert part == download[offset:]
