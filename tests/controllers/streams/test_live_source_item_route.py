"""
Tests for the item route when the queue item is a live source.

A plugin source (Spotify Connect, the AirPlay receiver) can play as an item of a queue. The
route answers a probe of it without touching the plugin. Every GET selects the source on its
plugin with a token of its own before the stream details are asked for, and unselects it with
that token however the request ends.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import aclosing
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError, MediaNotFoundError
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import DEFAULT_STREAM_HEADERS, DLNA_CONTENT_FEATURES_REALTIME
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.models.media_capabilities import AudioSourceMixin
from tests.controllers.streams.route_rig import (
    HEADER_SIZE,
    ITEM_ID,
    PCM_16,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    Download,
    SingleItemRig,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

SOURCE_ID = "spotify_connect"
SOURCE_PROVIDER = "spotify_connect--1"
CHUNK = bytes(range(256)) * 16
TOKEN = re.compile(r"[0-9a-f]{32}")


class _SourceRig:
    """A rig whose queue item is a live source, which records what happens to it in order."""

    def __init__(self) -> None:
        """Initialize the rig."""
        self.rig = SingleItemRig(b"", duration=0)
        self.ctrl = self.rig.ctrl
        self.events: list[str] = []
        # whether the request was still registered as open when the source was unselected
        self.open_at_unselect: list[bool] = []
        self.source_audio: Callable[[], AsyncGenerator[bytes]] = self._three_chunks
        # what asking for the stream details of the source raises, if it fails
        self.details_error: Exception | None = None
        queue_item = self.rig.queue_item
        queue_item.media_item = MagicMock(
            media_type=MediaType.AUDIO_SOURCE, item_id=SOURCE_ID, provider=SOURCE_PROVIDER
        )
        queue_item.streamdetails = None
        self.streamdetails = StreamDetails(
            provider=SOURCE_PROVIDER,
            item_id=SOURCE_ID,
            audio_format=PCM_16,
            media_type=MediaType.AUDIO_SOURCE,
            stream_type=StreamType.CUSTOM,
            allow_seek=False,
        )
        self.provider = MagicMock(spec=AudioSourceMixin)
        self.provider.instance_id = SOURCE_PROVIDER
        self.provider.on_source_selected = AsyncMock(side_effect=self._selected)
        self.provider.on_source_unselected = AsyncMock(side_effect=self._unselected)
        self.ctrl.mass.get_provider.return_value = self.provider
        self.rig.queue_data.queue.overlay_enabled = False
        self.rig.player.requires_content_length = False
        self.rig.player.shows_stream_titles = False
        self.ctrl.audio.claim_item.side_effect = self._claim
        self.ctrl.audio.get_stream_details = AsyncMock(side_effect=self._details)
        self.ctrl.audio.get_queue_item_stream = MagicMock(side_effect=self._item_stream)

    @property
    def select_token(self) -> str:
        """Return the token the source was last selected with."""
        return str(self.provider.on_source_selected.call_args.args[3])

    def request(
        self,
        method: str = "GET",
        *,
        fmt: str = ContentType.WAV.value,
        hls_part: str | None = None,
        wanted: int | None = None,
    ) -> tuple[web.Request, Download]:
        """
        Build a request of the player for the queue item.

        :param method: The method of the request.
        :param fmt: The format the url names.
        :param hls_part: The part of an HLS stream the url names, if it names one.
        :param wanted: The bytes after which the player hangs up, None for all it gets.
        """
        download = Download(wanted)
        match_info = {
            "session_id": SESSION_ID,
            "queue_id": QUEUE_ID,
            "queue_item_id": ITEM_ID,
            "player_id": PLAYER_ID,
            "fmt": fmt,
        }
        if hls_part is not None:
            match_info["hls_part"] = hls_part
        request = make_mocked_request(
            method,
            f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.{fmt}",
            match_info=match_info,
            writer=download.writer,
            protocol=download.protocol,
            transport=download.transport,
        )
        return request, download

    async def fetch(self, method: str = "GET", **kwargs: Any) -> tuple[web.StreamResponse, bytes]:
        """
        Let the player fetch the queue item, and return the response and its body.

        :param method: The method of the request.
        :param kwargs: What else makes the request, as `request` takes it.
        """
        request, download = self.request(method, **kwargs)
        resp = await StreamsController.serve_queue_item_stream(self.ctrl, request)
        return resp, bytes(download.body)

    def assert_no_hooks(self) -> None:
        """Assert that the plugin of the source was neither selected nor unselected."""
        self.provider.on_source_selected.assert_not_awaited()
        self.provider.on_source_unselected.assert_not_awaited()

    def assert_unselected_with_its_token(self) -> None:
        """Assert that the source was unselected once, with the token it was selected with."""
        self.provider.on_source_selected.assert_awaited_once_with(
            SOURCE_ID, PLAYER_ID, QUEUE_ID, self.select_token
        )
        assert TOKEN.fullmatch(self.select_token)
        self.provider.on_source_unselected.assert_awaited_once_with(
            SOURCE_ID, QUEUE_ID, self.select_token
        )

    async def _three_chunks(self) -> AsyncGenerator[bytes]:
        for _ in range(3):
            yield CHUNK

    def _claim(self, *_args: Any) -> MagicMock:
        self.events.append("claim item")
        return MagicMock(side_effect=lambda: self.events.append("end claim"))

    async def _selected(self, *_args: Any) -> None:
        self.events.append("select")

    async def _unselected(self, *_args: Any) -> None:
        self.events.append("unselect")
        self.open_at_unselect.append(bool(self.ctrl._open_item_streams))

    async def _details(self, **_kwargs: Any) -> StreamDetails:
        self.events.append("details")
        if self.details_error is not None:
            raise self.details_error
        return self.streamdetails

    def _item_stream(self, **_kwargs: Any) -> AsyncGenerator[bytes]:
        return self._recorded(self.source_audio())

    async def _recorded(self, audio: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        self.events.append("audio")
        try:
            async with aclosing(audio):
                async for chunk in audio:
                    yield chunk
        finally:
            self.events.append("audio closed")


@pytest.fixture
def source_rig() -> _SourceRig:
    """Return a rig of a queue item that is a live source the player takes as WAV."""
    return _SourceRig()


@pytest.mark.parametrize(
    ("fmt", "hls_part", "content_type"),
    [
        ("flac", None, "audio/flac"),
        # most DLNA renderers can not take raw PCM
        ("s16le", None, "audio/wav"),
        ("flac", "index.m3u8", "application/vnd.apple.mpegurl"),
        ("flac", "0.m4s", "audio/mp4"),
    ],
    ids=["encoded", "pcm", "hls_playlist", "hls_segment"],
)
async def test_a_probe_is_answered_without_the_plugin(
    source_rig: _SourceRig, fmt: str, hls_part: str | None, content_type: str
) -> None:
    """A HEAD request selects nothing, opens nothing and asks for no stream details."""
    rig = source_rig

    resp, body = await rig.fetch("HEAD", fmt=fmt, hls_part=hls_part)

    assert resp.status == 200
    assert resp.headers["Content-Type"] == content_type
    assert resp.headers["contentFeatures.dlna.org"] == DLNA_CONTENT_FEATURES_REALTIME
    assert resp.headers["icy-name"] == rig.rig.queue_item.name
    assert body == b""
    rig.assert_no_hooks()
    assert rig.events == []
    rig.ctrl._release_abandoned_item_sources.assert_not_awaited()
    rig.ctrl.audio.get_queue_item_stream.assert_not_called()
    assert rig.ctrl._open_item_streams == {}


async def test_a_probe_of_a_source_whose_plugin_is_gone_is_refused(
    source_rig: _SourceRig,
) -> None:
    """A renderer that caches the answer to a probe is not told the source plays."""
    rig = source_rig
    rig.ctrl.mass.get_provider.return_value = None

    with pytest.raises(web.HTTPNotFound):
        await rig.fetch("HEAD")

    assert rig.events == []


async def test_a_probe_carries_the_stream_headers_of_a_live_source(source_rig: _SourceRig) -> None:
    """A renderer that keys off the probe learns it gets a stream it can not seek in."""
    resp, _body = await source_rig.fetch("HEAD")

    for name, value in DEFAULT_STREAM_HEADERS.items():
        if name != "icy-name":
            assert resp.headers[name] == value


async def test_a_probe_of_a_source_whose_plugin_is_gone_names_the_plugin(
    source_rig: _SourceRig,
) -> None:
    """The refusal says which plugin is gone."""
    source_rig.ctrl.mass.get_provider.return_value = None

    with pytest.raises(web.HTTPNotFound) as refusal:
        await source_rig.fetch("HEAD")

    assert refusal.value.reason == f"AudioSource provider {SOURCE_PROVIDER} unavailable"


async def test_a_source_the_player_filters_goes_through_the_encoder(
    source_rig: _SourceRig,
) -> None:
    """The filters of the player apply to a live source, so its audio is not passed as it is."""
    rig = source_rig
    rig.ctrl.audio.get_player_output_plan.return_value = MagicMock(filter_params=["volume=0.5"])

    async def _encoded(audio_input: AsyncGenerator[bytes], **_kwargs: Any) -> AsyncGenerator[bytes]:
        async with aclosing(audio_input):
            async for chunk in audio_input:
                yield chunk

    encode = MagicMock(side_effect=_encoded)
    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", encode):
        _resp, body = await rig.fetch()

    assert encode.call_args.kwargs["filter_params"] == ["volume=0.5"]
    assert body == CHUNK * 3


async def test_a_get_selects_the_source_before_its_details_and_unselects_it_after_its_stream(
    source_rig: _SourceRig,
) -> None:
    """The source is unselected once its audio is closed and the request is done with the item."""
    rig = source_rig
    rig.rig.player.requires_content_length = True
    rig.ctrl._finish_item_stream = AsyncMock(
        side_effect=lambda *_args: rig.events.append("hold until played out")
    )

    resp, body = await rig.fetch()

    assert resp.status == 200
    assert body[HEADER_SIZE:] == CHUNK * 3
    assert rig.events == [
        "claim item",
        "select",
        "details",
        "audio",
        "audio closed",
        "end claim",
        "unselect",
        "hold until played out",
    ]
    rig.assert_unselected_with_its_token()
    assert rig.open_at_unselect == [False]


async def test_every_get_selects_the_source_again_with_a_new_token(
    source_rig: _SourceRig,
) -> None:
    """A player that asks for the item again claims the source anew, also with its details known."""
    rig = source_rig

    await rig.fetch()
    first_token = rig.select_token
    rig.provider.on_source_unselected.assert_awaited_once_with(SOURCE_ID, QUEUE_ID, first_token)
    rig.provider.reset_mock()
    rig.events.clear()
    await rig.fetch()

    assert rig.select_token != first_token
    rig.assert_unselected_with_its_token()
    # the details of the first request are kept on the item
    assert rig.events == ["claim item", "select", "audio", "audio closed", "end claim", "unselect"]


@pytest.mark.parametrize(
    "end", ["source_ends", "player_hangs_up", "playback_moves_on", "source_fails"]
)
async def test_a_get_unselects_the_source_however_its_stream_ends(
    source_rig: _SourceRig, end: str
) -> None:
    """The source is unselected with its token once its audio is closed."""
    rig = source_rig

    async def _one_chunk_and(then: Callable[[], None]) -> AsyncGenerator[bytes]:
        yield CHUNK
        then()
        yield CHUNK

    def _move_on() -> None:
        rig.rig.queue_data.session_id = "sess2"

    def _fail() -> None:
        raise AudioError("source broke")

    if end == "playback_moves_on":
        rig.source_audio = lambda: _one_chunk_and(_move_on)
    elif end == "source_fails":
        rig.source_audio = lambda: _one_chunk_and(_fail)

    resp, body = await rig.fetch(
        wanted=HEADER_SIZE + len(CHUNK) if end == "player_hangs_up" else None
    )

    assert resp.status == 200
    assert body[HEADER_SIZE:].startswith(CHUNK)
    assert rig.events[-3:] == ["audio closed", "end claim", "unselect"]
    rig.assert_unselected_with_its_token()


async def test_a_get_that_is_cancelled_while_it_streams_unselects_the_source(
    source_rig: _SourceRig,
) -> None:
    """A cancelled request still hands the source back."""
    rig = source_rig
    streaming = asyncio.Event()

    async def _live() -> AsyncGenerator[bytes]:
        yield CHUNK
        streaming.set()
        # a live source waits for its next audio
        await asyncio.Event().wait()
        yield CHUNK

    rig.source_audio = _live
    request, _download = rig.request()
    task = asyncio.ensure_future(StreamsController.serve_queue_item_stream(rig.ctrl, request))
    await streaming.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert rig.events[-3:] == ["audio closed", "end claim", "unselect"]
    rig.assert_unselected_with_its_token()


@pytest.mark.parametrize("refused_at", ["select", "details"])
async def test_a_source_that_refuses_gets_a_404_and_is_unselected(
    source_rig: _SourceRig, refused_at: str
) -> None:
    """A plugin that refuses the player, or a source without details, is answered not found."""
    rig = source_rig
    if refused_at == "select":
        # e.g. a source that may not switch players has just redirected playback
        rig.provider.on_source_selected.side_effect = RuntimeError("switching disabled")
    else:
        rig.details_error = MediaNotFoundError("source not active")

    with pytest.raises(web.HTTPNotFound) as refusal:
        await rig.fetch()

    if refused_at == "select":
        assert refusal.value.reason == "switching disabled"
        assert rig.events == ["claim item", "end claim", "unselect"]
    else:
        assert rig.events == ["claim item", "select", "details", "end claim", "unselect"]
    rig.assert_unselected_with_its_token()


async def test_a_source_its_plugin_reports_gone_gets_a_404_and_is_unselected(
    source_rig: _SourceRig,
) -> None:
    """A source that is not there is answered not found, logged once, and still unselected."""
    rig = source_rig
    gone = MediaNotFoundError("source is not connected")
    rig.provider.on_source_selected.side_effect = gone

    with pytest.raises(web.HTTPNotFound) as refusal:
        await rig.fetch()

    assert refusal.value.reason == "source is not connected"
    assert rig.events == ["claim item", "end claim", "unselect"]
    rig.assert_unselected_with_its_token()
    rig.ctrl.logger.info.assert_called_once_with(
        "AudioSource %s is not available for player %s: %s", SOURCE_ID, PLAYER_ID, gone
    )


async def test_a_plugin_that_fails_while_it_selects_is_unselected_and_its_error_kept(
    source_rig: _SourceRig,
) -> None:
    """Only a refusal is a 404: another error stays a server error, and the source is released."""
    rig = source_rig
    rig.provider.on_source_selected.side_effect = ValueError("plugin broke")

    with pytest.raises(ValueError, match="plugin broke"):
        await rig.fetch()

    assert rig.events == ["claim item", "end claim", "unselect"]
    rig.assert_unselected_with_its_token()


async def test_a_plugin_that_fails_to_unselect_leaves_the_response_alone(
    source_rig: _SourceRig,
) -> None:
    """The failure is logged, and the player keeps the audio it got."""
    rig = source_rig
    rig.provider.on_source_unselected.side_effect = RuntimeError("plugin broke")

    resp, body = await rig.fetch()

    assert resp.status == 200
    assert body[HEADER_SIZE:] == CHUNK * 3
    rig.ctrl.logger.warning.assert_called_once()
    assert "on_source_unselected raised" in rig.ctrl.logger.warning.call_args.args[0]


async def test_a_get_of_a_source_whose_plugin_is_gone_is_refused_by_its_details(
    source_rig: _SourceRig,
) -> None:
    """Without its plugin nothing is selected, and the details that can not be had refuse it."""
    rig = source_rig
    rig.ctrl.mass.get_provider.return_value = None
    rig.details_error = MediaNotFoundError("provider gone")

    with pytest.raises(web.HTTPNotFound):
        await rig.fetch()

    assert rig.events == ["claim item", "details", "end claim"]
    rig.assert_no_hooks()


@pytest.mark.parametrize(
    ("method", "gone"),
    [("HEAD", "player"), ("GET", "player"), ("GET", "session")],
    ids=["probe_of_a_gone_player", "get_of_a_gone_player", "get_of_a_replaced_session"],
)
async def test_a_request_that_is_refused_before_the_source_touches_no_plugin(
    source_rig: _SourceRig, method: str, gone: str
) -> None:
    """A player that is gone, or a session replaced while the request was set up, selects nothing."""
    rig = source_rig
    if gone == "player":
        rig.ctrl.mass.players.get_output_protocol.return_value = None
    else:
        claim = rig.ctrl.audio.claim_item.side_effect

        def _claim_while_replaced(*args: Any) -> MagicMock:
            rig.rig.queue_data.session_id = "sess2"
            return claim(*args)  # type: ignore[no-any-return]

        rig.ctrl.audio.claim_item.side_effect = _claim_while_replaced

    with pytest.raises(web.HTTPNotFound):
        await rig.fetch(method)

    rig.assert_no_hooks()
    assert rig.events == ([] if gone == "player" else ["claim item", "end claim"])
    assert rig.ctrl._open_item_streams == {}
