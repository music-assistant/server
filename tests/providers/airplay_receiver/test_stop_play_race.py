"""Tests for the stop→play race in AirPlay Receiver session handling."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.providers.airplay_receiver import AirPlayReceiverProvider
from tests.common import use_queue_id_binding


@pytest.fixture
def provider() -> MagicMock:
    """Create a mock provider + daemon with the real play-state handling bound to it."""
    mock = MagicMock()
    mock.logger = MagicMock()
    mock.mass.players.resolve_player_id.side_effect = lambda player_id: player_id
    use_queue_id_binding(mock.mass.player_queues)
    daemon = MagicMock()
    daemon.first_volume_event_received = False
    # queue_id == player_id in MA: the stop and the follow-up play target the same
    # player, which is the same-player reconnect scenario the race can actually break.
    daemon.player_id = "player1"
    daemon.in_use_by_player = "player1"
    daemon.active_player_id = "player1"
    daemon.active_session_id = "session1"
    daemon.pending_stop_task = None
    daemon.audio_source.uri = "airplay://source"
    mock.daemon = daemon
    mock._write_silence_to_unblock_stream = AsyncMock()
    mock._unpublish_mdns_service = AsyncMock()

    def _clear_active_player(cleared: MagicMock) -> None:
        cleared.active_player_id = None
        cleared.in_use_by_player = None
        cleared.active_session_id = None

    mock._clear_active_player.side_effect = _clear_active_player

    def _create_task(coro: Any) -> asyncio.Task[Any]:
        return asyncio.get_event_loop().create_task(coro)

    mock.mass.create_task.side_effect = _create_task

    def _start_playback(target_daemon: MagicMock, player_id: str) -> Any:
        return AirPlayReceiverProvider._start_playback(mock, target_daemon, player_id)

    mock._start_playback.side_effect = _start_playback
    return mock


def _handle(mock: MagicMock, play_state: str) -> None:
    AirPlayReceiverProvider._handle_play_state_change(mock, mock.daemon, play_state)


async def test_play_waits_for_inflight_stop(provider: MagicMock) -> None:
    """A quick stop→play bounce must not let the late stop kill the new stream."""
    events: list[str] = []
    stop_release = asyncio.Event()

    async def slow_stop(_player_id: str) -> None:
        await stop_release.wait()
        events.append("stop_done")

    async def play_media(_player_id: str, _media: str) -> None:
        events.append("play")

    provider.mass.players.cmd_stop = slow_stop
    provider.mass.player_queues.play_media = play_media

    _handle(provider, "stopped")
    _handle(provider, "playing")

    for _ in range(5):
        await asyncio.sleep(0)
    assert events == []

    stop_release.set()
    await asyncio.sleep(0.01)
    assert events == ["stop_done", "play"]
    assert provider.daemon.pending_stop_task is None


async def test_play_without_pending_stop_starts_immediately(provider: MagicMock) -> None:
    """A plain session start plays right away."""
    provider.daemon.in_use_by_player = None
    provider.mass.player_queues.play_media = AsyncMock()

    _handle(provider, "playing")
    await asyncio.sleep(0.01)

    provider.mass.player_queues.play_media.assert_awaited_once_with("player1", "airplay://source")


async def test_a_new_session_plays_on_the_receivers_own_player(provider: MagicMock) -> None:
    """A new session plays on the receiver's own player, not on one an earlier session moved to."""
    provider.daemon.in_use_by_player = None
    # left behind when shairport-sync restarted without ending the earlier session
    provider.daemon.active_player_id = "player2"
    provider.mass.player_queues.play_media = AsyncMock()

    _handle(provider, "playing")
    await asyncio.sleep(0.01)

    provider.mass.player_queues.play_media.assert_awaited_once_with("player1", "airplay://source")
    assert provider.daemon.active_player_id == "player1"


async def test_play_starts_on_the_player_the_connected_one_was_merged_into(
    provider: MagicMock,
) -> None:
    """A session on the receiver of a merged player plays on the player it went into."""
    provider.daemon.in_use_by_player = None
    provider.daemon.active_player_id = None
    provider.mass.players.resolve_player_id.side_effect = lambda player_id: (
        "player2" if player_id == "player1" else player_id
    )
    provider.mass.player_queues.play_media = AsyncMock()

    _handle(provider, "playing")
    await asyncio.sleep(0.01)

    provider.mass.player_queues.play_media.assert_awaited_once_with("player2", "airplay://source")
    assert provider.daemon.active_player_id == "player2"


async def test_play_proceeds_when_stop_fails(provider: MagicMock) -> None:
    """A failing stop must not block the new playback from starting."""
    provider.mass.players.cmd_stop = AsyncMock(side_effect=PlayerCommandFailed("boom"))
    provider.mass.player_queues.play_media = AsyncMock()

    _handle(provider, "stopped")
    _handle(provider, "playing")
    await asyncio.sleep(0.01)

    provider.mass.player_queues.play_media.assert_awaited_once_with("player1", "airplay://source")


async def test_play_proceeds_when_stop_fails_unexpectedly(provider: MagicMock) -> None:
    """An unexpected (non-PlayerCommandFailed) stop error must not abort the new session."""
    provider.mass.players.cmd_stop = AsyncMock(side_effect=RuntimeError("kaboom"))
    provider.mass.player_queues.play_media = AsyncMock()

    _handle(provider, "stopped")
    _handle(provider, "playing")
    await asyncio.sleep(0.01)

    provider.mass.player_queues.play_media.assert_awaited_once_with("player1", "airplay://source")
    assert provider.daemon.pending_stop_task is None


async def test_concurrent_starts_all_wait_for_pending_stop(provider: MagicMock) -> None:
    """Rapid duplicate starts must all await the pending stop, none racing past it."""
    events: list[str] = []
    stop_release = asyncio.Event()

    async def slow_stop() -> None:
        await stop_release.wait()
        events.append("stop_done")

    async def play_media(_player_id: str, _media: str) -> None:
        events.append("play")

    provider.daemon.pending_stop_task = asyncio.get_event_loop().create_task(slow_stop())
    provider.mass.player_queues.play_media = play_media

    # two starts before on_source_selected claims in_use_by_player
    starts = [
        asyncio.ensure_future(
            AirPlayReceiverProvider._start_playback(provider, provider.daemon, "player1")
        )
        for _ in range(2)
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    # neither start may play until the pending stop has finished
    assert events == []

    stop_release.set()
    await asyncio.gather(*starts)

    assert events[0] == "stop_done"
    assert events.count("play") == 2
    assert provider.daemon.pending_stop_task is None


async def test_teardown_cancels_inflight_start_and_ignores_late_events(
    provider: MagicMock,
) -> None:
    """_stop_receiver awaits the in-flight start; a late play-state event schedules nothing."""
    play_started = asyncio.Event()
    release = asyncio.Event()
    play_calls: list[str] = []

    async def blocking_play(player_id: str, _media: str) -> None:
        play_calls.append(player_id)
        play_started.set()
        await release.wait()

    provider.mass.players.cmd_stop = AsyncMock()
    provider.mass.player_queues.play_media = blocking_play
    provider.daemon.in_use_by_player = None
    provider.daemon.stop_called = False
    provider.daemon.pending_start_task = None
    provider.daemon.metadata_reader = None
    provider.daemon.runner_task = None

    _handle(provider, "playing")
    await asyncio.wait_for(play_started.wait(), 1)
    start_task = provider.daemon.pending_start_task
    assert start_task is not None
    assert not start_task.done()

    # a duplicate 'playing' while the start is in flight must not spawn a second task
    _handle(provider, "playing")
    assert provider.daemon.pending_start_task is start_task

    await AirPlayReceiverProvider._stop_receiver(provider, provider.daemon)

    # the in-flight start was cancelled and awaited (else the teardown would hang)
    assert start_task.cancelled()
    # a late play-state event on the stopped daemon schedules no replacement work
    AirPlayReceiverProvider._on_metadata_update(
        provider, provider.daemon, {"play_state": "playing"}
    )
    assert provider.daemon.pending_start_task is None
    assert play_calls == ["player1"]
