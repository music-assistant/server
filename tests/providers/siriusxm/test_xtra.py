"""Exercise Xtra playback through the loopback proxy."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from aiosxm.stream import SxmStream
from music_assistant_models.enums import MediaType

from music_assistant.providers.siriusxm.parsers import queue_item_id

from .conftest import XTRA_CHANNEL_ID, make_track

if TYPE_CHECKING:
    from unittest.mock import Mock

    from aiosxm import Track

    from music_assistant.providers.siriusxm.provider import SiriusXMProvider


async def test_xtra_playback_after_refill(provider: SiriusXMProvider, stub_client: Mock) -> None:
    """Refilling a dynamic playlist must not strand the previous batch's tracks."""
    stub_client.connect = AsyncMock()
    stub_client.is_entitled = AsyncMock(return_value=True)
    stream = stub_client.get_stream.return_value
    for track in stream.tracks:
        track.url = f"https://example.com/{track.id}.m3u8"
    second = stream.tracks[1]
    stream.iter_tracks = SxmStream.iter_tracks.__get__(stream)
    stream.get_track_playlist = AsyncMock(return_value="#EXTM3U\npart.aac\n")
    stream.get_track_key = AsyncMock(return_value=b"test-key")
    stream.get_track_segment = AsyncMock(return_value=b"test-segment")

    async def refill() -> list[Track]:
        batch = [make_track("t4"), make_track("t5"), make_track("t6")]
        stream.tracks = batch
        return batch

    stream.next_tracks = AsyncMock(side_effect=refill)
    with (
        patch.object(provider, "get_setup_value", return_value="test"),
        patch("music_assistant.providers.siriusxm.provider.SxmClient", return_value=stub_client),
    ):
        await provider.handle_async_init()
    try:
        station = queue_item_id("channel-xtra", XTRA_CHANNEL_ID)
        tracks = await provider.get_playlist_tracks(station)
        first = await provider.get_stream_details(tracks[0].item_id, MediaType.TRACK)
        async with ClientSession() as session:
            async with session.get(str(first.path)) as response:
                assert response.status == 200
            await provider.get_playlist_tracks(station)
            stream.next_tracks.assert_awaited_once()
            details = await provider.get_stream_details(tracks[1].item_id, MediaType.TRACK)
            url = str(details.path)
            async with session.get(url) as response:
                assert response.status == 200, await response.text()
            assert stream.get_track_playlist.call_args.args[0] is second
            assert stream.get_track_playlist.call_args.args[1] == "key"
            for resource in ("key", "part.aac"):
                async with session.get(url.rsplit("/", 1)[0] + "/" + resource) as response:
                    assert response.status == 200
            async with session.get(url.replace("/t2/", "/missing/")) as response:
                assert response.status == 404
            stream.get_track_key.assert_awaited_once_with(second)
            assert stream.get_track_segment.call_args.args[0] is second
            stream.next_tracks.assert_awaited_once()
    finally:
        await provider._server.close()
