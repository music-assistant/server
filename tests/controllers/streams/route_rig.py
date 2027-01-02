"""
The rigs for tests of the stream routes, and the helpers and constants they share.

Each rig is a real streams controller, built without its set-up, with a mock on the few methods
`ROUTE_STUBS` names and on the release of the sources a player gave up on, so a request runs the
route code for real against a player and audio the test controls.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, contextmanager
from types import MethodType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import numpy as np
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    RepeatMode,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams import controller as controller_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import CONF_BUFFER_SIZE, BufferSize
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.delivery import ItemDelivery
from music_assistant.controllers.streams.file_stream import FileStream
from music_assistant.controllers.streams.kept_streams import KeptStreamKey, KeptStreams
from music_assistant.controllers.streams.live_sources import LiveSources
from music_assistant.controllers.streams.queue_stream_requests import QueueStreamRequests
from music_assistant.helpers.ffmpeg import check_ffmpeg_version, get_ffmpeg_stream
from music_assistant.models.player_protocol import (
    Delivery,
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
)
from tests.common import pass_live_dsp_through

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator, Mapping

    import pytest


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

RATE = 44100
PCM_F32 = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32)
# the crossfade of the queue, and what its mix cuts off the end of a track before it blends
WINDOW = 4
TRIMMED = 0.2 - 1 / RATE
TRACK_SECONDS = 12
# the tracks whose parts are joined: long enough to seek in before a mix starts
JOIN_SECONDS = 16

# The most two encodes of the same audio differ by when they go from more bits to 16: each
# adds its own dither. A filter that has not settled at a join differs by fifty times that.
DITHER = 3

# The methods the route rigs leave a mock on their real streams controller, and why. Every other
# method of the controller is the real one, except _release_abandoned_item_sources: the rigs
# stub it themselves, as test_dropped_item_source.py runs it for real on this same list.
ROUTE_STUBS = {
    "get_crossfade_mode": "the rig sets the crossfade of the queue",
    "_queue_stream_requests._requested_item_ids": "the rig lets no other request hold the item",
    "_queue_stream_requests.mark_served_to_end": (
        "a spy on purpose: tests check which items were served to their end"
    ),
    "_get_flow_start_item": "the live HLS tests set the item a flow starts at",
    "flow_stream_blends_items": "the live HLS tests set whether a flow blends its items",
}


FLAC_16 = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16)

# what a Sonos S2 speaker declares for FLAC
FLAC_AS_HLS = PlayableFormat(ContentType.FLAC, (44100, 48000), (16, 24), (Delivery.HLS,))


def real_streams_controller(mass: Any, audio: Any, stubs: Mapping[str, str]) -> Any:
    """
    Return a real streams controller, built without its set-up, that leaves some methods a mock.

    Every other method is the real one, and so are its item delivery, its queue stream requests
    and its live sources. An attribute the caller does not set raises AttributeError.

    :param mass: The Music Assistant instance of the controller.
    :param audio: The audio side of the controller.
    :param stubs: The methods that are a mock, with the reason for each. A method of the queue
        stream requests is named `_queue_stream_requests.<method>`.
    """
    ctrl: Any = object.__new__(StreamsController)
    ctrl.mass = mass
    ctrl.audio = audio
    ctrl._item_delivery = ItemDelivery(ctrl)
    ctrl._queue_stream_requests = QueueStreamRequests(ctrl)
    ctrl._live_sources = LiveSources(ctrl)
    for name in stubs:
        owner_name, _, method = name.rpartition(".")
        owner = getattr(ctrl, owner_name) if owner_name else ctrl
        # the stub of a method that was renamed would leave the renamed one real, unnoticed
        assert hasattr(type(owner), method), f"{type(owner).__name__} has no {method}"
        setattr(owner, method, MagicMock())
    return ctrl


def mock_protocol(**attributes: Any) -> MagicMock:
    """
    Return a player protocol with the given attributes, which picks its deliveries for real.

    :param attributes: The attributes of the protocol.
    """
    protocol = MagicMock(**{"needs_short_hls_segments": False, **attributes})
    protocol.deliveries_for = MethodType(PlayerProtocol.deliveries_for, protocol)
    return protocol


def make_tone(seconds: float, pcm_format: AudioFormat = PCM_16) -> bytes:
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


def make_seeded_tone(seconds: float, seed: int, pcm_format: AudioFormat = PCM_F32) -> bytes:
    """
    Make audio that differs from one moment to the next, and from one track to the next.

    :param seconds: Length of the audio.
    :param seed: What makes the audio of one track differ from another.
    :param pcm_format: The format of the audio.
    """
    rate = pcm_format.sample_rate
    time = np.arange(round(seconds * rate)) / rate
    signal = sum(
        np.sin(2 * np.pi * frequency * (1 + seed / 7) * time + phase)
        * (1 + 0.5 * np.sin(2 * np.pi * beat * time))
        for frequency, phase, beat in ((110, 0.0, 0.31), (990, 1.0, 0.47), (6200, 2.0, 0.73))
    )
    signal = signal / 4.5 * 0.25 + np.random.default_rng(seed).normal(0, 0.01, len(time))
    stereo = np.stack([signal, signal[::-1]], axis=1)
    if pcm_format.content_type == ContentType.PCM_F32LE:
        return stereo.astype("<f4").tobytes()
    if pcm_format.bit_depth == 16:
        return (stereo * 32767).astype("<i2").tobytes()
    samples = (stereo * 8388607).astype("<i4")
    return samples.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()


def make_simple_tone(seconds: float) -> bytes:
    """
    Make 16 bit stereo audio at 44.1 kHz that differs from one moment to the next.

    :param seconds: Length of the audio.
    """
    time = np.arange(round(seconds * 44100)) / 44100
    signal = 0.3 * np.sin(2 * np.pi * 440 * time) + 0.1 * np.sin(2 * np.pi * 3001 * time)
    return (np.stack([signal, signal[::-1]], axis=1) * 32767).astype("<i2").tobytes()


def always_connected() -> bool:
    """Report a player that stays."""
    return True


async def no_audio() -> AsyncGenerator[bytes]:
    """Yield nothing."""
    nothing: tuple[bytes, ...] = ()
    for chunk in nothing:
        yield chunk


def pcm_samples(pcm: bytes) -> np.ndarray[Any, np.dtype[np.int32]]:
    """Return 16 bit audio as numbers."""
    return np.frombuffer(pcm, dtype="<i2").astype(np.int32)


class Download:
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


class SingleItemRig:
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
        self.player = mock_protocol(
            protocol_id=PLAYER_ID,
            group_members=[],
            playback_quirks={PlaybackQuirk.FETCHES_FILES},
        )
        self.player.get_supported_sample_rates.return_value = [(44100, 16), (48000, 24)]
        # the pacing arguments of every encode that was started
        self.pacing: list[list[str]] = []
        # the start the queue keeps of a play that runs on while the next play of the track
        # loaded, None while the play the player is in starts where the stream details do
        self.running_play_start: float | None = None

        ctrl = self.ctrl = real_streams_controller(MagicMock(), MagicMock(), ROUTE_STUBS)
        # a spy: tests check what the route logs
        ctrl.logger = MagicMock()
        ctrl._base_url = BASE_URL
        # a spy on the real method: tests check which requests record that their item ended
        ctrl._queue_stream_requests._ended_item_ids = MagicMock(
            wraps=ctrl._queue_stream_requests._ended_item_ids
        )
        # a spy on the real method: tests check the processing details the route stores
        ctrl._update_audio_processing_context = MagicMock(
            wraps=ctrl._update_audio_processing_context
        )
        ctrl.audio_processing = MagicMock()
        ctrl._audio_analysis = MagicMock()
        ctrl._active_output_streams = 0
        ctrl._queue_stream_requests._requested_item_ids.return_value = set()
        ctrl._queue_stream_requests.release_abandoned_item_sources = AsyncMock()
        ctrl._file_streams = KeptStreams()
        ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
        ctrl.mass.player_queues.get.return_value = self.queue_data.queue
        ctrl.mass.player_queues.queue_data.return_value = self.queue_data
        ctrl.mass.player_queues.queue_data_or_none.return_value = self.queue_data
        ctrl.mass.player_queues.get_item.return_value = self.queue_item
        ctrl.mass.player_queues.current_play_start.side_effect = self._current_play_start
        ctrl.mass.players.get_output_protocol.return_value = self.player
        ctrl.mass.config.get_raw_core_config_value.return_value = 8
        ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
        ctrl.audio.get_output_format = AsyncMock(return_value=output_format)
        ctrl.audio.item_output_format.return_value = output_format
        ctrl.audio.fade_into_pending.return_value = False
        ctrl.audio.get_player_output_plan.return_value = MagicMock(
            filter_params=list(filter_params)
        )
        pass_live_dsp_through(ctrl.audio)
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
        headers: Mapping[str, str] | None = None,
    ) -> tuple[web.Request, Download]:
        """
        Build a request of the player for the track.

        :param byte_range: The value of its Range header, if it has one.
        :param method: The method of the request.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        :param stall_at: The bytes after which the player stops reading for a while.
        :param address: The address the request comes from.
        :param headers: Other headers of the request.
        """
        download = Download(wanted, stall_at, address)
        headers = {**(headers or {}), **({"Range": byte_range} if byte_range else {})}
        request = make_mocked_request(
            method,
            f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.{self.fmt}",
            headers=headers or None,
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
            return no_audio()
        return self.buffer.get_stream(
            output_format=pcm_format, seek_position_ms=seek_position_ms, exact_seek=True
        )

    def _current_play_start(self, _queue_id: str) -> float:
        if self.running_play_start is not None:
            return self.running_play_start
        assert self.queue_item.streamdetails is not None
        return self.queue_item.streamdetails.seek_position


def require_complete_files(
    rig: SingleItemRig,
    *,
    gapless: bool = False,
    crossfade: bool = False,
    fade_pending: bool = False,
) -> None:
    """
    Let the player of a rig need complete files.

    :param rig: The rig.
    :param gapless: Whether the player plays gapless, so its tracks can be mixed.
    :param crossfade: Whether the queue fades its tracks into each other.
    :param fade_pending: Whether the item before has mixed a fade into the track.
    """
    rig.player.playback_quirks.add(PlaybackQuirk.REQUIRES_COMPLETE_FILES)
    rig.player.supported_features = {PlayerFeature.GAPLESS_PLAYBACK} if gapless else set()
    if crossfade:
        rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    rig.ctrl.audio.fade_into_pending.return_value = fade_pending


def set_repeat(
    rig: SingleItemRig, repeat_mode: RepeatMode, *, crossfade: bool, items: int = 1
) -> None:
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


class CrossfadeQueueRig:
    """A streams controller that serves the tracks of a queue with crossfade to one player."""

    def __init__(
        self,
        tracks: dict[str, bytes],
        *,
        output_format: AudioFormat,
        pcm_format: AudioFormat = PCM_F32,
        buffer_format: AudioFormat | None = None,
        track_filters: tuple[str, ...] = (),
        player_filters: tuple[str, ...] = (),
        crossfade_mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE,
    ) -> None:
        """
        Initialize the rig.

        :param tracks: The decoded audio of every track of the queue, by queue item id.
        :param output_format: Format the player gets.
        :param pcm_format: Format the streams of the tracks are made in.
        :param buffer_format: Format of the decoded audio, when it differs from that.
        :param track_filters: Filters between the decoded audio and the stream of a track.
        :param player_filters: The filters of the player.
        :param crossfade_mode: The crossfade of the queue.
        """
        self.tracks = tracks
        self.pcm_format = pcm_format
        self.buffer_format = buffer_format or pcm_format
        self.output_format = output_format
        self.track_filters = track_filters
        self.items: dict[str, QueueItem] = {}
        # every read of the decoded audio of a track: the item and the position in it
        self.opened: list[tuple[str, int]] = []
        for item_id, pcm in tracks.items():
            duration = len(pcm) // self.buffer_format.pcm_sample_size
            item = QueueItem(
                queue_id=QUEUE_ID, queue_item_id=item_id, name=item_id, duration=duration
            )
            item.streamdetails = StreamDetails(
                provider="local--1",
                item_id=item_id,
                audio_format=AudioFormat(content_type=ContentType.FLAC),
                media_type=MediaType.TRACK,
                stream_type=StreamType.LOCAL_FILE,
                path=f"/music/{item_id}.flac",
                duration=duration,
                allow_seek=True,
            )
            item.streamdetails.buffer = AudioBuffer(self.buffer_format)
            self.items[item_id] = item
        self.queue_data = PlayerQueueData(
            queue=MagicMock(
                queue_id=QUEUE_ID,
                display_name="Queue",
                repeat_mode=RepeatMode.OFF,
                items=len(tracks),
            ),
            items=list(self.items.values()),
            session_id=SESSION_ID,
        )
        self.player = mock_protocol(
            protocol_id=PLAYER_ID,
            group_members=[],
            playback_quirks={PlaybackQuirk.FETCHES_FILES},
            supported_features={PlayerFeature.GAPLESS_PLAYBACK},
        )

        mass = self.mass = MagicMock()
        mass.player_queues.get.return_value = self.queue_data.queue
        mass.player_queues.queue_data.return_value = self.queue_data
        mass.player_queues.queue_data_or_none.return_value = self.queue_data
        mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: self.items.get(item_id)
        mass.player_queues.load_next_queue_item = AsyncMock(side_effect=self._load_next)
        mass.player_queues.prepare_next_audio_buffer.return_value = None
        mass.players.get_output_protocol.return_value = self.player
        mass.config.get_raw_core_config_value.side_effect = lambda _domain, key, _default=None: (
            BufferSize.BALANCED if key == CONF_BUFFER_SIZE else WINDOW
        )
        mass.create_task.side_effect = lambda coro, **_kwargs: coro.close()
        # no track has been analysed
        mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)

        # the real stream of a track with its mixes, and the real mixer
        audio = self.audio = StreamsAudio(cast("Any", mass))
        audio.setup()
        audio.select_pcm_format = AsyncMock(return_value=pcm_format)  # type: ignore[method-assign]
        audio.get_output_format = AsyncMock(return_value=output_format)  # type: ignore[method-assign]
        audio.item_output_format = MagicMock(return_value=output_format)  # type: ignore[method-assign]
        audio.get_player_output_plan = MagicMock(  # type: ignore[method-assign]
            return_value=MagicMock(filter_params=list(player_filters))
        )
        audio.get_queue_item_stream = self._item_stream  # type: ignore[method-assign,assignment]
        self.streams = MagicMock(wraps=audio.get_queue_item_stream_with_smartfade)
        audio.get_queue_item_stream_with_smartfade = self.streams  # type: ignore[method-assign]
        self.mixes = AsyncMock(wraps=audio.smart_fades_mixer.build)
        audio.smart_fades_mixer.build = self.mixes  # type: ignore[method-assign]

        ctrl = self.ctrl = real_streams_controller(mass, audio, ROUTE_STUBS)
        ctrl.logger = MagicMock()
        ctrl._active_output_streams = 0
        ctrl._queue_stream_requests._requested_item_ids.return_value = set()
        ctrl._queue_stream_requests.release_abandoned_item_sources = AsyncMock()
        ctrl._file_streams = KeptStreams()
        ctrl.audio_processing = MagicMock()
        ctrl._audio_analysis = mass.streams.audio_analysis
        ctrl.get_crossfade_mode.return_value = crossfade_mode

    @property
    def passes(self) -> list[int | None]:
        """Return the position every pass over a track started at, None for its start."""
        return [call.kwargs["start_ms"] for call in self.streams.call_args_list]

    async def decode(self) -> None:
        """Put the audio of every track in its buffer."""
        second = self.buffer_format.pcm_sample_size
        for item_id, pcm in self.tracks.items():
            streamdetails = self.items[item_id].streamdetails
            assert streamdetails is not None
            for start in range(0, len(pcm), second):
                await streamdetails.buffer._put(pcm[start : start + second])
            await streamdetails.buffer._set_eof()

    def file(self, item_id: str) -> FileStream:
        """
        Return the file the player fetches a track as.

        :param item_id: The queue item id of the track.
        """
        file = self.ctrl._file_streams.get(
            PLAYER_ID, KeptStreamKey(SESSION_ID, QUEUE_ID, item_id, 0)
        )
        assert isinstance(file, FileStream)
        return file

    def offset(self, seconds: float) -> int:
        """
        Return the offset in a file of a moment in its stream.

        :param seconds: The moment, in seconds from the start of the stream.
        """
        return HEADER_SIZE + round(seconds * RATE) * (self.output_format.bit_depth // 8) * 2

    def request(
        self,
        item_id: str,
        byte_range: str | None = None,
        *,
        method: str = "GET",
        wanted: int | None = None,
        stall_at: int | None = None,
        address: str = PLAYER_ADDRESS,
    ) -> tuple[web.Request, Download]:
        """
        Build a request of the player for a track.

        :param item_id: The queue item id of the track.
        :param byte_range: The value of its Range header, if it has one.
        :param method: The method of the request.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        :param stall_at: The bytes after which the player stops reading for a while.
        :param address: The address the request comes from.
        """
        download = Download(wanted, stall_at, address)
        fmt = self.output_format.content_type.value
        request = make_mocked_request(
            method,
            f"/single/{SESSION_ID}/{QUEUE_ID}/{item_id}/{PLAYER_ID}.{fmt}",
            headers={"Range": byte_range} if byte_range else None,
            match_info={
                "session_id": SESSION_ID,
                "queue_id": QUEUE_ID,
                "queue_item_id": item_id,
                "player_id": PLAYER_ID,
                "fmt": fmt,
            },
            writer=download.writer,
            protocol=download.protocol,
            transport=download.transport,
        )
        return request, download

    async def fetch(
        self,
        item_id: str,
        byte_range: str | None = None,
        *,
        method: str = "GET",
        wanted: int | None = None,
        address: str = PLAYER_ADDRESS,
    ) -> tuple[web.StreamResponse, bytes]:
        """
        Let the player fetch a track, or a part of it, and return the response and its body.

        :param item_id: The queue item id of the track.
        :param byte_range: The value of the Range header, if the request has one.
        :param method: The method of the request.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        :param address: The address the request comes from.
        """
        request, download = self.request(
            item_id, byte_range, method=method, wanted=wanted, address=address
        )
        resp = await StreamsController.serve_queue_item_stream(self.ctrl, request)
        return resp, bytes(download.body)

    async def _load_next(self, _queue_id: str, item_id: str) -> QueueItem:
        ids = list(self.items)
        if (index := ids.index(item_id) + 1) == len(ids):
            raise QueueEmpty("No more tracks left in the queue.")
        return self.items[ids[index]]

    def _item_stream(
        self,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        seek_position: float = 0,
        **kwargs: Any,
    ) -> AsyncGenerator[bytes]:
        connected = kwargs.get("consumer_connected")
        if connected is not None and not connected():
            # nothing is read for a player that has gone, and that is no failure
            return no_audio()
        position_ms = kwargs.get("seek_position_ms")
        exact_seek = kwargs.get("exact_seek", False) or position_ms is not None
        if position_ms is None:
            position_ms = int(seek_position * 1000)
        self.opened.append((queue_item.queue_item_id, position_ms))
        assert queue_item.streamdetails is not None
        return cast(
            "AsyncGenerator[bytes]",
            queue_item.streamdetails.buffer.get_stream(
                output_format=pcm_format,
                seek_position_ms=position_ms,
                filter_params=list(self.track_filters) or None,
                exact_seek=exact_seek,
            ),
        )


def make_mixed_pair(
    pcm_format: AudioFormat = PCM_F32, seconds: float = TRACK_SECONDS
) -> dict[str, bytes]:
    """
    Return the audio of two tracks that are mixed into each other.

    :param pcm_format: Format of the audio.
    :param seconds: Length of each track.
    """
    return {
        "a": make_seeded_tone(seconds, 1, pcm_format),
        "b": make_seeded_tone(seconds, 2, pcm_format),
    }


async def decoded_crossfade_pair_rig() -> CrossfadeQueueRig:
    """Return a rig with two decoded tracks, whose streams reach the player as they are made."""
    await check_ffmpeg_version()
    rig = CrossfadeQueueRig(make_mixed_pair(PCM_16), output_format=WAV_16, pcm_format=PCM_16)
    await rig.decode()
    return rig


@contextmanager
def passthrough_encoding(pacing: list[list[str]]) -> Iterator[list[list[str]]]:
    """
    Hand the audio to the player as it comes, without an encoder in between.

    Yields the list of the pacing arguments of every encode that was started.

    :param pacing: The list to add the pacing arguments of every encode to.
    """

    async def _passthrough(
        audio_input: AsyncGenerator[bytes], extra_input_args: list[str], **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        pacing.append(extra_input_args)
        async with aclosing(audio_input):
            async for chunk in audio_input:
                yield chunk

    with (
        patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _passthrough),
        patch("music_assistant.controllers.streams.file_stream.PROBE_GRACE", 0.05),
    ):
        yield pacing


def make_buffer_stream_details(
    media_type: MediaType,
    *,
    is_realtime: bool = False,
    volume_normalization_mode: VolumeNormalizationMode | None = None,
    queue_id: str | None = None,
) -> StreamDetails:
    """Build minimal stream details of an item, for a buffer or a handler to work with."""
    return StreamDetails(
        provider="builtin",
        item_id="item-1",
        audio_format=PCM_16,
        media_type=media_type,
        stream_type=StreamType.HTTP,
        path="http://example.com/audio.mp3",
        duration=180,
        can_seek=True,
        allow_seek=True,
        queue_id=queue_id,
        is_realtime=is_realtime,
        volume_normalization_mode=volume_normalization_mode,
    )


class PcmFormatRequested(Exception):
    """Raised to stop the handler once it has decided on crossfading."""


class FfmpegArgsCaptured(Exception):
    """Raised to stop the handler once the encode ffmpeg would start."""


class FakeStreamResponse:
    """Accept the handler's response plumbing without a real HTTP transport."""

    def __init__(self, **_kwargs: Any) -> None:
        """Initialize the response with no type, no length and an open connection."""
        self.content_type: str | None = None
        self.content_length: int | None = None
        self.force_closed = False

    def force_close(self) -> None:
        """Record that the connection was ended."""
        self.force_closed = True

    async def prepare(self, request: Any) -> None:
        """Accept the response start."""

    async def write(self, chunk: bytes) -> None:
        """Accept a written chunk."""


def single_item_handler_stopping_early(
    *,
    is_realtime: bool,
    capture_ffmpeg: pytest.MonkeyPatch | None = None,
    player_provider_domain: str = "test",
    media_type: MediaType = MediaType.TRACK,
) -> tuple[Any, MagicMock, dict[str, Any]]:
    """
    Return a single-item stream handler rigged to stop early.

    Without ``capture_ffmpeg`` it stops once the PCM format is picked; with it, the
    handler runs on to the encode ffmpeg call and records its keyword arguments.
    """
    streamdetails = make_buffer_stream_details(media_type, is_realtime=is_realtime)
    queue_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="Track",
        uri="library://track/1",
        duration=180,
        streamdetails=streamdetails,
        media_item=None,
        media_type=media_type,
        available=True,
        extra_attributes={},
        image=None,
    )
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        current_item=queue_item,
        crossfade_enabled=True,
        overlay_enabled=False,
        overlay_source=None,
    )
    mass = MagicMock()
    mass.player_queues.get.return_value = queue
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", last_served_item_id=None
    )
    mass.player_queues.get_item.return_value = queue_item
    mass.config.get_raw_core_config_value.return_value = 8
    protocol = MagicMock(protocol_id="player-1", display_name="Player")
    protocol.icy_metadata = IcyMetadata.DISABLED
    protocol.provider.domain = player_provider_domain
    protocol.supported_features = {PlayerFeature.GAPLESS_PLAYBACK}
    mass.players.get_output_protocol.return_value = protocol

    seen: dict[str, Any] = {}

    async def _select_pcm_format(**kwargs: Any) -> Any:
        seen["crossfade_enabled"] = kwargs["crossfade_enabled"]
        if capture_ffmpeg is None:
            raise PcmFormatRequested
        return PCM_16

    audio = MagicMock()
    audio.select_pcm_format = _select_pcm_format
    audio.fade_into_pending = MagicMock(return_value=False)
    pass_live_dsp_through(audio)
    controller = real_streams_controller(mass, audio, {})
    controller.logger = MagicMock()
    controller._log_request = MagicMock()
    controller.get_crossfade_mode = MagicMock(return_value=CrossfadeMode.SMART_CROSSFADE)
    controller.plans_smart_fades = MagicMock(return_value=True)
    request = MagicMock()
    request.method = "GET"
    request.match_info = {
        "queue_id": "queue-1",
        "player_id": "player-1",
        "session_id": "session-1",
        "queue_item_id": "item-1",
        "fmt": "flac",
    }
    if capture_ffmpeg is not None:
        audio.get_output_format = AsyncMock(
            return_value=AudioFormat(
                content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2
            )
        )
        protocol.playback_quirks = set()
        controller._update_audio_processing_context = MagicMock()
        audio.get_player_output_plan = MagicMock(return_value=SimpleNamespace(filter_params=[]))

        def _capture_ffmpeg_args(**kwargs: Any) -> None:
            seen["extra_input_args"] = kwargs["extra_input_args"]
            seen["audio_input"] = kwargs["audio_input"]
            raise FfmpegArgsCaptured

        capture_ffmpeg.setattr(controller_mod, "get_ffmpeg_stream", _capture_ffmpeg_args)
        capture_ffmpeg.setattr(
            controller_mod,
            "web",
            SimpleNamespace(StreamResponse=FakeStreamResponse, HTTPNotFound=web.HTTPNotFound),
        )
    return controller, request, seen


def flow_handler_stopping_at_encode(
    monkeypatch: pytest.MonkeyPatch, *, is_realtime: bool
) -> tuple[Any, MagicMock, dict[str, Any]]:
    """Return a flow stream handler rigged to stop at the encode ffmpeg call."""
    start_queue_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="Track",
        uri="library://track/1",
        duration=180,
        streamdetails=make_buffer_stream_details(MediaType.TRACK, is_realtime=is_realtime),
        media_item=None,
        media_type=MediaType.TRACK,
        extra_attributes={},
        image=None,
    )
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        current_item=start_queue_item,
        crossfade_enabled=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    mass = MagicMock()
    mass.player_queues.get.return_value = queue
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", flow_mode_stream_log=[]
    )
    mass.player_queues.flow_stream_finished.return_value = False
    mass.player_queues.get_item.return_value = start_queue_item
    protocol = MagicMock(protocol_id="player-1", display_name="Player", group_members=[])
    protocol.icy_metadata = IcyMetadata.DISABLED
    protocol.playback_quirks = set()
    mass.players.get_output_protocol.return_value = protocol

    audio = MagicMock()
    audio.select_flow_pcm_format = AsyncMock(return_value=PCM_16)
    audio.get_output_format = AsyncMock(
        return_value=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2
        )
    )
    audio.get_player_output_plan = MagicMock(return_value=SimpleNamespace(filter_params=[]))
    pass_live_dsp_through(audio)

    controller = real_streams_controller(mass, audio, {})
    controller.logger = MagicMock()
    controller._log_request = MagicMock()
    controller._update_audio_processing_context = MagicMock()
    controller._active_output_streams = 0
    controller._boundary_mix_owners = {}
    controller.get_crossfade_mode = MagicMock(return_value=CrossfadeMode.DISABLED)

    seen: dict[str, Any] = {}

    def _capture_ffmpeg_args(**kwargs: Any) -> None:
        seen["extra_input_args"] = kwargs["extra_input_args"]
        raise FfmpegArgsCaptured

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _capture_ffmpeg_args)
    monkeypatch.setattr(
        controller_mod,
        "web",
        SimpleNamespace(StreamResponse=FakeStreamResponse, HTTPNotFound=web.HTTPNotFound),
    )

    request = MagicMock()
    request.method = "GET"
    request.headers = {}
    request.match_info = {
        "queue_id": "queue-1",
        "player_id": "player-1",
        "session_id": "session-1",
        "queue_item_id": "item-1",
        "fmt": "flac",
    }
    return controller, request, seen


def codec_audio_format(
    content_type: ContentType,
    sample_rate: int = 44100,
    bit_depth: int = 16,
    *,
    channels: int = 2,
    bit_rate: int | None = None,
) -> AudioFormat:
    """Return an AudioFormat with matching container and codec."""
    return AudioFormat(
        content_type=content_type,
        codec_type=content_type,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        channels=channels,
        bit_rate=bit_rate,
    )


def hi_res_stream_details(item_id: str = "item-1") -> StreamDetails:
    """Return hi-res lossless stream details."""
    return StreamDetails(
        provider="provider",
        item_id=item_id,
        audio_format=codec_audio_format(ContentType.FLAC, 96000, 24, bit_rate=3200),
        media_type=MediaType.TRACK,
    )


class OutputPlanRequested(Exception):
    """Signal that a stream handler reached output planning."""


def native_handler_stopping_at_output_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, MagicMock, list[str]]:
    """Return a native HTTP stream handler prepared to stop at output planning."""
    mass = MagicMock()
    streamdetails = hi_res_stream_details()
    queue_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="Track",
        duration=180,
        streamdetails=streamdetails,
        media_item=None,
        media_type=MediaType.TRACK,
        extra_attributes={},
        image=None,
    )
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        current_item=queue_item,
        crossfade_enabled=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    queue_data = SimpleNamespace(
        session_id="session-1",
        flow_mode_stream_log=[],
        last_served_item_id=None,
    )
    mass.player_queues.get.return_value = queue
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.flow_stream_finished.return_value = False
    mass.player_queues.get_item.return_value = queue_item
    mass.config.get_raw_core_config_value.return_value = 8

    group_members = ["protocol-1", "protocol-2"]
    protocol = MagicMock(protocol_id="protocol-1", display_name="Player")
    protocol.group_members = group_members
    protocol.icy_metadata = IcyMetadata.DISABLED
    protocol.supported_features = set()
    protocol.playback_quirks = set()
    mass.players.get_output_protocol.return_value = protocol
    # the queue's player is no group that shares one stream with its members
    mass.players.get_player.return_value.own_protocol.get_shared_stream.return_value = None

    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    output_format = codec_audio_format(ContentType.FLAC, 48000, 24)
    audio = MagicMock()
    audio.select_pcm_format = AsyncMock(return_value=pcm_format)
    audio.select_flow_pcm_format = AsyncMock(return_value=pcm_format)
    audio.get_output_format = AsyncMock(return_value=output_format)
    audio.get_player_output_plan.side_effect = OutputPlanRequested

    controller = real_streams_controller(mass, audio, {})
    controller.logger = MagicMock()
    controller._log_request = MagicMock()
    controller._update_audio_processing_context = MagicMock()
    controller._active_output_streams = 0
    controller._boundary_mix_owners = {}

    response = MagicMock()
    response.prepare = AsyncMock()
    monkeypatch.setattr(
        "music_assistant.controllers.streams.controller.web.StreamResponse",
        MagicMock(return_value=response),
    )
    request = MagicMock()
    request.method = "GET"
    request.headers = {}
    request.match_info = {
        "queue_id": "queue-1",
        "session_id": "session-1",
        "queue_item_id": "item-1",
        "player_id": "protocol-1",
        "fmt": "flac",
    }
    return controller, request, group_members


def serve_flac_as_hls(ctrl: Any, player: MagicMock) -> None:
    """
    Let a rig of a streams controller serve HLS to a player that takes FLAC as HLS.

    :param ctrl: The streams controller of the rig.
    :param player: The protocol of the player.
    """
    player.playable_formats = [FLAC_AS_HLS]
    player.output_codec_for.return_value = ContentType.FLAC
    player.flow_mode = False
    ctrl._hls_streams = KeptStreams()
    ctrl._live_hls_streams = KeptStreams()


def answered_body(resp: web.StreamResponse) -> bytes:
    """
    Return the body of a response that was answered in full.

    :param resp: The response.
    """
    assert isinstance(resp, web.Response)
    assert isinstance(resp.body, bytes)
    return resp.body


async def decode_fmp4(mp4: bytes) -> bytes:
    """
    Decode fragmented MP4 to 16 bit PCM.

    :param mp4: An init segment followed by fragments.
    """

    async def _mp4() -> AsyncGenerator[bytes]:
        yield mp4

    return b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(
                audio_input=_mp4(),
                input_format=AudioFormat(content_type=ContentType.MP4),
                output_format=PCM_16,
            )
        ]
    )


class ManualMonotonicTime:
    """The clock of the streams of a test, which moves only when the test moves it."""

    def __init__(self) -> None:
        """Initialize the clock."""
        self.now = 1000.0

    def monotonic(self) -> float:
        """Return the time."""
        return self.now


def _run_as_task(target: Any, **_kwargs: Any) -> Any:
    """Run a coroutine as a task, as the server does, and leave what a mock made alone."""
    return asyncio.ensure_future(target) if asyncio.iscoroutine(target) else MagicMock()
