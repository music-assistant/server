"""Test Tidal Streaming Manager."""

import asyncio
import base64
import hashlib
import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ContentType, SpatialFormat, StreamType
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted
from music_assistant_models.media_items import AudioFormat, Track

from music_assistant.providers.tidal.streaming import TidalStreamingManager

CDN_TOKEN = "secret-token"
SEGMENT_BODY = b"segment-data" * 1000

# A real Tidal manifest shape, with {cdn} standing in for the CDN base URL.
DASH_MANIFEST_TEMPLATE = (
    "<?xml version='1.0' encoding='UTF-8'?>"
    '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xsi:schemaLocation="urn:mpeg:dash:schema:mpd:2011 DASH-MPD.xsd" '
    'profiles="urn:mpeg:dash:profile:isoff-main:2011" type="static" '
    'minBufferTime="PT3.993S" mediaPresentationDuration="PT2M47S">'
    '<Period id="0"><AdaptationSet id="0" contentType="audio" mimeType="audio/mp4">'
    '<Representation id="FLAC,44100,16" codecs="flac" bandwidth="993569" '
    'audioSamplingRate="44100">'
    '<SegmentTemplate timescale="44100" '
    'initialization="{cdn}/mediatracks/ID/0.mp4?token=' + CDN_TOKEN + '" '
    'media="{cdn}/mediatracks/ID/$Number$.mp4?token=' + CDN_TOKEN + '" startNumber="1">'
    '<SegmentTimeline><S d="176128" r="40"/><S d="143452"/></SegmentTimeline>'
    "</SegmentTemplate></Representation></AdaptationSet></Period></MPD>"
)


def _make_task_capturer() -> tuple[list[asyncio.Future[Any]], Mock]:
    """Return (tasks, mock) that captures coroutines passed to mass.create_task."""
    tasks: list[asyncio.Future[Any]] = []

    # accept create_task's keyword-only options (task_id, abort_existing, ...) so the stub
    # keeps matching its signature
    def _schedule(coro: Any, *_args: Any, **_kwargs: Any) -> asyncio.Future[Any]:
        task: asyncio.Future[Any] = asyncio.ensure_future(coro)
        tasks.append(task)
        return task

    return tasks, Mock(side_effect=_schedule)


def _bts_manifest(**fields: Any) -> str:
    """Build a base64-encoded Tidal BTS manifest from the given fields."""
    return base64.b64encode(json.dumps(fields).encode()).decode()


def _dash_manifest(cdn: str = "https://sp-ad-fa.audio.tidal.com") -> str:
    """Build a base64-encoded Tidal DASH manifest whose segments live on `cdn`."""
    return base64.b64encode(DASH_MANIFEST_TEMPLATE.format(cdn=cdn).encode()).decode()


def _dash_request(path: str) -> Mock:
    """Return a request for `path` under a DASH route."""
    request = Mock(spec=web.Request)
    request.path = path
    return request


async def _register_dash_handler(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock, cdn: str
) -> tuple[Any, str]:
    """Run get_stream_details on a DASH track, return the route handler and the route dir."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(cdn),
        "audioQuality": "LOSSLESS",
    }
    register_mock = Mock()
    provider_mock.mass.streams.register_dynamic_route = register_mock
    provider_mock.mass.streams.base_url = "http://localhost:8097"
    await streaming_manager.get_stream_details("123")
    route_path, handler = register_mock.call_args[0][:2]
    return handler, route_path.removesuffix("/*")


@pytest.fixture
def provider_mock(provider_mock: Mock) -> Mock:
    """Return the shared provider mock with the streaming quality wired."""
    provider_mock.config.get_value.return_value = "HIGH"
    return provider_mock


@pytest.fixture
def streaming_manager(provider_mock: Mock) -> TidalStreamingManager:
    """Return a TidalStreamingManager instance."""
    return TidalStreamingManager(provider_mock)


@pytest.fixture
async def fake_cdn() -> AsyncGenerator[tuple[TestServer, list[str]]]:
    """
    Serve segments like Tidal's CDN and record each request path.

    The path's first part picks the behaviour: "ok", "cut-once" (first response cut
    mid-body), "drop" (connection dropped every time) or "forbidden" (HTTP 403).
    """
    requests: list[str] = []

    async def segment(request: web.Request) -> web.StreamResponse:
        requests.append(request.path)
        mode = request.match_info["mode"]
        if mode == "forbidden":
            return web.Response(status=403)
        if mode == "drop" or (mode == "cut-once" and len(requests) == 1):
            response = web.StreamResponse(headers={"Content-Length": str(len(SEGMENT_BODY))})
            await response.prepare(request)
            await response.write(SEGMENT_BODY[:100])
            assert request.transport is not None
            request.transport.close()
            return response
        return web.Response(body=SEGMENT_BODY)

    app = web.Application()
    app.router.add_get("/{mode}/mediatracks/ID/{name}", segment)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield server, requests
    await server.close()


@pytest.fixture
async def cdn_session(provider_mock: Mock) -> AsyncGenerator[ClientSession]:
    """Give the provider a real HTTP session, with the segment retry delay removed."""
    async with ClientSession() as session:
        provider_mock.mass.http_session = session
        with patch("music_assistant.providers.tidal.streaming._DASH_SEGMENT_RETRY_DELAY", 0):
            yield session


@pytest.fixture
def mock_track() -> Mock:
    """Return a mock track."""
    track = Mock(spec=Track)
    track.item_id = "123"
    track.duration = 180
    return track


async def test_get_stream_details_lossless(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with LOSSLESS quality."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/vnd.tidal.bts",
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.item_id == "123"
    assert stream_details.provider == "tidal_instance"
    assert stream_details.audio_format.content_type == ContentType.FLAC
    assert stream_details.audio_format.sample_rate == 44100
    assert stream_details.audio_format.bit_depth == 16
    assert stream_details.stream_type == StreamType.HTTP
    assert stream_details.path == "https://example.com/stream.flac"
    assert stream_details.can_seek is True

    provider_mock.get_track.assert_called_with("123")
    provider_mock.api.get.assert_called_with(
        "tracks/123/playbackinfopostpaywall",
        params={
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
            "audioquality": "HIGH",
            "immersiveaudio": "false",
        },
    )


async def test_get_stream_details_hires(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with HIRES_LOSSLESS quality."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "HIRES_LOSSLESS",
        "sampleRate": 96000,
        "bitDepth": 24,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.audio_format.content_type == ContentType.FLAC
    assert stream_details.audio_format.sample_rate == 96000
    assert stream_details.audio_format.bit_depth == 24


async def test_get_stream_details_with_bts_manifest(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with a BTS manifest carrying the stream URL."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/vnd.tidal.bts",
        "manifest": _bts_manifest(
            mimeType="audio/flac",
            codecs="flac",
            encryptionType="NONE",
            urls=["https://example.com/stream.flac"],
        ),
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.path == "https://example.com/stream.flac"
    assert stream_details.audio_format.content_type == ContentType.FLAC


async def test_get_stream_details_with_bts_manifest_codec(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details picks the format from the BTS manifest's codecs."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/vnd.tidal.bts",
        "manifest": _bts_manifest(
            mimeType="audio/mp4",
            codecs="mp4a.40.2",
            encryptionType="NONE",
            urls=["https://example.com/stream.m4a"],
        ),
        "audioQuality": "HIGH",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.path == "https://example.com/stream.m4a"
    assert stream_details.audio_format.content_type == ContentType.MP4A


async def test_get_stream_details_with_bts_manifest_no_urls_raises_error(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details raises when the BTS manifest carries no URLs."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/vnd.tidal.bts",
        "manifest": _bts_manifest(
            mimeType="audio/flac",
            codecs="flac",
            encryptionType="NONE",
            urls=[],
        ),
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    with pytest.raises(MediaNotFoundError, match="No stream URL found"):
        await streaming_manager.get_stream_details("123")


async def test_get_stream_details_with_dash_manifest(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with DASH manifest served via HTTP route."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(),
        "audioQuality": "HIGH",
        "sampleRate": 44100,
        "bitDepth": 16,
    }
    # Mock the stream server's dynamic route registration
    provider_mock.mass.streams.register_dynamic_route = Mock(return_value=lambda: None)
    provider_mock.mass.streams.base_url = "http://localhost:8097"

    stream_details = await streaming_manager.get_stream_details("123")
    manifest_hash = hashlib.md5(
        base64.b64decode(_dash_manifest()), usedforsecurity=False
    ).hexdigest()

    assert isinstance(stream_details.path, str)
    assert stream_details.path.startswith("http://localhost:8097/tidal-dash/")
    assert stream_details.path.endswith("/manifest.mpd")
    assert "base64" not in stream_details.path
    # Verify the route was registered
    provider_mock.mass.streams.register_dynamic_route.assert_called_once()
    # Verify cleanup was scheduled with duration-based TTL (180s track + 660s buffer = 840s)
    provider_mock.mass.call_later.assert_called_with(
        840,
        streaming_manager._remove_dash_route,
        f"/tidal-dash/{manifest_hash}/*",
        task_id=f"tidal-dash-cleanup-{manifest_hash}",
    )


async def test_dash_route_of_a_short_track_outlives_its_stream_details(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test a short track still has its DASH route for as long as its details are reused."""
    mock_track.duration = 170
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(),
        "audioQuality": "LOSSLESS",
    }
    provider_mock.mass.streams.base_url = "http://localhost:8097"

    stream_details = await streaming_manager.get_stream_details("123")

    route_lifetime = provider_mock.mass.call_later.call_args.args[0]
    assert route_lifetime > stream_details.expiration


async def test_get_stream_details_with_dash_manifest_handler(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test the DASH manifest handler returns correct body and content type."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(),
        "audioQuality": "HIGH",
        "sampleRate": 44100,
        "bitDepth": 16,
    }
    # Capture the registered handler
    register_mock = Mock()
    provider_mock.mass.streams.register_dynamic_route = register_mock
    provider_mock.mass.streams.base_url = "http://localhost:8097"

    await streaming_manager.get_stream_details("123")

    # Extract the handler that was registered as second argument
    route_path, handler = register_mock.call_args[0][:2]
    response = await handler(_dash_request(route_path.replace("*", "manifest.mpd")))

    assert response.body.startswith(b"<?xml")
    assert response.content_type == "application/dash+xml"
    # Verify Cache-Control header is set to prevent proxy caching
    assert response.headers.get("Cache-Control") == "no-cache"


async def test_get_stream_details_with_dash_manifest_duplicate_registration(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test cleanup is still scheduled when reusing an already-registered route."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(),
        "audioQuality": "HIGH",
        "sampleRate": 44100,
        "bitDepth": 16,
    }
    # First call succeeds, second raises RuntimeError (duplicate route)
    provider_mock.mass.streams.register_dynamic_route = Mock(
        side_effect=[None, RuntimeError("duplicate")]
    )
    provider_mock.mass.streams.base_url = "http://localhost:8097"
    # call_later must count calls
    call_later_mock = Mock()
    provider_mock.mass.call_later = call_later_mock

    # Call get_stream_details twice (same track → same manifest hash)
    await streaming_manager.get_stream_details("123")
    await streaming_manager.get_stream_details("123")

    # route registration was attempted twice
    assert provider_mock.mass.streams.register_dynamic_route.call_count == 2
    # cleanup was scheduled both times (not skipped on duplicate)
    assert call_later_mock.call_count == 2


async def test_dash_manifest_points_segments_at_ma_route(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test the served manifest fetches its segments through MA instead of the CDN."""
    handler, route_dir = await _register_dash_handler(
        streaming_manager, provider_mock, mock_track, "https://sp-ad-fa.audio.tidal.com"
    )

    response = await handler(_dash_request(f"{route_dir}/manifest.mpd"))
    manifest = response.body.decode()

    assert "tidal.com" not in manifest
    assert CDN_TOKEN not in manifest
    route_url = f"http://localhost:8097{route_dir}"
    assert f'initialization="{route_url}/init.mp4"' in manifest
    assert f'media="{route_url}/$Number$.mp4"' in manifest
    assert '<S d="176128" r="40"/>' in manifest
    assert "ns0:" not in manifest


async def test_dash_manifest_keeps_its_namespace_when_another_default_is_registered(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the served manifest is unchanged by XML namespace prefixes registered elsewhere."""
    # a copy of the registry, so the registration below ends with this test
    monkeypatch.setattr(ET, "_namespace_map", dict(ET._namespace_map))  # type: ignore[attr-defined]
    # soco registers DIDL-Lite as the default XML namespace when it is imported
    ET.register_namespace("", "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/")
    handler, route_dir = await _register_dash_handler(
        streaming_manager, provider_mock, mock_track, "https://sp-ad-fa.audio.tidal.com"
    )

    response = await handler(_dash_request(f"{route_dir}/manifest.mpd"))
    manifest = response.body.decode()

    assert '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"' in manifest
    assert "ns0:" not in manifest


@pytest.mark.usefixtures("cdn_session")
async def test_dash_segment_cut_mid_body_is_retried(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    fake_cdn: tuple[TestServer, list[str]],
) -> None:
    """Test a segment whose first CDN response is cut mid-body is served whole on retry."""
    server, requests = fake_cdn
    handler, route_dir = await _register_dash_handler(
        streaming_manager, provider_mock, mock_track, str(server.make_url("/cut-once"))
    )

    response = await handler(_dash_request(f"{route_dir}/7.mp4"))

    assert response.status == 200
    assert response.body == SEGMENT_BODY
    assert response.content_type == "audio/mp4"
    assert requests == ["/cut-once/mediatracks/ID/7.mp4"] * 2


@pytest.mark.usefixtures("cdn_session")
async def test_dash_segment_gives_up_after_three_attempts(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    fake_cdn: tuple[TestServer, list[str]],
) -> None:
    """Test a segment that keeps failing returns 502 and logs one warning without the token."""
    server, requests = fake_cdn
    handler, route_dir = await _register_dash_handler(
        streaming_manager, provider_mock, mock_track, str(server.make_url("/drop"))
    )

    response = await handler(_dash_request(f"{route_dir}/init.mp4"))

    assert response.status == 502
    assert requests == ["/drop/mediatracks/ID/0.mp4"] * 3
    provider_mock.logger.warning.assert_called_once()
    warning = provider_mock.logger.warning.call_args[0]
    message = warning[0] % warning[1:]
    assert "123" in message
    assert "init.mp4" in message
    assert CDN_TOKEN not in message


@pytest.mark.usefixtures("cdn_session")
async def test_dash_segment_refused_by_cdn_is_not_retried(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    fake_cdn: tuple[TestServer, list[str]],
) -> None:
    """Test an HTTP 403 from the CDN is returned as 502 without asking again."""
    server, requests = fake_cdn
    handler, route_dir = await _register_dash_handler(
        streaming_manager, provider_mock, mock_track, str(server.make_url("/forbidden"))
    )

    response = await handler(_dash_request(f"{route_dir}/3.mp4"))

    assert response.status == 502
    assert requests == ["/forbidden/mediatracks/ID/3.mp4"]
    warning = provider_mock.logger.warning.call_args[0]
    assert CDN_TOKEN not in warning[0] % warning[1:]


async def test_get_stream_details_with_replaygain(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with ReplayGain values (track and album)."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
        "trackReplayGain": -3.0,
        "albumReplayGain": -1.5,
    }

    tasks, task_mock = _make_task_capturer()
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()
    provider_mock.mass.create_task = task_mock

    stream_details = await streaming_manager.get_stream_details("123")
    await asyncio.gather(*tasks)

    assert stream_details.loudness == -15.0
    assert stream_details.loudness_album == -16.5

    provider_mock.mass.streams.audio_analysis.set_track_loudness.assert_awaited_once_with(
        item_id="123",
        provider_instance_id_or_domain="tidal_instance",
        loudness=-15.0,
        loudness_album=-16.5,
    )


async def test_get_stream_details_with_replaygain_track_only(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with ReplayGain values (track only)."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
        "trackReplayGain": -3.0,
    }

    tasks, task_mock = _make_task_capturer()
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()
    provider_mock.mass.create_task = task_mock

    stream_details = await streaming_manager.get_stream_details("123")
    await asyncio.gather(*tasks)

    assert stream_details.loudness == -15.0
    assert stream_details.loudness_album is None

    provider_mock.mass.streams.audio_analysis.set_track_loudness.assert_awaited_once_with(
        item_id="123",
        provider_instance_id_or_domain="tidal_instance",
        loudness=-15.0,
        loudness_album=None,
    )


async def test_get_stream_details_without_replaygain(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test that get_stream_details without ReplayGain values does not run set_track_loudness."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    tasks, task_mock = _make_task_capturer()
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()
    provider_mock.mass.create_task = task_mock

    stream_details = await streaming_manager.get_stream_details("123")
    await asyncio.gather(*tasks)

    assert stream_details.loudness is None
    assert stream_details.loudness_album is None

    provider_mock.mass.streams.audio_analysis.set_track_loudness.assert_not_awaited()


async def test_remove_dash_route(
    streaming_manager: TidalStreamingManager, provider_mock: Mock
) -> None:
    """Test _remove_dash_route calls unregister on the stream server."""
    unregister_mock = Mock()
    provider_mock.mass.streams.unregister_dynamic_route = unregister_mock

    streaming_manager._remove_dash_route("/tidal-dash/abc123")

    unregister_mock.assert_called_once_with("/tidal-dash/abc123", method="GET")


async def test_remove_dash_route_handles_runtime_error(
    streaming_manager: TidalStreamingManager, provider_mock: Mock
) -> None:
    """Test _remove_dash_route silently swallows RuntimeError."""
    provider_mock.mass.streams.unregister_dynamic_route = Mock(
        side_effect=RuntimeError("not found")
    )

    # Should not raise
    streaming_manager._remove_dash_route("/tidal-dash/abc123")


async def test_get_stream_details_with_codec(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details with codec specified."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.aac"],
        "audioQuality": "HIGH",
        "codec": "AAC",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.audio_format.content_type == ContentType.AAC


async def test_get_stream_details_defaults_to_mp4(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details defaults to MP4 when no quality/codec."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.m4a"],
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    assert stream_details.audio_format.content_type == ContentType.MP4


async def test_get_stream_details_no_urls_raises_error(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test get_stream_details raises error when no URLs."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = {
        "audioQuality": "HIGH",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    with pytest.raises(MediaNotFoundError, match="No stream URL found"):
        await streaming_manager.get_stream_details("123")


async def test_get_stream_details_track_not_found_no_isrc(
    streaming_manager: TidalStreamingManager, provider_mock: Mock
) -> None:
    """Test get_stream_details when track not found and resolver can't resolve it."""
    provider_mock.get_track.side_effect = MediaNotFoundError("Track not found")
    provider_mock.resolve_live_track_id.return_value = None

    with pytest.raises(MediaNotFoundError, match="Track 123 not found"):
        await streaming_manager.get_stream_details("123")

    provider_mock.resolve_live_track_id.assert_called_with("123")


async def test_get_stream_details_with_isrc_fallback(
    streaming_manager: TidalStreamingManager, provider_mock: Mock
) -> None:
    """Test get_stream_details uses the resolver fallback when direct lookup fails."""
    # The live track carries a DIFFERENT id, so the assertions below can tell the
    # resolved track from the requested (dead) one.
    live_track = Mock(spec=Track)
    live_track.item_id = "456"
    live_track.duration = 180
    provider_mock.get_track.side_effect = [
        MediaNotFoundError("Track not found"),  # First call
        live_track,  # Second call: fetch the resolved live track
    ]
    provider_mock.resolve_live_track_id.return_value = "456"

    provider_mock.api.get.return_value = {
        "urls": ["https://example.com/stream.flac"],
        "audioQuality": "LOSSLESS",
        "sampleRate": 44100,
        "bitDepth": 16,
    }

    stream_details = await streaming_manager.get_stream_details("123")

    provider_mock.resolve_live_track_id.assert_called_with("123")
    provider_mock.get_track.assert_called_with("456")
    assert stream_details.item_id == "456"
    assert provider_mock.api.get.call_args[0][0] == "tracks/456/playbackinfopostpaywall"
    assert stream_details.path == "https://example.com/stream.flac"


async def test_get_stream_details_heals_on_playback_info_404(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """
    Test a cached track whose id churned is healed when the playback info 404s.

    The track lookup is cached for days, so a churned id passes the lookup and the
    404 first surfaces on the playbackinfo request; that must trigger the resolver
    and one retry with the live id instead of failing playback.
    """
    live_track = Mock(spec=Track)
    live_track.item_id = "456"
    live_track.duration = 180
    provider_mock.get_track.side_effect = [mock_track, live_track]
    provider_mock.resolve_live_track_id.return_value = "456"
    provider_mock.api.get.side_effect = [
        MediaNotFoundError("Track not found"),  # playback info for the dead cached id
        {
            "urls": ["https://example.com/stream.flac"],
            "audioQuality": "LOSSLESS",
            "sampleRate": 44100,
            "bitDepth": 16,
        },
    ]

    stream_details = await streaming_manager.get_stream_details("123")

    provider_mock.resolve_live_track_id.assert_called_once_with("123")
    assert provider_mock.api.get.call_count == 2
    assert provider_mock.api.get.call_args_list[1][0][0] == "tracks/456/playbackinfopostpaywall"
    assert stream_details.path == "https://example.com/stream.flac"


async def test_get_stream_details_playback_info_404_unresolvable(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Test an unresolvable playback-info 404 propagates instead of retrying blindly."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.resolve_live_track_id.return_value = None
    provider_mock.api.get.side_effect = MediaNotFoundError("Track not found")

    with pytest.raises(MediaNotFoundError):
        await streaming_manager.get_stream_details("123")

    assert provider_mock.api.get.call_count == 1


def _atmos_playback_info() -> dict[str, Any]:
    """Return what Tidal answers for an Atmos edition when immersive audio is asked for."""
    return {
        "trackId": 123,
        "assetPresentation": "FULL",
        "audioMode": "DOLBY_ATMOS",
        "audioQuality": "LOW",
        "manifestMimeType": "application/vnd.tidal.bts",
        "manifest": _bts_manifest(
            mimeType="audio/mp4",
            codecs="eac3",
            encryptionType="NONE",
            urls=["https://example.com/atmos.mp4"],
        ),
        "albumReplayGain": 0,
        "bitDepth": None,
        "sampleRate": None,
    }


def _stereo_playback_info(track_id: int) -> dict[str, Any]:
    """Return what Tidal answers when it streams a track in lossless stereo."""
    return {
        "trackId": track_id,
        "assetPresentation": "FULL",
        "audioMode": "STEREO",
        "audioQuality": "HI_RES_LOSSLESS",
        "manifestMimeType": "application/dash+xml",
        "manifest": _dash_manifest(),
        "trackReplayGain": -8.5,
        "albumReplayGain": -8.0,
        "bitDepth": 24,
        "sampleRate": 44100,
    }


@pytest.mark.parametrize(
    "gain", [{}, {"trackReplayGain": -3.0}], ids=["album gain only", "with a track gain"]
)
async def test_stream_of_an_atmos_edition(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    gain: dict[str, float],
) -> None:
    """With Dolby Atmos on, an Atmos edition streams in surround sound, without a loudness."""
    provider_mock.dolby_atmos_enabled = True
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = _atmos_playback_info() | gain
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()

    stream_details = await streaming_manager.get_stream_details("123")

    assert provider_mock.api.get.await_count == 1
    assert provider_mock.api.get.call_args.args == ("tracks/123/playbackinfopostpaywall",)
    assert provider_mock.api.get.call_args.kwargs["params"]["immersiveaudio"] == "true"
    assert stream_details.path == "https://example.com/atmos.mp4"
    assert stream_details.audio_format == AudioFormat(
        content_type=ContentType.EAC3, sample_rate=48000, bit_depth=16, channels=6
    )
    assert stream_details.audio_format.bit_rate == 768
    assert stream_details.audio_format.spatial_format == SpatialFormat.DOLBY_ATMOS
    assert stream_details.item_id == "123"
    assert (stream_details.loudness, stream_details.loudness_album) == (None, None)
    provider_mock.mass.streams.audio_analysis.set_track_loudness.assert_not_called()
    provider_mock.play_reporting.register_stream.assert_called_once_with(
        item_id="123", quality="LOW", asset_presentation="FULL", audio_mode="DOLBY_ATMOS"
    )


@pytest.mark.parametrize(
    ("enabled", "answered_track_id"),
    [
        pytest.param(False, 123, id="Dolby Atmos off"),
        pytest.param(False, 456, id="an Atmos edition with Dolby Atmos off"),
        pytest.param(True, 123, id="Dolby Atmos on"),
    ],
)
async def test_stereo_stream(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    enabled: bool,
    answered_track_id: int,
) -> None:
    """
    A stereo answer is played in lossless stereo, whatever the Dolby Atmos setting is.

    The stream and its gain are of the track Tidal answered: for an Atmos edition that is its
    stereo version, so nothing of the audio is kept under the edition's id.
    """
    provider_mock.dolby_atmos_enabled = enabled
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.return_value = _stereo_playback_info(answered_track_id)
    provider_mock.mass.streams.base_url = "http://localhost:8097"
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()

    stream_details = await streaming_manager.get_stream_details("123")

    assert provider_mock.api.get.await_count == 1
    immersive = provider_mock.api.get.call_args.kwargs["params"]["immersiveaudio"]
    assert immersive == ("true" if enabled else "false")
    assert stream_details.audio_format == AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=24, channels=2
    )
    assert stream_details.audio_format.spatial_format is None
    assert stream_details.item_id == str(answered_track_id)
    assert (stream_details.loudness, stream_details.loudness_album) == (-9.5, -10.0)
    provider_mock.mass.streams.audio_analysis.set_track_loudness.assert_called_once_with(
        item_id=str(answered_track_id),
        provider_instance_id_or_domain="tidal_instance",
        loudness=-9.5,
        loudness_album=-10.0,
    )
    # the play is reported for the track that was asked for
    provider_mock.play_reporting.register_stream.assert_called_once_with(
        item_id="123",
        quality="HI_RES_LOSSLESS",
        asset_presentation="FULL",
        audio_mode="STEREO",
    )


async def test_refused_atmos_stream_plays_in_stereo(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """With Dolby Atmos on, an edition whose Atmos stream Tidal refuses plays in stereo."""
    provider_mock.dolby_atmos_enabled = True
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.side_effect = [RetriesExhausted("API error"), _stereo_playback_info(456)]
    provider_mock.mass.streams.base_url = "http://localhost:8097"
    provider_mock.mass.streams.audio_analysis.set_track_loudness = AsyncMock()

    stream_details = await streaming_manager.get_stream_details("123")

    atmos_request, stereo_request = provider_mock.api.get.call_args_list
    assert atmos_request.args == stereo_request.args == ("tracks/123/playbackinfopostpaywall",)
    assert atmos_request.kwargs["params"]["immersiveaudio"] == "true"
    assert atmos_request.kwargs["retry_api_error"] is False
    # the stereo request is retried as any other
    assert stereo_request.kwargs == {
        "params": atmos_request.kwargs["params"] | {"immersiveaudio": "false"}
    }
    assert stream_details.audio_format == AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=24, channels=2
    )
    assert stream_details.item_id == "456"
    assert (stream_details.loudness, stream_details.loudness_album) == (-9.5, -10.0)
    set_track_loudness = provider_mock.mass.streams.audio_analysis.set_track_loudness
    assert set_track_loudness.call_args.kwargs["item_id"] == "456"


async def test_atmos_edition_played_in_stereo_and_then_in_atmos(
    streaming_manager: TidalStreamingManager, provider_mock: Mock, mock_track: Mock
) -> None:
    """Playing an Atmos edition in stereo leaves nothing under the id its Atmos stream uses."""
    provider_mock.get_track.return_value = mock_track
    provider_mock.mass.streams.base_url = "http://localhost:8097"
    set_track_loudness = AsyncMock()
    provider_mock.mass.streams.audio_analysis.set_track_loudness = set_track_loudness

    provider_mock.api.get.return_value = _stereo_playback_info(456)
    stereo = await streaming_manager.get_stream_details("123")
    provider_mock.dolby_atmos_enabled = True
    provider_mock.api.get.return_value = _atmos_playback_info()
    atmos = await streaming_manager.get_stream_details("123")

    # what the server measures or keeps of a stream goes under the item id of its details
    assert (stereo.item_id, atmos.item_id) == ("456", "123")
    assert [call.kwargs["item_id"] for call in set_track_loudness.call_args_list] == ["456"]
    assert (atmos.loudness, atmos.loudness_album) == (None, None)
    registered = provider_mock.play_reporting.register_stream.call_args_list
    assert [(call.kwargs["item_id"], call.kwargs["audio_mode"]) for call in registered] == [
        ("123", "STEREO"),
        ("123", "DOLBY_ATMOS"),
    ]


@pytest.mark.parametrize(("enabled", "requests"), [(False, 1), (True, 2)], ids=["off", "on"])
async def test_stream_request_that_keeps_failing(
    streaming_manager: TidalStreamingManager,
    provider_mock: Mock,
    mock_track: Mock,
    enabled: bool,
    requests: int,
) -> None:
    """A stream request that fails raises, with Dolby Atmos on after the stereo request failed."""
    provider_mock.dolby_atmos_enabled = enabled
    provider_mock.get_track.return_value = mock_track
    provider_mock.api.get.side_effect = RetriesExhausted("API error")

    with pytest.raises(RetriesExhausted):
        await streaming_manager.get_stream_details("123")

    assert provider_mock.api.get.await_count == requests
