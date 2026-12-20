"""Tests for the position a Sendspin player publishes while an external source plays."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer

NOW = 1_000.0


def _player(media: PlayerMedia, *, published_ms: int) -> MagicMock:
    """Return a Sendspin player that published a position for the media of its player."""
    owner = SimpleNamespace(player_id="pl_p1")
    player = MagicMock()
    player.protocol_id = "p1"
    player.player = owner
    player.synced_to = None
    player._content_takeover_pending = False
    player._playback_owner.return_value = owner
    player._player_media = media
    player._player_playing = True
    player._metadata_role.track_progress = published_ms
    player._compute_track_progress_ms = SendspinPlayer._compute_track_progress_ms.__get__(
        player, SendspinPlayer
    )
    return player


def _source_media(elapsed: float, *, updated_ago: float) -> PlayerMedia:
    return PlayerMedia(
        uri="spotify_connect--x://audio_source/main",
        media_type=MediaType.AUDIO_SOURCE,
        title="Song",
        duration=300,
        elapsed_time=elapsed,
        elapsed_time_last_updated=NOW - updated_ago,
    )


def test_a_seek_inside_an_external_source_publishes_the_new_position() -> None:
    """A source that jumps from 32 s to 95 s gets its metadata sent again."""
    player = _player(_source_media(95, updated_ago=0), published_ms=32_000)
    with patch("time.time", return_value=NOW):
        SendspinPlayer.on_player_updated(player, "pl_p1")
    player.mass.create_task.assert_called_once()
    assert player.mass.create_task.call_args.kwargs["task_id"] == "sendspin_metadata_p1"


def test_regular_progress_of_an_external_source_publishes_nothing() -> None:
    """A source that plays on from where it was published sends no metadata."""
    player = _player(_source_media(30, updated_ago=2), published_ms=32_000)
    with patch("time.time", return_value=NOW):
        SendspinPlayer.on_player_updated(player, "pl_p1")
    player.mass.create_task.assert_not_called()


def test_a_queue_item_leaves_its_position_to_the_flow_timeline() -> None:
    """A queue item whose position differs from what was published sends no metadata."""
    media = _source_media(95, updated_ago=0)
    media.queue_item_id = "qi1"
    player = _player(media, published_ms=32_000)
    with patch("time.time", return_value=NOW):
        SendspinPlayer.on_player_updated(player, "pl_p1")
    player.mass.create_task.assert_not_called()
