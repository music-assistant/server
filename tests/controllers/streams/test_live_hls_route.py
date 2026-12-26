"""Tests for the routes when a player takes FLAC only as HLS: everything without a length is live HLS."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    RepeatMode,
)
from music_assistant_models.errors import AudioError
from music_assistant_models.player import PlayerMedia

from music_assistant.controllers.streams import live_hls_stream
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.kept_streams import KeptStreamKey
from music_assistant.controllers.streams.live_hls_stream import (
    LIVE_SOURCE_IDLE_TIMEOUT,
    LiveHlsStream,
)
from music_assistant.controllers.streams.live_sources import AudioSourceStream
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.models.player_protocol import Delivery, PlayableFormat
from music_assistant.providers.bluesound.player import BluesoundPlayer
from tests.controllers.streams.route_rig import (
    BASE_URL,
    FLAC_16,
    ITEM_ID,
    PCM_16,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    Download,
    ManualMonotonicTime,
    SingleItemRig,
    answered_body,
    decode_fmp4,
    make_tone,
    serve_flac_as_hls,
)
from tests.models.offered_formats_rig import EVERY_OPTION, protocol_with_config

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.usefixtures("ffmpeg_version_checked")

SOURCE_SESSION_ID = "source-session"
SOURCE_PLAYER_ID = "line_in_player"
_SOURCE_STREAM_SESSION_ID = "source-stream"


class _LiveRig:
    """A streams controller that serves the audio of a decoded buffer as live HLS streams."""

    def __init__(self, rig: SingleItemRig) -> None:
        """
        Initialize the rig.

        :param rig: A rig of a track for a player that takes FLAC only as HLS.
        """
        self.rig = rig
        self.ctrl = rig.ctrl
        # the head start every live encode was started with
        self.bursts: list[float | None] = []
        serve_flac_as_hls(rig.ctrl, rig.player)
        # the tests set the source a request names
        rig.ctrl._live_sources._resolve_audio_source_request = MagicMock()
        rig.ctrl.mass.player_queues.queue_data_or_none.return_value = rig.queue_data
        rig.ctrl.mass.player_queues.flow_stream_finished.return_value = False
        rig.queue_data.queue.overlay_enabled = False
        rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=self._item_stream)
        rig.ctrl.audio.get_queue_flow_stream = MagicMock(side_effect=self._item_stream)
        # the ends of the claims on the item that live streams hold, beside those of requests
        self.live_claims: list[MagicMock] = []
        rig.ctrl.audio.claim_item.side_effect = self._claim

    def pacing_args(self, burst: float | None = None) -> list[str]:
        """
        Record the head start of a live encode, and hand its audio over as it comes.

        :param burst: Seconds handed over at once.
        """
        self.bursts.append(burst)
        return []

    @property
    def encodes(self) -> int:
        """Return how many encodes read the audio of the track."""
        return int(
            self.ctrl.audio.get_queue_item_stream.call_count
            + self.ctrl.audio.get_queue_flow_stream.call_count
        )

    def live(self, key: KeptStreamKey) -> LiveHlsStream:
        """
        Return the live stream the player fetches under a key.

        :param key: What makes the stream.
        """
        live = self.ctrl._live_hls_streams.get(PLAYER_ID, key)
        assert isinstance(live, LiveHlsStream)
        return live

    async def release(self) -> None:
        """Release the streams of the queue, and wait until their encodes have ended."""
        streams = [
            live
            for registry in (
                self.ctrl._live_hls_streams,
                self.ctrl._live_sources._live_source_streams,
            )
            for files in registry._streams.values()
            for live in files.values()
        ]
        self.ctrl.release_queue_streams(QUEUE_ID, None)
        for live in streams:
            live.close()
            if live._task is not None:
                await asyncio.gather(live._task, return_exceptions=True)

    def _claim(self, _queue_item: object, _session_id: str, name: str) -> MagicMock:
        end_claim = MagicMock()
        if name.startswith("live HLS stream"):
            self.live_claims.append(end_claim)
        return end_claim

    def _item_stream(self, **kwargs: Any) -> AsyncGenerator[bytes]:
        start_ms = int(kwargs.get("seek_position", 0)) * 1000
        return self.rig.buffer.get_stream(
            output_format=kwargs["pcm_format"], seek_position_ms=start_ms, exact_seek=True
        )


def _part_request(route: str, part: str, method: str = "GET", **match_info: str) -> web.Request:
    """
    Build a request of the player for a part of a live HLS stream.

    :param route: The route the url names: single, flow or source.
    :param part: The playlist, the init segment or a segment.
    :param method: The method of the request.
    :param match_info: What the route makes of the url, beside its part.
    """
    download = Download()
    return make_mocked_request(
        method,
        f"/{route}/{part}",
        match_info={"player_id": PLAYER_ID, "fmt": "flac", "hls_part": part, **match_info},
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )


async def _fetch_item(rig: _LiveRig, part: str, method: str = "GET") -> web.StreamResponse:
    """
    Let the player fetch a part of the live HLS stream of the queue item.

    :param rig: The rig.
    :param part: The playlist, the init segment or a segment.
    :param method: The method of the request.
    """
    request = _part_request(
        "single",
        part,
        method,
        session_id=SESSION_ID,
        queue_id=QUEUE_ID,
        queue_item_id=ITEM_ID,
    )
    return await StreamsController.serve_queue_item_stream(rig.ctrl, request)


async def _fetch_flow(rig: _LiveRig, part: str) -> web.StreamResponse:
    """
    Let the player fetch a part of the flow stream of the queue as a live HLS stream.

    :param rig: The rig.
    :param part: The playlist, the init segment or a segment.
    """
    request = _part_request(
        "flow", part, session_id=SESSION_ID, queue_id=QUEUE_ID, queue_item_id=ITEM_ID
    )
    return await StreamsController.serve_queue_flow_stream(rig.ctrl, request)


async def _played(rig: _LiveRig, fetch: Any, count: int) -> bytes:
    """
    Let the player fetch the init segment and a number of segments, and return what it got.

    :param rig: The rig.
    :param fetch: Fetches a part of the stream.
    :param count: The number of segments.
    """
    body = answered_body(await fetch(rig, "init.mp4"))
    for index in range(count):
        body += answered_body(await fetch(rig, f"{index}.m4s"))
    return body


def _segments_listed(playlist: str) -> list[str]:
    """
    Return the segments a playlist lists.

    :param playlist: The playlist.
    """
    return [line for line in playlist.splitlines() if line.endswith(".m4s")]


class _ClockedLiveSource:
    """A live source a player fetches as a live HLS stream, on the clock of the test."""

    def __init__(
        self, rig: _LiveRig, monkeypatch: pytest.MonkeyPatch, endless: bool = True
    ) -> None:
        """
        Initialize the source, and serve it through the rig.

        :param rig: The rig that serves the stream.
        :param monkeypatch: Moves the live HLS streams to the clock of the test.
        :param endless: Run on until stopped, with the audio of the track each time the test
            sets `more`, instead of ending with the audio of the track.
        """
        self.rig = rig
        self.clock = ManualMonotonicTime()
        monkeypatch.setattr(live_hls_stream, "time", self.clock)
        # the selects and unselects of the source, in their order
        self.events: list[str] = []
        self.drained = asyncio.Event()
        self.more = asyncio.Event()
        self._endless = endless
        self.provider = MagicMock(
            on_source_unselected=AsyncMock(side_effect=lambda *_: self.events.append("unselect"))
        )
        session = MagicMock(
            playback_session_id=SOURCE_SESSION_ID,
            stream_session_id=_SOURCE_STREAM_SESSION_ID,
            player_id=SOURCE_PLAYER_ID,
            source_id="line_in",
        )
        rig.ctrl.mass.players.audio_sources.get.return_value = session
        rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
            session,
            rig.rig.player,
            MagicMock(),
        )
        rig.ctrl._live_sources._audio_source_formats = AsyncMock(return_value=(PCM_16, FLAC_16))
        rig.rig.player.live_stream_head_start.return_value = 0
        rig.ctrl.audio.get_audio_source_stream = MagicMock(side_effect=self._source)
        rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(side_effect=self._open)

    async def fetch(self, part: str, method: str = "GET") -> web.StreamResponse:
        """
        Let the player fetch a part of the live HLS stream of the source.

        :param part: The playlist, the init segment or a segment.
        :param method: The method of the request.
        """
        request = _part_request(
            "source",
            part,
            method,
            session_id=SOURCE_SESSION_ID,
            source_player_id=SOURCE_PLAYER_ID,
        )
        return await StreamsController.serve_audio_source_stream(self.rig.ctrl, request)

    def live(self) -> LiveHlsStream:
        """Return the live HLS stream the player fetches the source as."""
        live = self.rig.ctrl._live_sources._live_source_streams.get(
            PLAYER_ID, KeptStreamKey(SOURCE_SESSION_ID, SOURCE_PLAYER_ID, "line_in", 0)
        )
        assert isinstance(live, LiveHlsStream)
        return live

    async def idle_out(self, live: LiveHlsStream) -> None:
        """
        Let no request come for the idle timeout of a live source, then audio, and wait.

        :param live: The stream that ends at that audio.
        """
        assert live._task is not None
        self.clock.now += LIVE_SOURCE_IDLE_TIMEOUT
        self.more.set()
        await asyncio.wait({live._task}, timeout=2)

    async def _open(
        self, session: Any, _consumer_player_id: str, **_kwargs: Any
    ) -> AudioSourceStream:
        self.events.append("select")
        return AudioSourceStream(
            self.rig.ctrl,
            session,
            self.provider,
            MagicMock(),
            SOURCE_SESSION_ID,
            _SOURCE_STREAM_SESSION_ID,
        )

    async def _source(self, **kwargs: Any) -> AsyncGenerator[bytes]:
        while True:
            async for chunk in self.rig.rig.buffer.get_stream(
                output_format=kwargs["pcm_format"], seek_position_ms=0, exact_seek=True
            ):
                yield chunk
            if not self._endless:
                return
            self.drained.set()
            await self.more.wait()
            self.more.clear()


async def _live_rig(seconds: float, duration: int) -> _LiveRig:
    """
    Return a rig with a track whose source was read to its end.

    :param seconds: Length of the audio of the track.
    :param duration: The duration of the track as its provider gives it.
    """
    rig = SingleItemRig(make_tone(seconds), duration=duration, output_format=FLAC_16)
    await rig.decode()
    return _LiveRig(rig)


async def _repeating_track_rig(seek_position: int) -> _LiveRig:
    """
    Return a rig of a track of 23 seconds that repeats itself with crossfade, as a live stream.

    :param seek_position: The position the play of the track starts at.
    """
    rig = SingleItemRig(
        make_tone(23), duration=23, output_format=FLAC_16, seek_position=seek_position
    )
    await rig.decode()
    live_rig = _LiveRig(rig)
    rig.queue_data.queue.repeat_mode = RepeatMode.ONE
    rig.player.supported_features = {PlayerFeature.GAPLESS_PLAYBACK}
    rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    return live_rig


def _mixed_item_stream(rig: _LiveRig, fade_ends_at: int | None = None) -> None:
    """
    Let the stream of the track start where its stream details say, as the crossfade stream does.

    :param rig: The rig.
    :param fade_ends_at: The position a fade into the track ends at, which it moves the start
        of the stream details to once it runs.
    """

    def _stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        streamdetails = kwargs["queue_item"].streamdetails
        if fade_ends_at is not None:
            streamdetails.seek_position = fade_ends_at
        return rig.rig.buffer.get_stream(
            output_format=kwargs["pcm_format"],
            seek_position_ms=int(streamdetails.seek_position) * 1000,
            exact_seek=True,
        )

    rig.ctrl.audio.get_queue_item_stream_with_smartfade.side_effect = _stream


@pytest.fixture
async def live_rig() -> AsyncGenerator[_LiveRig]:
    """Return a rig of a track of 23 seconds, whose live encodes are not paced."""
    rig = await _live_rig(23, 23)
    with patch(
        "music_assistant.controllers.streams.controller.output_pacing_args",
        side_effect=rig.pacing_args,
    ):
        yield rig
    await rig.release()


async def test_a_radio_station_goes_out_as_a_live_stream_with_a_window(
    live_rig: _LiveRig,
) -> None:
    """A station is cut into segments of 3 seconds, paced with its head start in segments."""
    rig = live_rig
    rig.rig.queue_item.media_item = MagicMock(media_type=MediaType.RADIO)
    media = PlayerMedia(
        uri="radio://1",
        media_type=MediaType.RADIO,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == (
        f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac/index.m3u8"
    )

    playlist = answered_body(await _fetch_item(rig, "index.m3u8")).decode()
    # a station does not wait for its player, so it is cut to its end without more requests
    live = rig.live(KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0))
    async with asyncio.timeout(10):
        while not live.ended:
            await asyncio.sleep(0.02)
    playlist = answered_body(await _fetch_item(rig, "index.m3u8")).decode()
    audio = await decode_fmp4(await _played(rig, _fetch_item, 7))

    assert "#EXT-X-TARGETDURATION:3" in playlist
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" not in playlist
    assert _segments_listed(playlist) == [f"{index}.m4s" for index in range(8)]
    assert audio == rig.rig.pcm[: 7 * 3 * PCM_16.pcm_sample_size]
    # a station rounds its head start of 5 seconds up to two segments
    assert rig.bursts == [6]
    assert rig.encodes == 1
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(
        QUEUE_ID, ITEM_ID, faded_in=False
    )
    # a station runs with its source, here to its end, where its claim on the item ends
    [end_claim] = rig.live_claims
    end_claim.assert_called_once_with()


async def test_a_track_without_a_length_to_declare_goes_out_as_an_event_stream(
    live_rig: _LiveRig,
) -> None:
    """It plays to its end, and a new play of it gets a new stream."""
    rig = live_rig
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False

    first = answered_body(await _fetch_item(rig, "index.m3u8")).decode()
    live = rig.live(KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0))
    # the encode waits for the player, and holds its claim on the item meanwhile
    [end_claim] = rig.live_claims
    end_claim.assert_not_called()
    audio = await decode_fmp4(await _played(rig, _fetch_item, 8))
    async with asyncio.timeout(10):
        while not live.ended:
            await asyncio.sleep(0.02)
    last = answered_body(await _fetch_item(rig, "index.m3u8")).decode()
    end_claim.assert_called_once_with()

    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in first
    assert _segments_listed(first)[0] == "0.m4s"
    assert audio == rig.rig.pcm
    assert _segments_listed(last) == [f"{index}.m4s" for index in range(8)]
    assert last.endswith("#EXTINF:2.000000,\n7.m4s\n#EXT-X-ENDLIST\n")
    assert rig.bursts == [12]
    rig.ctrl._queue_stream_requests.mark_served_to_end.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )
    assert rig.ctrl._item_delivery.delivery_choice(QUEUE_ID, ITEM_ID) == Delivery.STREAM
    # the player got the end: a request for the playlist after it is another play
    answered_body(await _fetch_item(rig, "index.m3u8"))
    assert rig.encodes == 2


async def test_every_part_of_a_live_stream_allows_any_origin(live_rig: _LiveRig) -> None:
    """A Cast receiver fetches the parts from the web page of its app."""
    rig = live_rig
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False

    parts = [await _fetch_item(rig, part) for part in ("index.m3u8", "init.mp4", "0.m4s")]

    assert all(part.headers["Access-Control-Allow-Origin"] == "*" for part in parts)


async def test_a_flow_stream_as_hls_is_still_fetched_between_two_segments(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player that plays asks for a part now and then; one that stopped asks no more."""
    rig = live_rig
    clock = ManualMonotonicTime()
    monkeypatch.setattr(live_hls_stream, "time", clock)
    rig.rig.player.flow_mode = True
    rig.ctrl._get_flow_start_item.return_value = rig.rig.queue_item
    rig.ctrl.flow_stream_blends_items.return_value = False
    rig.ctrl.audio.select_flow_pcm_format = AsyncMock(return_value=PCM_16)
    await _fetch_flow(rig, "index.m3u8")
    await _fetch_flow(rig, "0.m4s")

    assert not rig.ctrl.requested_item_ids(QUEUE_ID, SESSION_ID)
    assert rig.ctrl.still_fetched(QUEUE_ID, SESSION_ID)

    clock.now += live_hls_stream.IDLE_TIMEOUT
    await asyncio.sleep(1)
    assert not rig.ctrl.still_fetched(QUEUE_ID, SESSION_ID)


async def test_a_live_stream_starts_with_its_playlist(live_rig: _LiveRig) -> None:
    """A probe starts nothing, and a part of a stream that is not there is a 404."""
    rig = live_rig
    rig.rig.queue_item.duration = None

    probe = await _fetch_item(rig, "index.m3u8", method="HEAD")
    with pytest.raises(web.HTTPNotFound):
        await _fetch_item(rig, "0.m4s")

    assert probe.status == 200
    assert probe.headers["Content-Type"] == "application/vnd.apple.mpegurl"
    assert rig.encodes == 0


async def test_the_flow_stream_goes_out_as_an_event_stream(live_rig: _LiveRig) -> None:
    """Its segments are kept for the player that plays them out once the flow ended."""
    rig = live_rig
    rig.rig.player.flow_mode = True
    rig.ctrl._get_flow_start_item.return_value = rig.rig.queue_item
    rig.ctrl.flow_stream_blends_items.return_value = False
    rig.ctrl.audio.select_flow_pcm_format = AsyncMock(return_value=PCM_16)
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == (
        f"{BASE_URL}/flow/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac/index.m3u8"
    )

    first = answered_body(await _fetch_flow(rig, "index.m3u8")).decode()
    audio = await decode_fmp4(await _played(rig, _fetch_flow, 8))
    rig.ctrl.mass.player_queues.flow_stream_finished.return_value = True
    last = answered_body(await _fetch_flow(rig, "index.m3u8")).decode()

    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in first
    assert _segments_listed(first)[0] == "0.m4s"
    assert audio == rig.rig.pcm
    assert last.endswith("#EXT-X-ENDLIST\n")
    assert rig.bursts == [12]
    assert rig.encodes == 1
    # a flow that ended without a stream of the player is no stream to start
    await rig.release()
    with pytest.raises(web.HTTPNotFound):
        await _fetch_flow(rig, "index.m3u8")


async def test_a_live_source_goes_out_as_a_live_stream_with_a_window(
    live_rig: _LiveRig,
) -> None:
    """The source is selected once for its stream, and released when the stream ends."""
    rig = live_rig
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID, player_id=SOURCE_PLAYER_ID, source_id="line_in"
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    rig.ctrl._live_sources._audio_source_formats = AsyncMock(return_value=(PCM_16, FLAC_16))
    rig.rig.player.live_stream_head_start.return_value = 0
    source_stream = MagicMock()
    source_stream.stream.side_effect = lambda pcm_format: rig.rig.buffer.get_stream(
        output_format=pcm_format, seek_position_ms=0, exact_seek=True
    )
    source_stream.aclose = AsyncMock()
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(return_value=source_stream)
    media = PlayerMedia(
        uri="line_in",
        media_type=MediaType.AUDIO_SOURCE,
        queue_session_id=SOURCE_SESSION_ID,
        source_id=SOURCE_PLAYER_ID,
    )
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == (
        f"{BASE_URL}/source/{SOURCE_SESSION_ID}/{SOURCE_PLAYER_ID}/{PLAYER_ID}.flac/index.m3u8"
    )

    async def _fetch_source(rig: _LiveRig, part: str) -> web.StreamResponse:
        request = _part_request(
            "source", part, session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
        )
        return await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    playlist = answered_body(await _fetch_source(rig, "index.m3u8")).decode()
    audio = await decode_fmp4(await _played(rig, _fetch_source, 2))

    assert "#EXT-X-TARGETDURATION:3" in playlist
    assert audio == rig.rig.pcm[: 2 * 3 * PCM_16.pcm_sample_size]
    rig.ctrl._live_sources._open_audio_source_stream.assert_awaited_once_with(
        session, PLAYER_ID, selected_for=SOURCE_PLAYER_ID
    )
    assert rig.bursts == [3]

    # the source ended: a player that got the end and loads the source again gets a new stream
    for _ in range(100):
        if (
            answered_body(await _fetch_source(rig, "index.m3u8"))
            .decode()
            .endswith("#EXT-X-ENDLIST\n")
        ):
            break
        await asyncio.sleep(0.02)
    again = answered_body(await _fetch_source(rig, "index.m3u8")).decode()
    assert again.startswith("#EXTM3U")
    assert rig.ctrl._live_sources._open_audio_source_stream.await_count == 2
    await rig.release()
    source_stream.aclose.assert_awaited()


async def test_a_live_stream_of_an_item_gets_the_live_dsp_stage(live_rig: _LiveRig) -> None:
    """It follows DSP changes while it plays, as a plain stream of the item does."""
    rig = live_rig
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False

    answered_body(await _fetch_item(rig, "index.m3u8"))
    await _played(rig, _fetch_item, 1)

    assert rig.ctrl.audio.select_pcm_format.call_args.kwargs["dsp_stage"] is True
    call = rig.ctrl.audio.get_live_dsp_stream.call_args
    assert call.args[3] == (QUEUE_ID, SESSION_ID, ITEM_ID)
    assert call.kwargs["allow_stage"] is True
    assert call.kwargs["heard_at"].args[1] == (QUEUE_ID, SESSION_ID, ITEM_ID)
    # its head start is rounded up to whole segments, which the bound of a change counts
    assert call.kwargs["head_start"] == 12


async def test_a_live_stream_of_a_live_source_gets_the_live_dsp_stage(live_rig: _LiveRig) -> None:
    """It follows DSP changes too, and plays outside the playback sessions of the queue."""
    rig = live_rig
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID, player_id=SOURCE_PLAYER_ID, source_id="line_in"
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    rig.ctrl._live_sources._audio_source_formats = AsyncMock(return_value=(PCM_16, FLAC_16))
    rig.rig.player.live_stream_head_start.return_value = 0
    source_stream = MagicMock()
    source_stream.stream.side_effect = lambda pcm_format: rig.rig.buffer.get_stream(
        output_format=pcm_format, seek_position_ms=0, exact_seek=True
    )
    source_stream.aclose = AsyncMock()
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(return_value=source_stream)

    async def _fetch_source(rig: _LiveRig, part: str) -> web.StreamResponse:
        request = _part_request(
            "source", part, session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
        )
        return await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    answered_body(await _fetch_source(rig, "index.m3u8"))
    await _played(rig, _fetch_source, 1)

    call = rig.ctrl.audio.get_live_dsp_stream.call_args
    assert call.args[3] is None
    assert call.kwargs["allow_stage"] is True
    assert call.kwargs["heard_at"].args[1] is None


async def test_a_live_source_counts_once_as_an_output_stream(live_rig: _LiveRig) -> None:
    """A live source that goes out as a live stream is one output stream while it runs."""
    rig = live_rig
    stream_session_id = "source-stream"
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID,
        stream_session_id=stream_session_id,
        player_id=SOURCE_PLAYER_ID,
        source_id="line_in",
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    rig.ctrl._live_sources._audio_source_formats = AsyncMock(return_value=(PCM_16, FLAC_16))
    rig.ctrl._live_sources._close_audio_source = AsyncMock()
    rig.rig.player.live_stream_head_start.return_value = 0
    source_ended = asyncio.Event()

    async def _source(**kwargs: Any) -> AsyncGenerator[bytes]:
        async for chunk in rig.rig.buffer.get_stream(
            output_format=kwargs["pcm_format"], seek_position_ms=0, exact_seek=True
        ):
            yield chunk
        # a live source runs on until it is stopped
        await source_ended.wait()

    rig.ctrl.audio.get_audio_source_stream = MagicMock(side_effect=_source)
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(
        return_value=AudioSourceStream(
            rig.ctrl, session, MagicMock(), MagicMock(), SOURCE_SESSION_ID, stream_session_id
        )
    )
    request = _part_request(
        "source", "index.m3u8", session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
    )

    await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    assert rig.ctrl._active_output_streams == 1
    source_ended.set()
    await rig.release()
    assert rig.ctrl._active_output_streams == 0


async def test_releasing_the_live_source_streams_of_a_player_releases_its_source(
    live_rig: _LiveRig,
) -> None:
    """Releasing the live source streams of a player ends its stream and unselects the source."""
    rig = live_rig
    stream_session_id = "source-stream"
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID,
        stream_session_id=stream_session_id,
        player_id=SOURCE_PLAYER_ID,
        source_id="line_in",
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    rig.ctrl._live_sources._audio_source_formats = AsyncMock(return_value=(PCM_16, FLAC_16))
    rig.rig.player.live_stream_head_start.return_value = 0
    provider = MagicMock(on_source_unselected=AsyncMock())

    async def _source(**kwargs: Any) -> AsyncGenerator[bytes]:
        async for chunk in rig.rig.buffer.get_stream(
            output_format=kwargs["pcm_format"], seek_position_ms=0, exact_seek=True
        ):
            yield chunk
        # a live source runs on until it is stopped
        await asyncio.Event().wait()

    rig.ctrl.audio.get_audio_source_stream = MagicMock(side_effect=_source)
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(
        return_value=AudioSourceStream(
            rig.ctrl, session, provider, MagicMock(), SOURCE_SESSION_ID, stream_session_id
        )
    )

    async def _fetch_source(rig: _LiveRig, part: str) -> web.StreamResponse:
        request = _part_request(
            "source", part, session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
        )
        return await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    await _fetch_source(rig, "index.m3u8")
    await _played(rig, _fetch_source, 2)
    key = KeptStreamKey(SOURCE_SESSION_ID, SOURCE_PLAYER_ID, "line_in", 0)
    live = rig.ctrl._live_sources._live_source_streams.get(PLAYER_ID, key)
    assert live is not None
    assert live._task is not None

    # the stream of another player runs on
    rig.ctrl.release_live_source_streams("other_player")
    await asyncio.wait({live._task}, timeout=0.2)
    assert not live._task.done()
    assert rig.ctrl._live_sources._live_source_streams.get(PLAYER_ID, key) is live
    provider.on_source_unselected.assert_not_awaited()

    rig.ctrl.release_live_source_streams(SOURCE_PLAYER_ID)
    await asyncio.wait({live._task}, timeout=2)
    assert live._task.done()
    provider.on_source_unselected.assert_awaited_once_with(
        "line_in", SOURCE_PLAYER_ID, stream_session_id
    )
    assert rig.ctrl._live_sources._live_source_streams.get(PLAYER_ID, key) is None
    with pytest.raises(web.HTTPNotFound):
        await _fetch_source(rig, "2.m4s")


async def test_a_live_source_nobody_asks_for_is_released_after_its_own_idle_timeout(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker stopped from its own app asks for nothing more, and lets the source go."""
    source = _ClockedLiveSource(live_rig, monkeypatch)
    await source.fetch("index.m3u8")
    live = source.live()
    async with asyncio.timeout(10):
        await source.drained.wait()
    assert live._task is not None
    assert not live._task.done()

    await source.idle_out(live)

    assert live._task.done()
    source.provider.on_source_unselected.assert_awaited_once_with(
        "line_in", SOURCE_PLAYER_ID, _SOURCE_STREAM_SESSION_ID
    )


async def test_a_live_source_resumed_after_its_stream_gave_up_gets_a_new_stream(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker that resumes a long pause from its own app selects the source again."""
    source = _ClockedLiveSource(live_rig, monkeypatch)
    await source.fetch("index.m3u8")
    given_up = source.live()
    async with asyncio.timeout(10):
        await source.drained.wait()
    await source.idle_out(given_up)

    playlist = answered_body(await source.fetch("index.m3u8")).decode()

    assert source.live() is not given_up
    assert source.events == ["select", "unselect", "select"]
    assert _segments_listed(playlist)
    assert "#EXT-X-ENDLIST" not in playlist


async def test_only_a_playlist_request_starts_a_new_stream_after_one_gave_up(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request for a segment of the stream that gave up, or a probe, selects nothing."""
    source = _ClockedLiveSource(live_rig, monkeypatch)
    await source.fetch("index.m3u8")
    given_up = source.live()
    async with asyncio.timeout(10):
        await source.drained.wait()
    await source.idle_out(given_up)

    with pytest.raises(web.HTTPNotFound):
        await source.fetch("0.m4s")
    await source.fetch("index.m3u8", "HEAD")

    assert source.live() is given_up
    assert source.events == ["select", "unselect"]


async def test_a_live_source_that_ended_is_played_out_from_its_stream(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player still inside the idle timeout gets the end of the stream, not a new one."""
    monkeypatch.setattr(live_hls_stream, "_CHECK_INTERVAL", 0.01)
    source = _ClockedLiveSource(live_rig, monkeypatch, endless=False)
    await source.fetch("index.m3u8")
    live = source.live()
    async with asyncio.timeout(10):
        while not live.ended:
            await asyncio.sleep(0.02)
    source.clock.now += LIVE_SOURCE_IDLE_TIMEOUT - 1
    await asyncio.sleep(0.05)

    playlist = answered_body(await source.fetch("index.m3u8")).decode()

    assert source.live() is live
    assert playlist.endswith("#EXT-X-ENDLIST\n")
    assert answered_body(await source.fetch("0.m4s"))
    assert source.events == ["select", "unselect"]


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.TRACK])
async def test_a_station_or_track_runs_on_without_a_request_past_the_live_source_timeout(
    live_rig: _LiveRig, monkeypatch: pytest.MonkeyPatch, media_type: MediaType
) -> None:
    """A paused player asks for nothing: its queue stops it at its pause timeout."""
    rig = live_rig
    clock = ManualMonotonicTime()
    monkeypatch.setattr(live_hls_stream, "time", clock)
    monkeypatch.setattr(live_hls_stream, "_CHECK_INTERVAL", 0.01)
    rig.rig.queue_item.media_item = MagicMock(media_type=media_type)
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False

    answered_body(await _fetch_item(rig, "index.m3u8"))
    live = rig.live(KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0))
    assert live._task is not None
    clock.now += LIVE_SOURCE_IDLE_TIMEOUT + 1
    await asyncio.wait({live._task}, timeout=0.2)

    assert not live._task.done()
    assert live.wanted()


async def test_the_first_request_settles_whether_an_item_goes_out_with_its_length(
    live_rig: _LiveRig,
) -> None:
    """A url handed out before the stream details tell more commits the item to HLS only."""
    rig = live_rig
    queue_item = rig.rig.queue_item
    streamdetails = queue_item.streamdetails
    assert streamdetails is not None
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )
    assert (await rig.ctrl.resolve_stream_url(PLAYER_ID, media)).endswith("/index.m3u8")
    assert rig.ctrl.serves_in_parts(rig.rig.player, queue_item)
    # the source turns out to be one that can not seek
    streamdetails.allow_seek = False

    playlist = answered_body(await _fetch_item(rig, "index.m3u8")).decode()

    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in playlist
    assert not rig.ctrl.serves_in_parts(rig.rig.player, queue_item)


@pytest.mark.parametrize("refused", [False, True])
async def test_a_live_source_that_fails_to_open_is_logged(
    live_rig: _LiveRig, refused: bool
) -> None:
    """A source that does not open answers the playlist with a 404, and the log says why."""
    rig = live_rig
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID, player_id=SOURCE_PLAYER_ID, source_id="line_in"
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    error = AudioSourceRefusedError("redirected") if refused else RuntimeError("plugin broke")
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(side_effect=error)
    request = _part_request(
        "source", "index.m3u8", session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
    )

    rig.ctrl.logger.error.reset_mock()
    with pytest.raises(web.HTTPNotFound):
        await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    # a refusal is logged where the source refuses
    assert rig.ctrl.logger.error.called is not refused


async def test_a_live_source_that_fails_to_open_with_a_multi_line_error_still_gets_a_404(
    live_rig: _LiveRig,
) -> None:
    """An error text with a line break can not be a reason phrase, so the 404 carries its own."""
    rig = live_rig
    session = MagicMock(
        playback_session_id=SOURCE_SESSION_ID, player_id=SOURCE_PLAYER_ID, source_id="line_in"
    )
    rig.ctrl.mass.players.audio_sources.get.return_value = session
    rig.ctrl._live_sources._resolve_audio_source_request.return_value = (
        session,
        rig.rig.player,
        MagicMock(),
    )
    error = RuntimeError("plugin broke\nTraceback follows")
    rig.ctrl._live_sources._open_audio_source_stream = AsyncMock(side_effect=error)
    request = _part_request(
        "source", "index.m3u8", session_id=SOURCE_SESSION_ID, source_player_id=SOURCE_PLAYER_ID
    )

    with pytest.raises(web.HTTPNotFound) as raised:
        await StreamsController.serve_audio_source_stream(rig.ctrl, request)

    assert raised.value.reason == "Failed to open AudioSource"


async def test_a_live_stream_of_an_item_whose_audio_fails_is_logged(live_rig: _LiveRig) -> None:
    """The log names the item and the player, and the reason at the bottom of the chain."""
    rig = live_rig
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False
    cause = AudioError("Spotify would not play spotify:track:aaa")

    async def _failing_source(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"\x00" * PCM_16.pcm_sample_size
        raise AudioError("Error while reading the source") from cause

    rig.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=_failing_source)

    answered_body(await _fetch_item(rig, "index.m3u8"))
    live = rig.live(KeptStreamKey(SESSION_ID, QUEUE_ID, ITEM_ID, 0))
    async with asyncio.timeout(10):
        while not live.ended:
            await asyncio.sleep(0.02)

    logged = rig.ctrl.logger.error.call_args.args
    assert logged == (
        "Error streaming QueueItem %s (%s) to %s: %s",
        rig.rig.queue_item.name,
        rig.rig.queue_item.uri,
        rig.rig.player.display_name,
        cause,
    )


async def test_a_player_that_takes_flac_as_a_stream_too_gets_no_live_hls() -> None:
    """A stream without a length goes out as HLS only to a player that takes it no other way."""
    rig = await _live_rig(5, 5)
    rig.rig.player.playable_formats = [
        PlayableFormat(ContentType.FLAC, (44100,), (16,), (Delivery.HLS, Delivery.STREAM))
    ]
    rig.rig.player.flow_mode = True
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )

    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, media) == (
        f"{BASE_URL}/flow/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac"
    )


async def test_a_bluesound_player_gets_a_track_as_hls_and_the_rest_as_a_stream() -> None:
    """BluOS plays a VOD playlist itself, but can not play a live one."""
    rig = await _live_rig(5, 5)
    player = rig.rig.player
    player.playable_formats = protocol_with_config(
        BluesoundPlayer, {}, EVERY_OPTION
    ).playable_formats
    item_url = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac"
    track = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )
    radio = PlayerMedia(
        uri="radio://1",
        media_type=MediaType.RADIO,
        queue_item_id=ITEM_ID,
        queue_session_id=SESSION_ID,
        source_id=QUEUE_ID,
    )

    assert not rig.ctrl._item_delivery.streams_as_hls(player, ContentType.FLAC)
    assert rig.ctrl.item_delivery(player, rig.rig.queue_item, ContentType.FLAC) == Delivery.HLS
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, track) == f"{item_url}/index.m3u8"
    player.flow_mode = True
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, track) == (
        f"{BASE_URL}/flow/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac"
    )
    rig.rig.queue_item.media_item = MagicMock(media_type=MediaType.RADIO)
    assert await rig.ctrl.resolve_stream_url(PLAYER_ID, radio) == item_url


@pytest.mark.parametrize(
    ("crossfade", "fade_into_it_pending", "mode"),
    [(False, True, CrossfadeMode.DISABLED), (True, False, CrossfadeMode.STANDARD_CROSSFADE)],
    ids=["fade_into_it_pending", "crossfade"],
)
async def test_a_track_as_a_live_stream_is_mixed_as_its_queue_asks(
    live_rig: _LiveRig, crossfade: bool, fade_into_it_pending: bool, mode: CrossfadeMode
) -> None:
    """The live stream of a track plays the fade into it, or mixes its end into the next track."""
    rig = live_rig
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    streamdetails.allow_seek = False
    if crossfade:
        rig.rig.player.supported_features = {PlayerFeature.GAPLESS_PLAYBACK}
        rig.ctrl.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    rig.ctrl.audio.fade_into_pending.return_value = fade_into_it_pending
    mixed_stream = rig.ctrl.audio.get_queue_item_stream_with_smartfade
    mixed_stream.side_effect = rig._item_stream

    answered_body(await _fetch_item(rig, "index.m3u8"))
    await _played(rig, _fetch_item, 1)

    assert mixed_stream.call_args.kwargs["crossfade_mode"] == mode
    rig.ctrl.audio.get_queue_item_stream.assert_not_called()
    rig.ctrl.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(
        QUEUE_ID, ITEM_ID, faded_in=fade_into_it_pending
    )


async def test_a_radio_station_as_a_live_stream_goes_out_mixed_with_the_overlay(
    live_rig: _LiveRig,
) -> None:
    """The overlay of the queue rides on the live stream of a station, and its details say so."""
    rig = live_rig
    rig.rig.queue_item.media_item = MagicMock(media_type=MediaType.RADIO)
    rig.rig.queue_data.queue.overlay_enabled = True
    overlay_mix = rig.ctrl.audio.get_overlay_mixed_stream
    overlay_mix.side_effect = lambda _queue, audio, _pcm_format: audio

    answered_body(await _fetch_item(rig, "index.m3u8"))
    await _played(rig, _fetch_item, 1)

    overlay_mix.assert_called_once_with(rig.rig.queue_data.queue, ANY, PCM_16)
    context = rig.ctrl._update_audio_processing_context.call_args.kwargs
    assert context["overlay_enabled"] is True


async def test_a_seeked_track_keeps_its_live_stream_when_its_repeat_loads() -> None:
    """
    A play of a track that started further in keeps its live stream.

    Loading the next play of a track that repeats itself moves the start of its stream
    details back to 0, while the player still plays the play that started further in.
    """
    rig = await _repeating_track_rig(seek_position=10)
    _mixed_item_stream(rig)
    streamdetails = rig.rig.queue_item.streamdetails
    assert streamdetails is not None
    second = PCM_16.pcm_sample_size
    with patch(
        "music_assistant.controllers.streams.controller.output_pacing_args",
        side_effect=rig.pacing_args,
    ):
        answered_body(await _fetch_item(rig, "index.m3u8"))
        played = answered_body(await _fetch_item(rig, "init.mp4"))
        played += answered_body(await _fetch_item(rig, "0.m4s"))
        streamdetails.seek_position = 0
        played += answered_body(await _fetch_item(rig, "1.m4s"))
        playlist = answered_body(await _fetch_item(rig, "index.m3u8")).decode()
        played += answered_body(await _fetch_item(rig, "2.m4s"))
        await rig.release()

    assert rig.ctrl.audio.get_queue_item_stream_with_smartfade.call_count == 1
    assert _segments_listed(playlist)[:3] == ["0.m4s", "1.m4s", "2.m4s"]
    assert await decode_fmp4(played) == rig.rig.pcm[10 * second : 19 * second]


async def test_a_fade_into_a_track_keeps_its_live_stream() -> None:
    """A fade into a track moves the start of its stream details once its live stream runs."""
    rig = await _repeating_track_rig(seek_position=0)
    _mixed_item_stream(rig, fade_ends_at=6)
    second = PCM_16.pcm_sample_size
    with patch(
        "music_assistant.controllers.streams.controller.output_pacing_args",
        side_effect=rig.pacing_args,
    ):
        answered_body(await _fetch_item(rig, "index.m3u8"))
        played = await _played(rig, _fetch_item, 2)
        await rig.release()

    assert rig.ctrl.audio.get_queue_item_stream_with_smartfade.call_count == 1
    assert await decode_fmp4(played) == rig.rig.pcm[6 * second : 12 * second]
