"""Tests for handing local E-AC-3 (Dolby Atmos) files to a Sonos home theater speaker untouched."""

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiosonos.api.models import SonosCapability
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.sonos import passthrough as passthrough_module
from music_assistant.providers.sonos.const import CONF_EAC3_PASSTHROUGH
from music_assistant.providers.sonos.passthrough import PASSTHROUGH_ROUTE, SonosPassthrough
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos.provider import SonosPlayerProvider
from tests.providers.sonos.test_cloud_queue import QUEUE_ID, _make_cloud_queue, _make_player

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

BASE_URL = "http://ma:8097"
FILE_URL = f"{BASE_URL}{PASSTHROUGH_ROUTE}/sonos_player/{QUEUE_ID}/0/track0.m4a"
FILE_BYTES = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 4


def _make_speaker(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    audio_codec: str = "eac3",
    enabled: bool = True,
    home_theater: bool = True,
    provider_domain: str = "filesystem_local",
) -> tuple[SonosPlayer, SonosPassthrough, QueueItem]:
    """
    Create a speaker with one local track in its queue, and the passthrough of its provider.

    :param path: The local file the track plays from.
    :param monkeypatch: The fixture that sets the codec ffprobe finds in the file.
    :param audio_codec: The codec of the first audio stream of the file.
    :param enabled: Whether the untouched-file option is switched on for the speaker.
    :param home_theater: Whether the speaker is a home theater speaker.
    :param provider_domain: The provider the track comes from.
    """
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id="track0", name="Track", duration=180)
    mapping = MagicMock(
        provider_domain=provider_domain, provider_instance="local", item_id="track.m4a"
    )
    queue_item.media_item = cast(
        "Any",
        MagicMock(media_type=MediaType.TRACK, uri="library://track/1", provider_mappings=[mapping]),
    )
    player, _ = _make_player([queue_item])
    player.discovery_info = cast(
        "Any",
        {"device": {"capabilities": [SonosCapability.HT_PLAYBACK] if home_theater else []}},
    )
    mass = cast("MagicMock", player.mass)
    mass.config.get_protocol_value = MagicMock(
        side_effect=lambda _protocol_id, key, default=None: (
            enabled if key == CONF_EAC3_PASSTHROUGH else default
        )
    )
    mass.streams.base_url = BASE_URL
    local_disk = MagicMock(spec=MusicProvider)
    local_disk.get_stream_details = AsyncMock(
        return_value=StreamDetails(
            provider="local",
            item_id="track.m4a",
            audio_format=AudioFormat(content_type=ContentType.M4A),
            stream_type=StreamType.LOCAL_FILE,
            path=str(path),
        )
    )
    mass.get_provider = MagicMock(return_value=local_disk)
    provider = SonosPlayerProvider.__new__(SonosPlayerProvider)
    provider.mass = mass
    provider.logger = logging.getLogger("test.sonos.passthrough")
    cast("Any", provider).get_protocol = lambda protocol_id: (
        player if protocol_id == player.protocol_id else None
    )
    provider.passthrough = SonosPassthrough(provider)
    player._provider = provider
    # cover art comes first in many files: the codec is the one of the first audio stream
    tags = MagicMock(
        raw={
            "streams": [
                {"codec_type": "video", "codec_name": "mjpeg"},
                {"codec_type": "audio", "codec_name": audio_codec},
            ]
        }
    )
    monkeypatch.setattr(passthrough_module, "async_parse_tags", AsyncMock(return_value=tags))
    return player, provider.passthrough, queue_item


@pytest.fixture
def m4a_file(tmp_path: Path) -> Path:
    """Return a local M4A file to serve."""
    path = tmp_path / "track.m4a"
    path.write_bytes(FILE_BYTES)
    return path


async def _client(passthrough: SonosPassthrough, aiohttp_client: Any) -> TestClient[Any, Any]:
    """Return a client of a server that only has the passthrough route."""
    app = web.Application()
    app.router.add_route("*", f"{PASSTHROUGH_ROUTE}/{{tail:.*}}", passthrough.handle_request)
    return cast("TestClient[Any, Any]", await aiohttp_client(app))


async def test_a_local_eac3_track_goes_to_the_speaker_untouched(
    m4a_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the speaker is pointed at the file itself, by queue position and item id."""
    player, passthrough, queue_item = _make_speaker(m4a_file, monkeypatch)

    assert await passthrough.passthrough_url(player, queue_item, 0) == FILE_URL


@pytest.mark.parametrize(
    ("file_name", "settings"),
    [
        ("track.m4a", {"enabled": False}),
        ("track.m4a", {"home_theater": False}),
        ("track.m4a", {"audio_codec": "aac"}),
        ("track.ec3", {}),
        ("track.m4a", {"provider_domain": "tidal"}),
    ],
    ids=["option off", "no home theater", "aac", "raw e-ac-3", "not a local file"],
)
async def test_any_other_track_plays_the_regular_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_name: str, settings: dict[str, Any]
) -> None:
    """Test only a local E-AC-3 track in an MP4 file, on a home theater speaker that opted in."""
    path = tmp_path / file_name
    path.write_bytes(FILE_BYTES)
    player, passthrough, queue_item = _make_speaker(path, monkeypatch, **settings)

    assert await passthrough.passthrough_url(player, queue_item, 0) is None


async def test_the_cloud_queue_lists_the_file_as_mp4_that_can_seek(
    m4a_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the speaker gets the file's own container type and may seek in it."""
    player, _, _ = _make_speaker(m4a_file, monkeypatch)
    request = MagicMock()
    request.query = {"itemId": "track0@0"}

    response = await _make_cloud_queue()._handle_sonos_queue_itemwindow(player, request)

    item = json.loads(response.text or "{}")["items"][0]
    assert item["track"]["mediaUrl"] == FILE_URL
    assert item["track"]["contentType"] == "audio/mp4"
    assert item["policies"] == {"canSeek": True}


async def test_the_speaker_reads_the_file_by_byte_ranges(
    m4a_file: Path, monkeypatch: pytest.MonkeyPatch, aiohttp_client: Any
) -> None:
    """Test the file goes out unchanged, whole or in the part the speaker asks for."""
    _, passthrough, _ = _make_speaker(m4a_file, monkeypatch)
    client = await _client(passthrough, aiohttp_client)
    path = f"{PASSTHROUGH_ROUTE}/sonos_player/{QUEUE_ID}/0/track0.m4a"

    whole = await client.get(path)
    part = await client.get(path, headers={"Range": "bytes=4-11"})

    assert whole.status == 200
    assert whole.headers["Content-Type"] == "audio/mp4"
    assert await whole.read() == FILE_BYTES
    assert part.status == 206
    assert part.headers["Content-Range"] == f"bytes 4-11/{len(FILE_BYTES)}"
    assert await part.read() == b"ftypmp42"


@pytest.mark.parametrize(
    "path",
    [
        f"{PASSTHROUGH_ROUTE}/sonos_player/{QUEUE_ID}/0/other_item.m4a",
        f"{PASSTHROUGH_ROUTE}/sonos_player/{QUEUE_ID}/1/track0.m4a",
        f"{PASSTHROUGH_ROUTE}/unknown_player/{QUEUE_ID}/0/track0.m4a",
        f"{PASSTHROUGH_ROUTE}/sonos_player/{QUEUE_ID}/track0.m4a",
    ],
    ids=["other item at position", "position out of range", "unknown speaker", "no position"],
)
async def test_only_the_file_of_a_queued_track_is_served(
    m4a_file: Path, monkeypatch: pytest.MonkeyPatch, aiohttp_client: Any, path: str
) -> None:
    """Test a URL that names no track of the speaker's queue gets nothing."""
    _, passthrough, _ = _make_speaker(m4a_file, monkeypatch)
    client = await _client(passthrough, aiohttp_client)

    assert (await client.get(path)).status == 404


@pytest.mark.parametrize(
    ("audio_codec", "start_position", "seek_position_left"),
    [("eac3", 92000, 0), ("aac", None, 92)],
    ids=["untouched file", "regular track"],
)
async def test_a_track_loaded_at_a_position_starts_there(
    m4a_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    audio_codec: str,
    start_position: int | None,
    seek_position_left: int,
) -> None:
    """Test an untouched file starts at the seek position, and a regular track keeps its seek."""
    player, passthrough, queue_item = _make_speaker(m4a_file, monkeypatch, audio_codec=audio_codec)
    queue_item.streamdetails = StreamDetails(
        provider="local",
        item_id="track.m4a",
        audio_format=AudioFormat(content_type=ContentType.M4A),
        seek_position=92,
    )

    assert await passthrough.take_start_position(player, queue_item) == start_position
    assert queue_item.streamdetails.seek_position == seek_position_left
