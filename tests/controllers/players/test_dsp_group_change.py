"""Tests for the playback restart that re-applies DSP when a player's group changes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.controllers.players import PlayerController, config_changes
from music_assistant.controllers.players.constants import DSP_RESTART_SETTLE_SECONDS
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
    mass.config.get_player_dsp_config_id = MagicMock(side_effect=lambda player_id: player_id)
    mass.player_queues.player_id_for = MagicMock(side_effect=lambda queue_id: queue_id)
    # no stop or pause command halted a queue
    mass.player_queues.queue_data_or_none.return_value.halted_by_command = False
    mass.streams.audio.hand_over_dsp = AsyncMock(return_value=None)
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
    player.stop_called = False
    return player


def _controller(mock_mass: MagicMock, *players: MagicMock) -> PlayerController:
    """Register the given players on a fresh controller."""
    controller = PlayerController(mock_mass)
    mock_mass.players = controller
    controller._players = {player.player_id: player for player in players}
    controller.cmd_stop = AsyncMock()  # type: ignore[method-assign]
    controller.cmd_play = AsyncMock()  # type: ignore[method-assign]
    return controller


NOW = 500.0


def _tell_time(mock_mass: MagicMock) -> None:
    """Give the server real futures and stop its event loop clock at NOW."""
    mock_mass.loop.create_future = asyncio.get_running_loop().create_future
    mock_mass.loop.time.return_value = NOW


@asynccontextmanager
async def _free_lock(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
    """Stand in for the playback lock of a player that no command holds."""
    yield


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
            0, controller._resume_queue_after_dsp_change, "player_1", "player_1", ANY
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
            0, controller._resume_queue_after_dsp_change, "player_1", "player_1", ANY
        )

    async def test_settings_changes_during_a_restart_follow_it_once(
        self, mock_mass: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DSP changes while a DSP restart is under way do not restart again, one follow-up does."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        clock = [100.0]
        monkeypatch.setattr(config_changes, "time", SimpleNamespace(monotonic=lambda: clock[0]))

        for _ in range(3):
            await controller.on_player_dsp_change("player_1")
            clock[0] += 1.0

        targets = [call.args[1] for call in mock_mass.call_later.call_args_list]
        assert targets.count(controller._resume_queue_after_dsp_change) == 1
        follow_ups = [
            call
            for call in mock_mass.call_later.call_args_list
            if call.args[1] == controller._dsp_change_after_restart
        ]
        # each runs at the end of the wait with the time of its change, the newest replaces the rest
        assert [call.args for call in follow_ups] == [
            (2.0, controller._dsp_change_after_restart, "player_1", 101.0),
            (1.0, controller._dsp_change_after_restart, "player_1", 102.0),
        ]
        assert len({call.kwargs["task_id"] for call in follow_ups}) == 1

    @pytest.mark.parametrize(
        ("seconds_after_restart", "followed_up"), [(10.0, True), (31.0, False)]
    )
    async def test_settings_change_on_a_restarted_player_that_does_not_play_yet_follows_it(
        self,
        mock_mass: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        seconds_after_restart: float,
        followed_up: bool,
    ) -> None:
        """A DSP change on a player still starting after a DSP restart is not dropped."""
        player = _player()
        controller = _controller(mock_mass, player)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        clock = [100.0]
        monkeypatch.setattr(config_changes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        await controller.on_player_dsp_change("player_1")
        mock_mass.call_later.reset_mock()
        player.playback_state = PlaybackState.IDLE
        clock[0] += seconds_after_restart

        await controller.on_player_dsp_change("player_1")

        # a player that still does not play long after the restart was stopped on purpose
        assert [call.args for call in mock_mass.call_later.call_args_list] == (
            [(0.0, controller._dsp_change_after_restart, "player_1", clock[0])]
            if followed_up
            else []
        )

    async def test_settings_change_on_a_player_stopped_after_a_restart_waits_for_nothing(
        self, mock_mass: MagicMock
    ) -> None:
        """A DSP change on a player whose queue a stop or pause halted after a restart is done."""
        player = _player()
        controller = _controller(mock_mass, player)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        await controller.on_player_dsp_change("player_1")
        mock_mass.call_later.reset_mock()
        # past the settle time, so only the not yet playing restart could hold the change
        controller._dsp_restarted_at["player_1"] -= DSP_RESTART_SETTLE_SECONDS
        player.playback_state = PlaybackState.PAUSED
        mock_mass.player_queues.queue_data_or_none.return_value.halted_by_command = True

        await controller.on_player_dsp_change("player_1")

        assert mock_mass.call_later.call_args_list == []
        _stop_and_play(controller)[1].assert_not_awaited()

    async def test_group_change_during_a_restart_restarts_at_once(
        self, mock_mass: MagicMock
    ) -> None:
        """A group change inside the wait after a DSP restart is not held back like a DSP change."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        await controller.on_player_dsp_change("player_1")

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        targets = [call.args[1] for call in mock_mass.call_later.call_args_list]
        assert targets == [controller._resume_queue_after_dsp_change] * 2

    async def test_settings_change_while_a_restart_has_the_player_not_playing_follows_it(
        self, mock_mass: MagicMock
    ) -> None:
        """A DSP change while a DSP restart has the player report not playing is not dropped."""
        player = _player()
        controller = _controller(mock_mass, player)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        await controller.on_player_dsp_change("player_1")
        player.playback_state = PlaybackState.IDLE

        await controller.on_player_dsp_change("player_1")

        follow_ups = [
            call
            for call in mock_mass.call_later.call_args_list
            if call.args[1:3] == (controller._dsp_change_after_restart, "player_1")
        ]
        assert len(follow_ups) == 1

    @pytest.mark.parametrize("read", [True, False])
    async def test_a_follow_up_restarts_only_when_the_restarted_stream_missed_the_change(
        self, mock_mass: MagicMock, read: bool
    ) -> None:
        """A DSP change during a restart that the restarted stream already read restarts nothing."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=read)
        controller._dsp_follow_ups["player_1"] = MagicMock()

        await controller._dsp_change_after_restart("player_1", 1.0)

        mock_mass.streams.audio.dsp_read_since.assert_called_once_with("player_1", 1.0)
        targets = [call.args[1] for call in mock_mass.call_later.call_args_list]
        assert targets.count(controller._resume_queue_after_dsp_change) == (0 if read else 1)

    async def test_a_follow_up_looks_the_read_up_under_the_dsp_config_the_player_streams_with(
        self, mock_mass: MagicMock
    ) -> None:
        """A group that streams with its member's DSP finds the read of its restarted stream."""
        controller = _controller(mock_mass, _player())
        mock_mass.config.get_player_dsp_config_id = MagicMock(return_value="member_1")
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=True)
        controller._dsp_follow_ups["player_1"] = MagicMock()

        await controller._dsp_change_after_restart("player_1", 1.0)

        mock_mass.streams.audio.dsp_read_since.assert_called_once_with("member_1", 1.0)

    @pytest.mark.parametrize("retries", [2, 0])
    async def test_a_follow_up_waits_for_a_restarted_player_to_play_a_bounded_number_of_times(
        self, mock_mass: MagicMock, retries: int
    ) -> None:
        """A DSP change the restarted stream missed waits while the player does not play yet."""
        controller = _controller(mock_mass, _player(playback_state=PlaybackState.IDLE))
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=False)

        controller._dsp_follow_ups["player_1"] = MagicMock()

        await controller._dsp_change_after_restart("player_1", 1.0, retries)

        waits = [
            call.args
            for call in mock_mass.call_later.call_args_list
            if call.args[1] == controller._dsp_change_after_restart
        ]
        assert waits == (
            [(DSP_RESTART_SETTLE_SECONDS, controller._dsp_change_after_restart, "player_1", 1.0, 1)]
            if retries
            else []
        )
        # waiting never starts playback of a player the user stopped
        assert len(mock_mass.call_later.call_args_list) == len(waits)
        _stop_and_play(controller)[1].assert_not_awaited()

    async def test_a_follow_up_stops_waiting_once_a_command_halted_the_queue(
        self, mock_mass: MagicMock
    ) -> None:
        """A DSP change that waits for a restarted player ends when the user stops or pauses it."""
        controller = _controller(mock_mass, _player(playback_state=PlaybackState.IDLE))
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=False)
        mock_mass.player_queues.queue_data_or_none.return_value.halted_by_command = True
        _tell_time(mock_mass)
        heard = controller._dsp_follow_ups["player_1"] = MagicMock()

        await controller._dsp_change_after_restart("player_1", 1.0, 2)
        await asyncio.sleep(0)

        assert mock_mass.call_later.call_args_list == []
        _stop_and_play(controller)[1].assert_not_awaited()
        # nothing plays, so the change counts as heard at once
        heard.set_result.assert_called_once_with(NOW)

    async def test_settings_change_a_playing_stream_takes_is_not_restarted(
        self, mock_mass: MagicMock
    ) -> None:
        """A DSP change the playing stream hands over to needs no restart."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.hand_over_dsp = AsyncMock(return_value=1234.5)

        heard = await controller.on_player_dsp_change("player_1")

        mock_mass.streams.audio.hand_over_dsp.assert_awaited_once_with("player_1")
        mock_mass.call_later.assert_not_called()
        _stop_and_play(controller)[0].assert_not_awaited()
        # it is heard when the stream says so
        assert heard.result() == 1234.5

    async def test_settings_change_is_handed_over_to_the_streams_of_its_dsp_config(
        self, mock_mass: MagicMock
    ) -> None:
        """A change on a group that streams with its member's DSP reaches that member's streams."""
        controller = _controller(mock_mass, _player())
        mock_mass.config.get_player_dsp_config_id = MagicMock(return_value="member_1")
        mock_mass.streams.audio.hand_over_dsp = AsyncMock(return_value=1234.5)

        await controller.on_player_dsp_change("player_1")

        mock_mass.streams.audio.hand_over_dsp.assert_awaited_once_with("member_1")

    async def test_group_change_restarts_even_when_a_stream_could_hand_over(
        self, mock_mass: MagicMock
    ) -> None:
        """A group change rebuilds the stream, it is never handed over."""
        controller = _controller(mock_mass, _player())
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.hand_over_dsp = AsyncMock(return_value=1234.5)

        await controller.on_player_dsp_change("player_1", after_group_change=True)

        mock_mass.streams.audio.hand_over_dsp.assert_not_awaited()
        mock_mass.call_later.assert_called_once_with(
            0, controller._resume_queue_after_dsp_change, "player_1", "player_1", ANY
        )

    async def test_does_nothing_when_not_playing(self, mock_mass: MagicMock) -> None:
        """An idle player has nothing to restart."""
        controller = _controller(mock_mass, _player(playback_state=PlaybackState.IDLE))
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))

        heard = await controller.on_player_dsp_change("player_1")

        mock_mass.call_later.assert_not_called()
        mock_mass.player_queues.is_playing_queue.assert_not_called()
        # and nothing to wait for
        assert heard.result() == NOW

    @pytest.mark.parametrize("play_error", [None, PlayerCommandFailed("no answer")])
    async def test_a_restart_is_heard_once_its_play_command_returned(
        self, mock_mass: MagicMock, play_error: Exception | None
    ) -> None:
        """A change that restarts the queue is heard when the resume returned, or failed."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        resuming = asyncio.Event()
        resumed = asyncio.Event()

        async def _resume(*_args: object) -> None:
            resuming.set()
            await resumed.wait()
            if play_error is not None:
                raise play_error

        mock_mass.player_queues.resume = AsyncMock(side_effect=_resume)
        controller.get_group_and_player_lock = _free_lock  # type: ignore[method-assign]

        heard = await controller.on_player_dsp_change("player_1")
        _delay, target, *args = mock_mass.call_later.call_args.args
        restart = asyncio.create_task(target(*args))
        await resuming.wait()

        assert not heard.done()
        mock_mass.loop.time.return_value = NOW + 2.0
        resumed.set()
        await asyncio.gather(restart, return_exceptions=True)
        assert heard.result() == NOW + 2.0

    @pytest.mark.parametrize("read", [True, False])
    async def test_a_change_during_a_restart_is_heard_once_its_follow_up_tells(
        self, mock_mass: MagicMock, read: bool
    ) -> None:
        """A change made while a restart settles is heard once the stream it started has it."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=read)
        await controller.on_player_dsp_change("player_1")

        heard = await controller.on_player_dsp_change("player_1")

        assert not heard.done()
        _delay, follow_up, *args = mock_mass.call_later.call_args.args
        assert follow_up == controller._dsp_change_after_restart
        # a stream that missed the change takes it now and says when it is heard
        mock_mass.streams.audio.hand_over_dsp = AsyncMock(return_value=1234.5)
        await follow_up(*args)
        await asyncio.sleep(0)
        assert heard.result() == (NOW if read else 1234.5)

    async def test_a_change_whose_follow_up_fails_to_restart_is_still_told(
        self, mock_mass: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A change made during a restart is told as heard when the restart for it fails."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=None)
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=False)
        controller.get_group_and_player_lock = _free_lock  # type: ignore[method-assign]
        clock = [100.0]
        monkeypatch.setattr(config_changes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        await controller.on_player_dsp_change("player_1")
        heard = await controller.on_player_dsp_change("player_1")
        _delay, follow_up, *args = mock_mass.call_later.call_args.args
        clock[0] += DSP_RESTART_SETTLE_SECONDS
        _stop_and_play(controller)[1].side_effect = PlayerCommandFailed("no answer")

        await follow_up(*args)
        _delay, restart, *args = mock_mass.call_later.call_args.args
        await restart(*args)
        # the follow-up passes the time on from a done callback
        await asyncio.sleep(0)

        assert heard.result() == NOW

    async def test_a_change_whose_follow_up_is_replaced_is_told_by_the_one_that_replaces_it(
        self, mock_mass: MagicMock
    ) -> None:
        """A change made during a restart is told by the follow-up of a later change."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=MagicMock(queue_id="player_1"))
        mock_mass.streams.audio.dsp_read_since = MagicMock(return_value=True)
        await controller.on_player_dsp_change("player_1")
        heard = await controller.on_player_dsp_change("player_1")

        # the timer of the server keeps only the newest follow-up of a player
        await controller.on_player_dsp_change("player_1")
        replaced, replacing = mock_mass.call_later.call_args_list[-2:]
        assert replaced.kwargs["task_id"] == replacing.kwargs["task_id"]
        _delay, follow_up, *args = replacing.args
        await follow_up(*args)

        assert heard.result() == NOW

    async def test_restarts_a_player_without_a_queue_by_stop_and_play(
        self, mock_mass: MagicMock
    ) -> None:
        """A player playing something that is not a queue is stopped and started again."""
        controller = _controller(mock_mass, _player())
        _tell_time(mock_mass)
        mock_mass.player_queues.get = MagicMock(return_value=None)

        heard = await controller.on_player_dsp_change("player_1")

        # in a task of its own, which a later follow-up of the same player cannot cancel
        mock_mass.call_later.assert_called_once()
        _delay, target, *args = mock_mass.call_later.call_args.args
        assert (_delay, target, *args[:2]) == (
            0,
            controller._restart_player_after_dsp_change,
            "player_1",
            False,
        )
        stop, play = _stop_and_play(controller)
        stop.assert_not_awaited()
        assert not heard.done()
        await target(*args)
        stop.assert_awaited_once_with("player_1")
        play.assert_awaited_once_with("player_1")
        assert heard.result() == NOW

    async def test_a_stop_the_restart_waited_for_stays_while_the_player_reports_playing(
        self, mock_mass: MagicMock
    ) -> None:
        """A stop of a player without a queue that held its lock is not undone."""
        player = _player()
        player.offline_by_power_control = False
        controller = PlayerController(mock_mass)
        mock_mass.players = controller
        controller._players = {player.player_id: player}
        controller.get_active_queue = MagicMock(return_value=None)  # type: ignore[method-assign]
        play = AsyncMock()
        controller.cmd_play = play  # type: ignore[method-assign]
        stopping = asyncio.Event()
        stopped = asyncio.Event()

        async def _stop(_player_id: str) -> None:
            player.stop_called = True
            stopping.set()
            await stopped.wait()

        handle_stop = AsyncMock(side_effect=_stop)
        controller._handle_cmd_stop = handle_stop  # type: ignore[method-assign]

        stop = asyncio.create_task(controller.cmd_stop("player_1"))
        await stopping.wait()
        restart = asyncio.create_task(
            controller._restart_player_after_dsp_change(
                "player_1", False, asyncio.get_running_loop().create_future()
            )
        )
        await asyncio.sleep(0)
        stopped.set()
        await asyncio.gather(stop, restart)

        # the player reports the state the stop left it in only later
        assert player.playback_state == PlaybackState.PLAYING
        handle_stop.assert_awaited_once_with("player_1")
        play.assert_not_awaited()

    async def test_a_stop_from_before_the_change_does_not_hold_the_restart_back(
        self, mock_mass: MagicMock
    ) -> None:
        """A player that plays again without going idle after a stop still restarts."""
        player = _player()
        player.stop_called = True
        controller = _controller(mock_mass, player)
        mock_mass.player_queues.get = MagicMock(return_value=None)

        await controller.on_player_dsp_change("player_1")
        _delay, target, *args = mock_mass.call_later.call_args.args
        await target(*args)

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
        _delay, target, *args = mock_mass.call_later.call_args.args
        await target(*args)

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
            0, controller._resume_queue_after_dsp_change, "leader", "leader", ANY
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

    async def test_restart_finds_the_player_of_a_queue_with_an_id_of_its_own(
        self, mock_mass: MagicMock
    ) -> None:
        """The restart checks the player that holds the queue, not one named by the queue's id."""
        controller = _controller(mock_mass, _player())
        queue = MagicMock(queue_id="queueof_player_1", items=3)
        mock_mass.player_queues.get = MagicMock(return_value=queue)
        mock_mass.player_queues.queue_id_for = MagicMock(
            side_effect=lambda player_id: f"queueof_{player_id}"
        )
        mock_mass.player_queues.resume = AsyncMock()

        await controller._resume_queue_after_dsp_change(
            "player_1", "queueof_player_1", asyncio.get_running_loop().create_future()
        )

        mock_mass.player_queues.resume.assert_awaited_once_with("queueof_player_1", False)

    @pytest.mark.parametrize("has_queue", [True, False])
    async def test_restart_skips_a_player_stopped_while_waiting_for_the_lock(
        self, mock_mass: MagicMock, has_queue: bool
    ) -> None:
        """A player that a stop holding the lock made idle is not started again."""
        player = _player()
        controller = _controller(mock_mass, player)
        queue = MagicMock(queue_id="player_1", items=3)
        mock_mass.player_queues.get = MagicMock(return_value=queue if has_queue else None)
        mock_mass.player_queues.resume = AsyncMock()

        @asynccontextmanager
        async def _lock_held_by_stop(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
            player.playback_state = PlaybackState.IDLE
            yield

        controller.get_group_and_player_lock = _lock_held_by_stop  # type: ignore[method-assign]

        await controller.on_player_dsp_change("player_1")
        for scheduled in mock_mass.call_later.call_args_list:
            _delay, target, *args = scheduled.args
            await target(*args)

        mock_mass.player_queues.resume.assert_not_awaited()
        _stop_and_play(controller)[1].assert_not_awaited()

    async def test_restart_skips_a_queue_halted_while_waiting_for_the_lock(
        self, mock_mass: MagicMock
    ) -> None:
        """A queue a stop or pause holding the lock halted is not resumed, though it still plays."""
        controller = _controller(mock_mass, _player())
        queue = MagicMock(queue_id="player_1", items=3)
        mock_mass.player_queues.get = MagicMock(return_value=queue)
        mock_mass.player_queues.resume = AsyncMock()
        queue_data = mock_mass.player_queues.queue_data_or_none.return_value

        @asynccontextmanager
        async def _lock_held_by_pause(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
            # the player does not report the pause yet
            queue_data.halted_by_command = True
            yield

        controller.get_group_and_player_lock = _lock_held_by_pause  # type: ignore[method-assign]

        await controller.on_player_dsp_change("player_1")
        for scheduled in mock_mass.call_later.call_args_list:
            _delay, target, *args = scheduled.args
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
