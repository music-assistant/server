"""Tests for the announcement stream lifecycle in the streams controller."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.controllers.players.helpers import AnnounceData
from music_assistant.controllers.streams.announcements import (
    ANNOUNCEMENT_PCM_FORMAT,
    AnnouncementRender,
    AnnouncementRenderer,
)
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.models.player_protocol import PlayableFormat
from tests.controllers.streams.route_rig import Download

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=44100,
    bit_depth=16,
    channels=2,
)
ONE_SECOND_CHUNK = b"\x00" * ANNOUNCEMENT_PCM_FORMAT.pcm_sample_size


def _announce_data(
    announce_player_id: str | None = None, pre_announce: bool = False
) -> AnnounceData:
    return AnnounceData(
        announcement_url="http://test/announcement.mp3",
        pre_announce=pre_announce,
        pre_announce_url="http://test/chime.mp3",
        announce_player_id=announce_player_id,
    )


def _announcement(pre_announce: bool = False) -> PlayerMedia:
    """Return the PlayerMedia a player is handed for an announcement."""
    return PlayerMedia(
        uri="http://ma/announcement/player_1.mp3",
        media_type=MediaType.ANNOUNCEMENT,
        custom_data=dict(_announce_data(pre_announce=pre_announce)),
    )


def _fake_ffmpeg_stream(chunks: int) -> Any:
    """Return a get_ffmpeg_stream stand-in yielding the given number of 1-second chunks."""

    def _factory(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        async def _stream() -> AsyncGenerator[bytes]:
            for _ in range(chunks):
                yield ONE_SECOND_CHUNK

        return _stream()

    return _factory


def _controller(renderer: AnnouncementRenderer) -> StreamsController:
    """Return a StreamsController stub that only knows about announcements."""
    controller = StreamsController.__new__(StreamsController)
    controller.announcement_renderer = renderer
    return controller


@pytest.mark.asyncio
async def test_source_is_rendered_once_for_all_consumers() -> None:
    """Every consumer of the same announcement is served from a single render."""
    renderer = AnnouncementRenderer()
    controller = _controller(renderer)
    factory = MagicMock(side_effect=_fake_ffmpeg_stream(3))

    async def _read() -> list[bytes]:
        return [
            chunk
            async for chunk in controller.get_announcement_stream(_announce_data(), PCM_FORMAT)
        ]

    with patch("music_assistant.controllers.streams.announcements.get_ffmpeg_stream", factory):
        # play_announcement holds a reference for the duration of the announcement
        owner_render = renderer.acquire(_announce_data())
        # two group members read at the same time, a HEAD probe read before them
        sequential = await _read()
        concurrent = await asyncio.gather(_read(), _read())
        await renderer.release(owner_render)

    # the source is fetched/decoded once, yet every consumer got the full audio
    assert factory.call_count == 1
    # self-signed Home Assistant hosts are common, so the source is opened unverified
    assert factory.call_args.kwargs["verify_ssl"] is False
    assert all(len(chunks) == 3 for chunks in [sequential, *concurrent])
    assert renderer.active_renders == 0


@pytest.mark.asyncio
async def test_render_is_kept_alive_while_a_consumer_reads() -> None:
    """A render survives its owner releasing it as long as a consumer is still reading."""
    renderer = AnnouncementRenderer()
    controller = _controller(renderer)

    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_fake_ffmpeg_stream(2),
    ):
        owner_render = renderer.acquire(_announce_data())
        stream = controller.get_announcement_stream(_announce_data(), PCM_FORMAT)
        async with aclosing(stream):
            assert await anext(stream) == ONE_SECOND_CHUNK
            # the owner (play_announcement) is done, the consumer is not
            await renderer.release(owner_render)
            assert renderer.active_renders == 1
            assert await anext(stream) == ONE_SECOND_CHUNK

    assert renderer.active_renders == 0


@pytest.mark.asyncio
async def test_duration_is_exact_without_probing_the_source() -> None:
    """The rendered audio yields the exact announcement duration."""
    renderer = AnnouncementRenderer()
    controller = _controller(renderer)

    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_fake_ffmpeg_stream(4),
    ):
        render = renderer.acquire(_announce_data())
        assert await controller.get_announcement_duration(_announcement()) == 4
        assert render.duration == 4.0
        await renderer.release(render)

    # without an active render there is nothing to report
    assert await controller.get_announcement_duration(_announcement()) is None


@pytest.mark.asyncio
async def test_pre_announce_is_part_of_the_render() -> None:
    """The pre-announce chime is decoded into the same render as the announcement."""
    renderer = AnnouncementRenderer()
    controller = _controller(renderer)
    factory = MagicMock(side_effect=_fake_ffmpeg_stream(1))

    with patch("music_assistant.controllers.streams.announcements.get_ffmpeg_stream", factory):
        render = renderer.acquire(_announce_data(pre_announce=True))
        duration = await render.wait_finished()
        await renderer.release(render)

    # chime and announcement are decoded separately but land in one render
    assert factory.call_count == 2
    assert duration == 2.0
    # an announcement with a chime is a different render than the one without
    assert await controller.get_announcement_duration(_announcement()) is None


@pytest.mark.asyncio
async def test_render_is_cancelled_when_released() -> None:
    """Releasing the last reference tears the render (and its ffmpeg chain) down."""
    ffmpeg_stream_closed = asyncio.Event()

    def _endless_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        async def _stream() -> AsyncGenerator[bytes]:
            try:
                while True:
                    yield ONE_SECOND_CHUNK
                    await asyncio.sleep(0)
            finally:
                ffmpeg_stream_closed.set()

        return _stream()

    renderer = AnnouncementRenderer()
    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_endless_stream,
    ):
        render = renderer.acquire(_announce_data())
        await render.wait_ready()
        await renderer.release(render)

    await asyncio.wait_for(ffmpeg_stream_closed.wait(), timeout=1)
    assert renderer.active_renders == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_chime_alone_does_not_make_the_clip_ready() -> None:
    """Playback waits for announcement audio, not just the pre-announce chime."""
    tts_answered = asyncio.Event()

    def _fast_chime_slow_tts(*_args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        is_chime = "chime" in kwargs["audio_input"]

        async def _stream() -> AsyncGenerator[bytes]:
            if is_chime:
                yield ONE_SECOND_CHUNK
                return
            await tts_answered.wait()
            yield ONE_SECOND_CHUNK

        return _stream()

    renderer = AnnouncementRenderer()
    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_fast_chime_slow_tts,
    ):
        render = renderer.acquire(_announce_data(pre_announce=True))
        waiter = asyncio.ensure_future(render.wait_ready())
        await asyncio.sleep(0)
        # the chime is buffered, but a player started on it would run dry
        assert render.duration == 1.0
        assert not waiter.done()

        tts_answered.set()
        assert await asyncio.wait_for(waiter, timeout=1) is True
        assert render.duration == 2.0
        await renderer.release(render)


# the log tail get_ffmpeg_stream raises for a source that answers 404
FFMPEG_404_LOG_TAIL = (
    "\n[in#0 @ 0x1] Error opening input: Server returned 404 Not Found"
    "\nError opening input file <URL>"
    "\nError opening input files: Server returned 404 Not Found"
)


def _failing_ffmpeg_stream(failing_url: str) -> Any:
    """Return a get_ffmpeg_stream stand-in that fails on one url and yields a chunk for others."""

    def _factory(*_args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        fails = kwargs["audio_input"] == failing_url

        async def _stream() -> AsyncGenerator[bytes]:
            if fails:
                raise AudioError(FFMPEG_404_LOG_TAIL)
            yield ONE_SECOND_CHUNK

        return _stream()

    return _factory


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_announce", [False, True])
async def test_an_announcement_source_that_fails_leaves_no_audio_to_play(
    pre_announce: bool,
) -> None:
    """A failed announcement source is not ready to play, chime or not, and tells why."""
    renderer = AnnouncementRenderer()
    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_failing_ffmpeg_stream("http://test/announcement.mp3"),
    ):
        render = renderer.acquire(_announce_data(pre_announce=pre_announce))
        assert await render.wait_ready() is False
        # the chime was rendered all the same
        assert render.duration == (1.0 if pre_announce else 0.0)
        assert render.failure == (
            "http://test/announcement.mp3",
            "Error opening input files: Server returned 404 Not Found",
        )
        await renderer.release(render)


@pytest.mark.asyncio
async def test_a_chime_that_fails_is_named_as_the_failing_source() -> None:
    """A failed chime ends the render before the announcement, and is the source it names."""
    renderer = AnnouncementRenderer()
    factory = MagicMock(side_effect=_failing_ffmpeg_stream("http://test/chime.mp3"))
    with patch("music_assistant.controllers.streams.announcements.get_ffmpeg_stream", factory):
        render = renderer.acquire(_announce_data(pre_announce=True))
        assert await render.wait_ready() is False
        assert render.failure == (
            "http://test/chime.mp3",
            "Error opening input files: Server returned 404 Not Found",
        )
        await renderer.release(render)

    assert factory.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_reader_can_start_before_the_render_finished() -> None:
    """A reader that catches up with the render waits for the rest of the clip."""
    released = asyncio.Event()

    def _slow_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        async def _stream() -> AsyncGenerator[bytes]:
            yield ONE_SECOND_CHUNK
            await released.wait()
            yield ONE_SECOND_CHUNK

        return _stream()

    renderer = AnnouncementRenderer()
    controller = _controller(renderer)
    with patch(
        "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
        side_effect=_slow_stream,
    ):
        render = renderer.acquire(_announce_data())
        stream = controller.get_announcement_stream(_announce_data(), PCM_FORMAT)
        async with aclosing(stream):
            # the reader catches up with the render and has to wait for the rest
            assert await anext(stream) == ONE_SECOND_CHUNK
            reader = asyncio.ensure_future(anext(stream))
            await asyncio.sleep(0)
            assert not reader.done()
            released.set()
            assert await asyncio.wait_for(reader, timeout=1) == ONE_SECOND_CHUNK
        await renderer.release(render)

    assert renderer.active_renders == 0


@pytest.mark.parametrize(
    "output_format", [ANNOUNCEMENT_PCM_FORMAT, AudioFormat(content_type=ContentType.MP3)]
)
async def test_a_reader_that_leaves_closes_the_stream_it_read_from(
    output_format: AudioFormat,
) -> None:
    """A reader that stops closes the stream behind it at once, not at garbage collection."""
    closed: list[bool] = []

    def _recording_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        async def _stream() -> AsyncGenerator[bytes]:
            try:
                while True:
                    yield ONE_SECOND_CHUNK
            finally:
                closed.append(True)

        return _stream()

    render = AnnouncementRender("http://test/announcement.mp3", False, "http://test/chime.mp3")
    with (
        patch.object(render, "_read", side_effect=_recording_stream),
        patch(
            "music_assistant.controllers.streams.announcements.get_ffmpeg_stream",
            side_effect=_recording_stream,
        ),
    ):
        stream = render.get_stream(output_format)
        assert await anext(stream) == ONE_SECOND_CHUNK
        await stream.aclose()

    # PCM is read from the clip itself, any other format through the ffmpeg stream
    assert closed == [True]


def test_announcement_fixed_content_length_prefers_fetching_player() -> None:
    """The protocol that fetches the announcement tells whether it needs a content length."""
    controller = StreamsController.__new__(StreamsController)
    controller.mass = mass = MagicMock()
    fetcher = _protocol_requiring_content_length(False)
    rendering = _protocol_requiring_content_length(True)
    mass.players.get_protocol = MagicMock(side_effect={"fetcher": fetcher}.get)
    mass.players.get_player = MagicMock(side_effect={"player": _rendering_through(rendering)}.get)

    # a known fetcher (e.g. an audio protocol of the player) decides
    assert not controller._announcement_requires_content_length("player", _announce_data("fetcher"))

    # without a recorded fetcher, resolve against the protocol the player renders through
    assert controller._announcement_requires_content_length("player", _announce_data(None))

    # a dangling fetcher id falls back to the protocol the player renders through
    assert controller._announcement_requires_content_length("player", _announce_data("ghost"))

    # unknown player resolves to no fixed content length
    assert not controller._announcement_requires_content_length("unknown", _announce_data(None))


def _rendering_through(protocol: MagicMock) -> MagicMock:
    """Return a player double whose audio is rendered by the given protocol."""
    return MagicMock(resolve_output_protocol=MagicMock(return_value=protocol))


def _protocol_requiring_content_length(required: bool) -> MagicMock:
    """Return a protocol double that tells whether it needs a content length."""
    return MagicMock(requires_content_length=required)


ANNOUNCEMENT_AUDIO = b"announcement-audio"


def _fake_announcement_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
    async def _stream() -> AsyncGenerator[bytes]:
        yield ANNOUNCEMENT_AUDIO

    return _stream()


@pytest.fixture(name="render_mock")
def render_mock_fixture() -> Iterator[MagicMock]:
    """Replace the announcement render chain with a stub that yields a single chunk."""
    with patch.object(
        StreamsController, "get_announcement_stream", side_effect=_fake_announcement_stream
    ) as mocked:
        yield mocked


def _announcement_controller(fixed_content_length: bool) -> tuple[StreamsController, MagicMock]:
    """Build a controller serving one pending announcement for player 'player1'."""
    controller = StreamsController.__new__(StreamsController)
    controller.mass = mass = MagicMock()
    controller.logger = logging.getLogger("test.streams.announcement")
    controller.announcement_renderer = AnnouncementRenderer()
    controller.announcement_renderer._by_player = {"player1": _announce_data(None)}
    protocol = _protocol_requiring_content_length(fixed_content_length)
    protocol.display_name = "Player A"
    mass.players.get_output_protocol = MagicMock(
        side_effect=lambda pid: protocol if pid == "player1" else None
    )
    mass.players.get_player = MagicMock(
        side_effect=lambda pid: _rendering_through(protocol) if pid == "player1" else None
    )
    # no queue is registered for this player: announcements must be served regardless
    mass.player_queues.get = MagicMock(return_value=None)
    return controller, mass


def _mocked_request(method: str, player_id: str = "player1") -> web.Request:
    return make_mocked_request(
        method,
        f"/announcement/{player_id}.mp3",
        match_info={"player_id": player_id, "fmt": "mp3"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fixed_content_length", [True, False])
async def test_head_request_does_not_render_announcement(
    render_mock: MagicMock, fixed_content_length: bool
) -> None:
    """A HEAD probe answers with headers only, without running the render chain."""
    controller, _ = _announcement_controller(fixed_content_length)

    resp = await controller.serve_announcement_stream(_mocked_request("HEAD"))

    assert resp.status == 200
    assert resp.content_type == "audio/mpeg"
    render_mock.assert_not_called()


@pytest.mark.asyncio
async def test_get_request_renders_announcement_once(render_mock: MagicMock) -> None:
    """A GET with a fixed content length renders the announcement exactly once."""
    controller, _ = _announcement_controller(True)

    resp = await controller.serve_announcement_stream(_mocked_request("GET"))

    assert isinstance(resp, web.Response)
    assert resp.body == ANNOUNCEMENT_AUDIO
    render_mock.assert_called_once()


@pytest.mark.asyncio
async def test_announcement_served_to_player_without_queue(
    render_mock: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The stream resolves the player itself, so a player without a queue is still served."""
    controller, mass = _announcement_controller(False)

    with caplog.at_level(logging.DEBUG, logger="test.streams.announcement"):
        resp = await controller.serve_announcement_stream(_mocked_request("GET"))

    assert resp.status == 200
    mass.player_queues.get.assert_not_called()
    render_mock.assert_called_once()
    # the player is logged by name, not by its playback state
    assert "Player A" in caplog.text


@pytest.mark.asyncio
async def test_a_player_that_hangs_up_ends_the_announcement_stream(render_mock: MagicMock) -> None:
    """A player that drops the connection ends its stream without an error."""
    controller, _ = _announcement_controller(False)
    download = Download()
    request = make_mocked_request(
        "GET",
        "/announcement/player1.mp3",
        match_info={"player_id": "player1", "fmt": "mp3"},
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )
    download.hang_up()

    resp = await controller.serve_announcement_stream(request)

    assert resp.status == 200
    assert download.body == b""
    render_mock.assert_called_once()


@pytest.mark.asyncio
async def test_unknown_player_raises_not_found(render_mock: MagicMock) -> None:
    """An announcement request for an unknown player is rejected."""
    controller, _ = _announcement_controller(False)

    with pytest.raises(web.HTTPNotFound):
        await controller.serve_announcement_stream(_mocked_request("GET", player_id="ghost"))

    render_mock.assert_not_called()


@pytest.mark.asyncio
async def test_a_surround_player_is_announced_on_its_layout(render_mock: MagicMock) -> None:
    """
    A lossless announcement to a surround player is opened at that layout.

    Six channels are 5.1. Four, between stereo and 5.1, is the layout when the
    player offers quad and the setting asks for 5.1. MP3 stays stereo.
    """
    controller, mass = _announcement_controller(False)
    protocol = mass.players.get_output_protocol("player1")
    protocol.group_members = []
    protocol.protocol_id = "player1"
    protocol.playable_formats = [
        PlayableFormat(ContentType.FLAC, (44100,), (16,), channels=(2, 4, 6)),
        PlayableFormat(ContentType.WAV, (44100,), (16,), channels=(2, 4, 6)),
        PlayableFormat(ContentType.MP3, (44100,), (16,)),
    ]
    mass.config.get_protocol_value.return_value = "5.1"

    request = make_mocked_request(
        "GET",
        "/announcement/player1.flac",
        match_info={"player_id": "player1", "fmt": "flac"},
    )
    await controller.serve_announcement_stream(request)
    output_format = render_mock.call_args.args[1]
    assert output_format.channels == 6

    protocol.playable_formats = [
        PlayableFormat(ContentType.FLAC, (44100,), (16,), channels=(2, 4)),
    ]
    render_mock.reset_mock()
    await controller.serve_announcement_stream(request)
    assert render_mock.call_args.args[1].channels == 4

    protocol.playable_formats = [
        PlayableFormat(ContentType.MP3, (44100,), (16,), channels=(2, 6)),
    ]
    render_mock.reset_mock()
    mp3 = make_mocked_request(
        "GET",
        "/announcement/player1.mp3",
        match_info={"player_id": "player1", "fmt": "mp3"},
    )
    await controller.serve_announcement_stream(mp3)
    assert render_mock.call_args.args[1].channels == 2
