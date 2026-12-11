"""Tests for sendspin controller seek / seek-relative event handling."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

from aiosendspin.server.roles import ControllerSeekEvent, ControllerSeekRelativeEvent
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer


def _player(
    *,
    duration: float | None,
    elapsed: float = 0.0,
    has_item: bool = True,
    media: PlayerMedia | None = None,
) -> tuple[SendspinPlayer, AsyncMock]:
    current_item = SimpleNamespace(duration=duration) if has_item else None
    queue = SimpleNamespace(
        queue_id="q1",
        current_item=current_item,
        corrected_elapsed_time=elapsed,
    )
    seek = AsyncMock()
    # the queue is that of the player the protocol is attached to, not of the client id
    player_queues = SimpleNamespace(
        get_active_queue=lambda player_id: queue if player_id == "pl_p1" and media is None else None
    )
    fake = SimpleNamespace(
        protocol_id="p1",
        player=SimpleNamespace(player_id="pl_p1"),
        mass=SimpleNamespace(player_queues=player_queues, players=SimpleNamespace(cmd_seek=seek)),
        _player_media=media,
    )
    player = cast("SendspinPlayer", fake)
    fake._seek = partial(SendspinPlayer._seek, player)
    return player, seek


async def test_absolute_seek_converts_ms_to_seconds() -> None:
    """An absolute seek forwards the position in seconds."""
    player, seek = _player(duration=100.0)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=5400))
    seek.assert_awaited_once_with("pl_p1", 5)


async def test_absolute_seek_clamps_to_duration() -> None:
    """An absolute seek past the end clamps to the track duration."""
    player, seek = _player(duration=100.0)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=120_000))
    seek.assert_awaited_once_with("pl_p1", 100)


async def test_absolute_seek_clamps_to_a_duration_with_a_fraction() -> None:
    """An absolute seek past the end clamps to the last whole second of the track."""
    player, seek = _player(duration=256.013)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=300_000))
    seek.assert_awaited_once_with("pl_p1", 256)


async def test_relative_seek_clamps_to_a_duration_with_a_fraction() -> None:
    """A relative seek past the end clamps to the last whole second of the track."""
    player, seek = _player(duration=256.013, elapsed=250.0)
    await SendspinPlayer._handle_controller_event(
        player, ControllerSeekRelativeEvent(offset_ms=30_000)
    )
    seek.assert_awaited_once_with("pl_p1", 256)


async def test_seek_to_the_end_stays_inside_a_track_that_ends_just_before_a_whole_second() -> None:
    """A seek to the end of a track never lands past its last whole second."""
    player, seek = _player(duration=275.9996)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=300_000))
    seek.assert_awaited_once_with("pl_p1", 275)


async def test_absolute_seek_ignored_without_current_item() -> None:
    """An absolute seek is dropped when no item is loaded."""
    player, seek = _player(duration=None, has_item=False)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=5400))
    seek.assert_not_awaited()


async def test_absolute_seek_ignored_when_duration_unknown() -> None:
    """An absolute seek is dropped when the current item has no duration."""
    player, seek = _player(duration=None)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=5400))
    seek.assert_not_awaited()


async def test_relative_seek_clamps_to_duration() -> None:
    """A relative seek past the end clamps to the track duration."""
    player, seek = _player(duration=100.0, elapsed=95.0)
    await SendspinPlayer._handle_controller_event(
        player, ControllerSeekRelativeEvent(offset_ms=30_000)
    )
    seek.assert_awaited_once_with("pl_p1", 100)


async def test_relative_seek_clamps_to_zero() -> None:
    """A relative seek before the start clamps to zero."""
    player, seek = _player(duration=100.0, elapsed=5.0)
    await SendspinPlayer._handle_controller_event(
        player, ControllerSeekRelativeEvent(offset_ms=-30_000)
    )
    seek.assert_awaited_once_with("pl_p1", 0)


async def test_relative_seek_ignored_when_duration_unknown() -> None:
    """A relative seek is dropped when the current item has no duration."""
    player, seek = _player(duration=None, elapsed=10.0)
    await SendspinPlayer._handle_controller_event(
        player, ControllerSeekRelativeEvent(offset_ms=30_000)
    )
    seek.assert_not_awaited()


async def test_seek_during_an_external_source_reaches_the_player_clamped_to_its_media() -> None:
    """A seek while a source such as Spotify Connect plays clamps to its media duration."""
    media = PlayerMedia(uri="spotify://track", media_type=MediaType.TRACK, duration=200)
    player, seek = _player(duration=None, media=media)
    await SendspinPlayer._handle_controller_event(player, ControllerSeekEvent(position_ms=300_000))
    seek.assert_awaited_once_with("pl_p1", 200)
