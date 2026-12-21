"""Tests for the playback restart that re-applies DSP when a player's group changes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType

from music_assistant.controllers.players import PlayerController
from tests.common import scheduled_call

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator


@pytest.fixture
def mock_mass() -> Iterator[MagicMock]:
    """Create a mock MusicAssistant instance whose DSP config reports DSP enabled."""
    mass = MagicMock()
    mass.closing = False
    mass.config.get_raw_core_config_value = MagicMock(return_value="GLOBAL")
    mass.config.get_player_dsp_config = MagicMock(return_value=SimpleNamespace(enabled=True))
    mass.player_queues.is_playing_queue = MagicMock(return_value=True)
    # every queue of these tests is named after the player that holds it
    mass.player_queues.player_id_for = MagicMock(side_effect=lambda queue_id: queue_id)
    mass.player_queues.queue_id_for = MagicMock(side_effect=lambda player_id: player_id)
    yield mass
    for scheduled in mass.create_task.call_args_list:
        target = scheduled.args[0] if scheduled.args else None
        if target is not None and hasattr(target, "close"):
            target.close()


def _player(
    player_id: str = "player_1",
    *,
    playback_state: PlaybackState = PlaybackState.PLAYING,
    synced_to: str | None = None,
) -> MagicMock:
    """Build a solo (or synced) player that resolves to its own queue."""
    player = MagicMock()
    player.player_id = player_id
    player.name = player_id
    player.extra_data = {}
    player.type = PlayerType.PLAYER
    player.playback_state = playback_state
    player.synced_to = synced_to
    player.active_group = None
    player.active_source = player_id
    player.supported_features = set()
    return player


def _controller(mock_mass: MagicMock, *players: MagicMock) -> PlayerController:
    """Register the given players on a fresh controller."""
    controller = PlayerController(mock_mass)
    mock_mass.players = controller
    controller._players = {player.player_id: player for player in players}
    controller.cmd_stop = AsyncMock()  # type: ignore[method-assign]
    controller.cmd_play = AsyncMock()  # type: ignore[method-assign]
    return controller


def _stop_and_play(controller: PlayerController) -> tuple[AsyncMock, AsyncMock]:
    """Return the mocked stop and play commands of a controller built by ``_controller``."""
    return cast("AsyncMock", controller.cmd_stop), cast("AsyncMock", controller.cmd_play)


class TestDspChangeRestart:
    """on_player_dsp_change restarts only a queue the player is actually rendering."""

    async def test_restarts_the_queue_the_player_is_playing(self, mock_mass: MagicMock) -> None:
        """A playing player whose reported media belongs to its queue is restarted."""
        player = _player()
        controller = _controller(mock_mass, player)
        queue = MagicMock(queue_id="player_1")
        mock_mass.player_queues.get = MagicMock(return_value=queue)

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        mock_mass.player_queues.is_playing_queue.assert_called_once_with("player_1", player)
        mock_mass.call_later.assert_called_once_with(
            0, controller._resume_queue_after_dsp_change, "player_1", "player_1"
        )
        _stop_and_play(controller)[0].assert_not_awaited()

    async def test_group_change_leaves_a_queue_the_player_is_not_playing_alone(
        self, mock_mass: MagicMock
    ) -> None:
        """After a regroup, a player handed a queue it does not render is not restarted."""
        player = _player()
        controller = _controller(mock_mass, player)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.player_queues.is_playing_queue = MagicMock(return_value=False)

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        mock_mass.call_later.assert_not_called()
        stop, play = _stop_and_play(controller)
        stop.assert_not_awaited()
        play.assert_not_awaited()

    async def test_settings_change_restarts_without_checking_the_media(
        self, mock_mass: MagicMock
    ) -> None:
        """An edit of the DSP settings restarts playback, even when the media is unknown."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.player_queues.is_playing_queue = MagicMock(return_value=False)

        await controller.on_player_dsp_change("player_1")

        mock_mass.player_queues.is_playing_queue.assert_not_called()
        mock_mass.call_later.assert_called_once_with(
            0, controller._resume_queue_after_dsp_change, "player_1", "player_1"
        )

    async def test_does_nothing_when_not_playing(self, mock_mass: MagicMock) -> None:
        """An idle player has nothing to restart."""
        controller = _controller(mock_mass, _player(playback_state=PlaybackState.IDLE))
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))

        await controller.on_player_dsp_change("player_1")

        mock_mass.call_later.assert_not_called()
        mock_mass.player_queues.is_playing_queue.assert_not_called()

    async def test_restarts_a_player_without_a_queue_by_stop_and_play(
        self, mock_mass: MagicMock
    ) -> None:
        """A player playing something that is not a queue is stopped and started again."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=None)

        await controller.on_player_dsp_change("player_1")

        mock_mass.call_later.assert_not_called()
        stop, play = _stop_and_play(controller)
        stop.assert_awaited_once_with("player_1")
        play.assert_awaited_once_with("player_1")

    async def test_group_change_leaves_an_external_source_alone(self, mock_mass: MagicMock) -> None:
        """A leader playing a tv input or connect session has no stream of ours to rebuild."""
        player = _player()
        player.active_source = "tv"
        controller = _controller(mock_mass, player)
        controller.is_live_audio_source = MagicMock(return_value=False)  # type: ignore[method-assign]
        mock_mass.player_queues.get = MagicMock(return_value=None)

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        mock_mass.call_later.assert_not_called()
        stop, play = _stop_and_play(controller)
        stop.assert_not_awaited()
        play.assert_not_awaited()

    async def test_group_change_restarts_a_live_audio_source(self, mock_mass: MagicMock) -> None:
        """A live audio source is streamed by the server, so a restart rebuilds its DSP."""
        player = _player()
        player.active_source = "audiosource-1"
        controller = _controller(mock_mass, player)
        controller.is_live_audio_source = MagicMock(return_value=True)  # type: ignore[method-assign]
        mock_mass.player_queues.get = MagicMock(return_value=None)

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        stop, play = _stop_and_play(controller)
        stop.assert_awaited_once_with("player_1")
        play.assert_awaited_once_with("player_1")

    async def test_resumes_the_leader_queue_for_a_synced_player(self, mock_mass: MagicMock) -> None:
        """A synced player's DSP change restarts the queue it renders: its leader's."""
        leader = _player("leader")
        child = _player("child", synced_to="leader")
        controller = _controller(mock_mass, leader, child)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="leader"))

        await controller.on_player_dsp_change("child", after_group_change=True)

        mock_mass.player_queues.is_playing_queue.assert_called_once_with("leader", child)
        mock_mass.call_later.assert_called_once_with(
            0, controller._resume_queue_after_dsp_change, "leader", "leader"
        )

    async def test_restart_resumes_the_queue_its_player_still_holds(
        self, mock_mass: MagicMock
    ) -> None:
        """The restart resumes the queue when its player still holds it, with its items."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(
            return_value=MagicMock(queue_id="player_1", items=3)
        )
        mock_mass.player_queues.resume = AsyncMock()

        await controller.on_player_dsp_change("player_1", after_group_change=True)
        _delay, target, *args = mock_mass.call_later.call_args.args
        await target(*args)

        mock_mass.player_queues.resume.assert_awaited_once_with("player_1", False)

    async def test_restart_skips_a_queue_moved_away_while_waiting_for_the_lock(
        self, mock_mass: MagicMock
    ) -> None:
        """A queue moved to another player while the restart waited for the lock is not resumed."""
        controller = _controller(mock_mass, _player())
        queue = MagicMock(queue_id="player_1", items=3)
        mock_mass.player_queues.get = MagicMock(return_value=queue)
        mock_mass.player_queues.resume = AsyncMock()

        @asynccontextmanager
        async def _lock_held_by_transfer(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
            # the move gives the player the queue of the other player; its own keeps its items
            mock_mass.player_queues.queue_id_for = MagicMock(return_value="player_2")
            yield

        controller.get_group_and_player_lock = _lock_held_by_transfer  # type: ignore[method-assign]

        await controller.on_player_dsp_change("player_1", after_group_change=True)
        _delay, target, *args = mock_mass.call_later.call_args.args
        await target(*args)

        mock_mass.player_queues.resume.assert_not_awaited()


class TestGroupDspChange:
    """_handle_group_dsp_change schedules the restart only for a leader that changes shape."""

    def test_leader_going_from_solo_to_grouped_is_restarted(self, mock_mass: MagicMock) -> None:
        """A DSP-enabled leader that gains its first member is scheduled for a restart."""
        player = _player("leader")
        controller = _controller(mock_mass, player)

        controller._handle_group_dsp_change(player, [], ["leader", "member"])

        mock_mass.create_task.assert_called_once()
        name, arguments = scheduled_call(mock_mass.create_task.call_args.args[0])
        assert name.endswith("on_player_dsp_change")
        assert arguments["player_id"] == "leader"
        assert arguments["after_group_change"] is True

    def test_sync_child_is_left_alone(self, mock_mass: MagicMock) -> None:
        """A player that became a sync child renders its leader's stream: no restart."""
        player = _player("child", synced_to="leader")
        controller = _controller(mock_mass, player)

        controller._handle_group_dsp_change(player, ["child", "other"], [])

        mock_mass.create_task.assert_not_called()

    def test_unchanged_shape_is_left_alone(self, mock_mass: MagicMock) -> None:
        """Adding a third member keeps the group multi-device: nothing to re-apply."""
        player = _player("leader")
        controller = _controller(mock_mass, player)

        controller._handle_group_dsp_change(player, ["leader", "a"], ["leader", "a", "b"])

        mock_mass.create_task.assert_not_called()
