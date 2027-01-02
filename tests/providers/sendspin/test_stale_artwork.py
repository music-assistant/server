"""Tests that a Sendspin artwork channel never keeps an image of another item."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock, patch

import pytest
from aiosendspin.models.types import PlaybackStateType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.player import PlayerMedia
from PIL import Image

from music_assistant.providers.sendspin.player import SendspinPlayer

if TYPE_CHECKING:
    from music_assistant_models.queue_item import QueueItem


def _player(get_thumbnail: AsyncMock) -> SendspinPlayer:
    """
    Build a real (but un-__init__'d) SendspinPlayer with artwork sent before.

    :param get_thumbnail: Stands in for the image fetch of the metadata controller.
    """
    player = object.__new__(SendspinPlayer)
    player._metadata_generation = 0
    player._content_takeover_pending = False
    player._metadata_lock = asyncio.Lock()
    player._scheduled_artwork = None
    player.last_sent_artwork_url = "old-album"
    player.last_sent_artist_artwork_url = "old-artist"
    mass = Mock(create_task=Mock(side_effect=lambda coro, **_kwargs: coro.close()))
    mass.music.get_library_item_by_prov_id = AsyncMock(return_value=None)
    mass.metadata.get_image_url = Mock(return_value="new-artist")
    mass.metadata.get_thumbnail = get_thumbnail
    player.mass = mass
    return player


@pytest.fixture
def artwork_role() -> Iterator[Mock]:
    """Return the artwork role every test player publishes to."""
    role = Mock(set_album_artwork=AsyncMock(), set_artist_artwork=AsyncMock())
    with patch.object(
        SendspinPlayer, "_artwork_role", new_callable=PropertyMock, return_value=role
    ):
        yield role


def _track_item() -> QueueItem:
    artist = SimpleNamespace(item_id="artist", provider="test", image=object())
    return cast(
        "QueueItem",
        SimpleNamespace(media_item=SimpleNamespace(artists=[artist]), extra_attributes={}),
    )


@pytest.mark.parametrize("artist", [False, True])
async def test_failed_artwork_fetch_clears_the_channel(artwork_role: Mock, artist: bool) -> None:
    """An image of the new item that can't be loaded clears the channel, and is loaded again."""
    get_thumbnail = AsyncMock(side_effect=MediaNotFoundError("gone"))
    player = _player(get_thumbnail)

    async def send() -> None:
        with patch("music_assistant.providers.sendspin.player.is_track", return_value=True):
            if artist:
                await SendspinPlayer._send_artist_artwork(player, _track_item(), generation=0)
            else:
                media = PlayerMedia(uri="track", image_url="new-album")
                await SendspinPlayer._send_album_artwork(player, media, generation=0)

    await send()
    setter = artwork_role.set_artist_artwork if artist else artwork_role.set_album_artwork
    setter.assert_awaited_once_with(None)

    # the next push loads the image again, without sending a second clear
    await send()
    assert get_thumbnail.await_count == 2
    setter.assert_awaited_once()


async def test_media_without_a_queue_item_clears_the_artist_channel() -> None:
    """An external source, which has no queue item, clears the artist image of a queue track."""
    player = MagicMock()
    player.available = True
    player._content_takeover_pending = False
    player._metadata_generation = 0
    player._metadata_lock = asyncio.Lock()
    player._player_media = PlayerMedia(uri="spotify-connect", source_id="spotify_connect")
    player.last_sent_artist_artwork_url = "old-artist"
    player._artwork_role = Mock(set_artist_artwork=AsyncMock())
    player._metadata_publish_allowed = partial(SendspinPlayer._metadata_publish_allowed, player)
    player._publish_artwork = partial(SendspinPlayer._publish_artwork, player)
    player._send_artist_artwork = partial(SendspinPlayer._send_artist_artwork, player)
    player._send_album_artwork = AsyncMock()
    player._album_artist = AsyncMock(return_value=None)
    player._held_or_anchored.return_value = (MagicMock(), None, None)
    player._repeat_shuffle.return_value = (MagicMock(), False)
    player._send_beat_schedule = AsyncMock()

    await SendspinPlayer.send_current_media_metadata(player)

    player._artwork_role.set_artist_artwork.assert_awaited_once_with(None)


async def test_group_change_resends_the_current_artwork(artwork_role: Mock) -> None:
    """A player moved to a new group sends its image there, even when the URL is unchanged."""
    player = _player(AsyncMock(return_value=b"artist"))
    player.playback_session = Mock(cancel=AsyncMock())
    player._abort_pending_cast_start = Mock()  # type: ignore[method-assign]
    player._publish_source_controls = Mock()  # type: ignore[method-assign]
    player._schedule_membership_sync = Mock()  # type: ignore[method-assign]
    album_image = Image.new("RGB", (2, 2), "red")
    artist_image = Image.new("RGB", (2, 2), "blue")
    player._fetch_album_artwork = AsyncMock(return_value=album_image)  # type: ignore[method-assign]
    player._decode_artwork = AsyncMock(return_value=artist_image)  # type: ignore[method-assign]
    player.last_sent_artist_artwork_url = "new-artist"

    SendspinPlayer._on_group_changed(player, Mock(playback_state=PlaybackStateType.STOPPED))
    with patch("music_assistant.providers.sendspin.player.is_track", return_value=True):
        await SendspinPlayer._send_album_artwork(
            player, PlayerMedia(uri="track", image_url="old-album"), generation=0
        )
        await SendspinPlayer._send_artist_artwork(player, _track_item(), generation=0)

    artwork_role.set_album_artwork.assert_awaited_once_with(album_image)
    artwork_role.set_artist_artwork.assert_awaited_once_with(artist_image)


@pytest.mark.parametrize("artist", [False, True])
async def test_undecodable_artwork_clears_the_channel(artwork_role: Mock, artist: bool) -> None:
    """An image that Pillow refuses to decode while thumbnailing clears the channel."""
    player = _player(
        AsyncMock(side_effect=ValueError("Decompressed data too large for PngImagePlugin"))
    )

    with patch("music_assistant.providers.sendspin.player.is_track", return_value=True):
        if artist:
            await SendspinPlayer._send_artist_artwork(player, _track_item(), generation=0)
        else:
            media = PlayerMedia(uri="radio", image_url="new-album")
            await SendspinPlayer._send_album_artwork(player, media, generation=0)

    setter = artwork_role.set_artist_artwork if artist else artwork_role.set_album_artwork
    setter.assert_awaited_once_with(None)
