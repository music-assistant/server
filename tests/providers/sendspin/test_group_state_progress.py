"""
Tests for progress metadata being pushed on playback-state transitions.

Regression coverage for: resuming a paused Sendspin group did not send a
server/state with metadata.progress, because current_media's identity is
unchanged across pause/resume, so the debounced media-updated callback never
fired.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from aiosendspin.models.types import PlaybackStateType
from aiosendspin.server.events import GroupStateChangedEvent
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer


def _player(
    *,
    current_media: PlayerMedia | None,
    player_state: PlaybackState = PlaybackState.PLAYING,
) -> tuple[SendspinPlayer, Mock, AsyncMock]:
    """
    Build a real (but un-__init__'d) SendspinPlayer so super() calls resolve correctly.

    :param current_media: The media its player shows.
    :param player_state: The playback state of its player after the group event.
    """
    player = object.__new__(SendspinPlayer)
    player._protocol_id = "p1"
    player._attr_current_media = current_media
    # update_state() is mocked out (its real implementation needs a fully-initialized
    # player/mass), so the snapshot it would normally rebuild is seeded directly here.
    # The push under test reads the state of the player, not update_state().
    player._player = SimpleNamespace(  # type: ignore[assignment]
        current_media=current_media, playback_state=player_state
    )
    player.update_state = Mock()  # type: ignore[method-assign,misc]
    player.send_current_media_metadata = AsyncMock()  # type: ignore[method-assign]
    create_task = Mock(side_effect=lambda coro, **_kwargs: coro.close())
    player.mass = Mock(create_task=create_task)
    return player, create_task, player.send_current_media_metadata


def test_synced_follower_pushes_nothing() -> None:
    """A synced (non-leader) player leaves the metadata push to its leader."""
    media = PlayerMedia(
        uri="track-1", media_type=MediaType.TRACK, elapsed_time=14, elapsed_time_last_updated=1.0
    )
    player, _create_task, send_metadata = _player(current_media=media)

    with patch.object(SendspinPlayer, "synced_to", new_callable=PropertyMock) as synced_to:
        synced_to.return_value = "leader-1"
        SendspinPlayer.group_event_cb(
            player, Mock(), GroupStateChangedEvent(playback_state=PlaybackStateType.PLAYING)
        )

    send_metadata.assert_not_called()


def test_group_playing_pushes_progress() -> None:
    """The leader schedules a progress push when its group starts playing."""
    media = PlayerMedia(
        uri="track-1", media_type=MediaType.TRACK, elapsed_time=14, elapsed_time_last_updated=1.0
    )
    player, create_task, send_metadata = _player(current_media=media)

    with patch.object(SendspinPlayer, "synced_to", new_callable=PropertyMock) as synced_to:
        synced_to.return_value = None
        SendspinPlayer.group_event_cb(
            player, Mock(), GroupStateChangedEvent(playback_state=PlaybackStateType.PLAYING)
        )

    send_metadata.assert_called_once()
    assert create_task.call_args.kwargs["task_id"] == "sendspin_metadata_p1"
    assert create_task.call_args.kwargs["abort_existing"] is True


def test_group_playing_without_its_player_playing_pushes_nothing() -> None:
    """A group resume pushes no position while the player it plays for does not play."""
    media = PlayerMedia(
        uri="track-1", media_type=MediaType.TRACK, elapsed_time=19, elapsed_time_last_updated=1.0
    )
    player, _create_task, send_metadata = _player(
        current_media=media, player_state=PlaybackState.IDLE
    )

    with patch.object(SendspinPlayer, "synced_to", new_callable=PropertyMock, return_value=None):
        SendspinPlayer.group_event_cb(
            player, Mock(), GroupStateChangedEvent(playback_state=PlaybackStateType.PLAYING)
        )

    send_metadata.assert_not_called()
