"""Tests for the playback speed in the Sendspin metadata of the media a player plays."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer

if TYPE_CHECKING:
    from music_assistant_models.queue_item import QueueItem


@pytest.mark.parametrize(("is_playing", "playback_speed"), [(True, 1500), (False, 0)])
def test_an_episode_publishes_its_own_speed(is_playing: bool, playback_speed: int) -> None:
    """An episode played at 1.5x extrapolates at 1.5x on the client, and stands still paused."""
    player = MagicMock()
    player._player_playing = is_playing
    player._compute_track_progress_ms.return_value = 5000
    media = PlayerMedia(
        uri="episode-1", media_type=MediaType.PODCAST_EPISODE, title="Episode", duration=3600
    )
    queue_item = cast(
        "QueueItem", SimpleNamespace(media_item=None, extra_attributes={"playback_speed": 1.5})
    )

    metadata = SendspinPlayer._build_current_media_metadata(
        player, media, queue_item, is_playing=is_playing
    )

    assert metadata.playback_speed == playback_speed
