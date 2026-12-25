"""Tests for the duration in the Sendspin metadata of the media a player plays."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType, RepeatMode
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer


def _player(media_type: MediaType, duration: float) -> MagicMock:
    """Return a player that plays media of the given duration."""
    player = MagicMock()
    player.available = True
    player._content_takeover_pending = False
    player._metadata_lock = asyncio.Lock()
    player._metadata_publish_allowed.return_value = True
    player._player_media = PlayerMedia(
        uri="stream-1",
        media_type=media_type,
        title="Live stream",
        duration=duration,
        source_id="queue-1",
        queue_item_id="item-1",
    )
    player._player_playing = True
    player.mass.player_queues.get.return_value = SimpleNamespace(
        repeat_mode=RepeatMode.OFF, shuffle_enabled=False, extra_attributes={}
    )
    player.mass.player_queues.get_item.return_value = None
    player._send_album_artwork = AsyncMock()
    player._send_artist_artwork = AsyncMock()
    player._album_artist = AsyncMock(return_value=None)
    player._send_beat_schedule = AsyncMock()
    player._timeline_anchored = lambda metadata, *_args, **_kwargs: (metadata, None)
    player._announcement_held_position_ms = SendspinPlayer._announcement_held_position_ms
    player._held_or_anchored = SendspinPlayer._held_or_anchored.__get__(player, SendspinPlayer)
    player._compute_track_progress_ms.return_value = 5000
    player._color_role = None
    player._build_current_media_metadata = partial(
        SendspinPlayer._build_current_media_metadata, player
    )
    player._repeat_shuffle = SendspinPlayer._repeat_shuffle
    player._publish_repeat_shuffle = partial(SendspinPlayer._publish_repeat_shuffle, player)
    return player


async def test_a_negative_duration_publishes_metadata_without_a_seek_range() -> None:
    """A player reporting -1 for a stream of unknown length still gets its metadata."""
    player = _player(MediaType.RADIO, -1)

    await SendspinPlayer.send_current_media_metadata(player)

    player._controller_role.set_seek_max_ms.assert_called_once_with(None)
    metadata = player._metadata_role.set_metadata.call_args.args[0]
    assert metadata.track_duration == 0
    assert metadata.track_progress == 5000


@pytest.mark.parametrize(
    ("duration", "duration_ms"), [(180, 180_000), (180.0, 180_000), (256.013, 256_013)]
)
async def test_a_duration_is_published_in_whole_milliseconds(
    duration: float, duration_ms: int
) -> None:
    """The seek range and the track duration hold the fraction of a second, as milliseconds."""
    player = _player(MediaType.TRACK, duration)

    await SendspinPlayer.send_current_media_metadata(player)

    player._controller_role.set_seek_max_ms.assert_called_once_with(duration_ms)
    assert type(player._controller_role.set_seek_max_ms.call_args.args[0]) is int
    metadata = player._metadata_role.set_metadata.call_args.args[0]
    assert metadata.track_duration == duration_ms
    assert type(metadata.track_duration) is int
