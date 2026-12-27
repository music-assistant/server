"""Tests that Sendspin clients get nothing of a hidden queue item until it is shown again."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ImageType, MediaType
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.player import PlayerMedia
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import ATTR_SHOWN_AS
from music_assistant.providers.sendspin.player import SendspinPlayer


def _mapping(item_id: str) -> set[ProviderMapping]:
    """Return the provider mappings of an item of the test provider."""
    return {ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")}


@pytest.fixture
def queue_item() -> QueueItem:
    """Return a hidden queue item that holds a track of an album by an artist with an image."""
    artist = Artist(item_id="a1", provider="test", name="Band", provider_mappings=_mapping("a1"))
    artist.metadata.images = UniqueList(
        [MediaItemImage(type=ImageType.THUMB, path="band.jpg", provider="test")]
    )
    album = Album(
        item_id="b1",
        provider="test",
        name="Record",
        year=1999,
        artists=UniqueList([artist]),
        provider_mappings=_mapping("b1"),
    )
    track = Track(
        item_id="t1",
        provider="test",
        name="Song",
        duration=200,
        track_number=7,
        artists=UniqueList([artist]),
        album=album,
        provider_mappings=_mapping("t1"),
    )
    item = QueueItem.from_media_item("queue-1", track)
    item.extra_attributes[ATTR_SHOWN_AS] = "Music Quiz"
    return item


@pytest.fixture
def player(queue_item: QueueItem) -> MagicMock:
    """Return a player that sends nothing but its metadata and artist artwork for real."""
    player = MagicMock()
    for name in ("_album_artist", "_build_current_media_metadata", "_send_artist_artwork"):
        setattr(player, name, getattr(SendspinPlayer, name).__get__(player, SendspinPlayer))
    player._metadata_generation = 0
    player._metadata_lock = asyncio.Lock()
    player._compute_track_progress_ms.return_value = 0
    player.last_sent_artist_artwork_url = None
    track = queue_item.media_item
    assert isinstance(track, Track)
    album = Album(
        item_id="b1",
        provider="library",
        name="Record",
        artists=track.artists,
        provider_mappings=_mapping("b1"),
    )
    player.mass.music.get_library_item_by_prov_id = AsyncMock(
        side_effect=lambda media_type, *_: album if media_type == MediaType.ALBUM else None
    )
    player.mass.metadata.get_image_url.return_value = "artist-art"
    player.mass.metadata.get_thumbnail = AsyncMock(return_value=b"art")
    player._decode_artwork = AsyncMock(return_value="artist-image")
    player._publish_artwork = AsyncMock()
    return player


async def test_artist_artwork_is_sent_once_the_item_is_shown(
    player: MagicMock, queue_item: QueueItem
) -> None:
    """The image of the artist would give a hidden track away."""
    await player._send_artist_artwork(queue_item)

    player._publish_artwork.assert_not_awaited()

    del queue_item.extra_attributes[ATTR_SHOWN_AS]
    await player._send_artist_artwork(queue_item)

    player._publish_artwork.assert_awaited_once_with("artist-image", "artist-art", 0, artist=True)


async def test_metadata_of_the_track_is_sent_once_the_item_is_shown(
    player: MagicMock, queue_item: QueueItem
) -> None:
    """The album artist, the year and the track number are left out of a hidden item."""
    media = PlayerMedia(
        uri=queue_item.uri, media_type=MediaType.TRACK, title="Music Quiz", duration=200
    )

    async def _metadata() -> tuple[str | None, int | None, int | None]:
        metadata = player._build_current_media_metadata(
            media, queue_item, await player._album_artist(queue_item), is_playing=True
        )
        return metadata.album_artist, metadata.year, metadata.track

    assert await _metadata() == (None, None, None)

    del queue_item.extra_attributes[ATTR_SHOWN_AS]

    assert await _metadata() == ("Band", 1999, 7)
