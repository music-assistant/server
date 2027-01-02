"""Tests for an AirPlay start whose connection the receiver resets, on a running server."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.providers.airplay.constants import AIRPLAY_RECONNECT_DELAY
from tests.providers.airplay.test_group_leader_loss import (
    _Cli,
    _receivers,
    cliairplay,  # noqa: F401 - replaces the cliairplay processes in every test here
)
from tests.providers.airplay.test_lifecycle import _player_of
from tests.scenarios.harness import MUSIC_PROVIDER, TEST_TRACK_URI

if TYPE_CHECKING:
    from asyncio import Task
    from collections.abc import Iterator

    from music_assistant.providers.airplay.player import AirPlayPlayer
    from music_assistant.providers.airplay.provider import AirPlayProvider
    from tests.scenarios.harness import Scenario

# what cliairplay logs when a Samsung speaker drops the sender it was playing (measured)
RESET_IN_SETPEERS = (
    "[AP2] RTSP channel failed during SETPEERS rtsp://192.168.1.2/1 read after 0ms: "
    "Connection reset by peer; terminating native session",
    '[STATUS] error code=connect_failed http=0 detail="native AirPlay 2 connect failed"',
)
REFUSED_DATA_PORT = (
    "[AP2] Buffered data TCP connect to 192.168.1.51:34981 failed: Connection refused",
    '[STATUS] error code=connect_failed http=0 detail="native AirPlay 2 connect failed"',
)
NO_ANSWER = (
    "[AP2] Cannot connect to 192.168.1.51:7000: Connection timed out",
    '[STATUS] error code=connect_failed http=0 detail="native AirPlay 2 connect failed"',
)
REFUSED_SETUP = (
    '[STATUS] error code=connect_failed http=453 detail="session SETUP -> 453"',
    "[AP2] RTSP channel failed during TEARDOWN rtsp://192.168.1.2/1 read after 0ms: "
    "Connection reset by peer; terminating native session",
)
WRONG_PASSWORD = (
    '[STATUS] error code=auth_failed http=401 detail="device rejected the supplied password"',
    "[AP2] RTSP channel failed during TEARDOWN rtsp://192.168.1.2/1 read after 0ms: "
    "Connection reset by peer; terminating native session",
)


@pytest.fixture(autouse=True)
def failed_start_log(scenario: Scenario) -> None:
    """Allow the warnings a failed connection logs."""
    for message in ("cliairplay for", "stopped unexpectedly", "AirPlay group start", "AirPlay sta"):
        scenario.expect_log(message)


@pytest.mark.parametrize("failure", [RESET_IN_SETPEERS, REFUSED_DATA_PORT])
async def test_a_start_whose_connection_is_reset_plays_on_a_second_one(
    scenario: Scenario, provider: AirPlayProvider, failure: tuple[str, ...]
) -> None:
    """A player that plays alone and has its connection reset at a start connects once more."""
    (protocol,) = await _receivers(scenario, provider, "A")
    player = _player_of(protocol)

    with _failing_connections(failure) as processes:
        await scenario.play(player.player_id)

    assert len(processes) == 2
    assert [process.closed for process in processes] == [True, False]
    assert player.playback_state == PlaybackState.PLAYING
    await scenario.command(scenario.mass.players.cmd_stop(player.player_id))


async def test_a_second_reset_fails_the_start(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A start whose second connection is reset as well fails, and the queue stays idle."""
    (protocol,) = await _receivers(scenario, provider, "A")

    with _failing_connections(RESET_IN_SETPEERS, RESET_IN_SETPEERS) as processes:
        task = await _play(scenario, protocol)
        await scenario.advance(60)

    with pytest.raises(PlayerCommandFailed, match="Playback failed to start"):
        await task
    assert len(processes) == 2
    _assert_idle(scenario, protocol)


@pytest.mark.parametrize("failure", [NO_ANSWER, REFUSED_SETUP, WRONG_PASSWORD])
async def test_other_connection_failures_are_not_retried(
    scenario: Scenario, provider: AirPlayProvider, failure: tuple[str, ...]
) -> None:
    """A receiver that does not answer, or answers with a refusal, fails the start at once."""
    (protocol,) = await _receivers(scenario, provider, "A")

    with _failing_connections(failure) as processes:
        task = await _play(scenario, protocol)

        assert task.done()
        with pytest.raises(PlayerCommandFailed):
            await task
        await scenario.advance(60)

    assert len(processes) == 1
    _assert_idle(scenario, protocol)


async def test_a_stop_before_the_second_connection_wins(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A stop given while the start waits to connect once more leaves the player stopped."""
    (protocol,) = await _receivers(scenario, provider, "A")

    with _failing_connections(RESET_IN_SETPEERS) as processes:
        start = await _play(scenario, protocol)
        await scenario.advance(AIRPLAY_RECONNECT_DELAY / 2)
        assert len(processes) == 1
        stop = await scenario.command(
            scenario.mass.players.cmd_stop(_player_of(protocol).player_id)
        )
        await scenario.advance(60)
        await start
        await stop

    assert all(process.closed for process in processes)
    _assert_idle(scenario, protocol)


async def test_a_session_that_ended_before_the_second_connection_does_not_connect_again(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A player that leaves its session while the start waits is not connected again."""
    (protocol,) = await _receivers(scenario, provider, "A")

    with _failing_connections(RESET_IN_SETPEERS) as processes:
        start = await _play(scenario, protocol)
        assert protocol.stream is not None
        assert protocol.stream.session is not None
        await protocol.stream.session.stop()
        await scenario.advance(60)

    with pytest.raises(PlayerCommandFailed):
        await start
    assert len(processes) == 1


async def test_another_stream_on_the_player_is_not_displaced_by_a_second_connection(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A stream that took the player over while the start waits stays on it."""
    (protocol,) = await _receivers(scenario, provider, "A")

    with _failing_connections(RESET_IN_SETPEERS) as processes:
        start = await _play(scenario, protocol)
        taken_over_by = protocol.stream = MagicMock(stop=AsyncMock())
        await scenario.advance(AIRPLAY_RECONNECT_DELAY)

    with pytest.raises(PlayerCommandFailed):
        await start
    assert len(processes) == 1
    assert protocol.stream is taken_over_by
    taken_over_by.stop.assert_not_awaited()
    protocol.stream = None


async def test_a_group_start_does_not_connect_again(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A group whose members all have their connection reset fails to start at once."""
    leader, member = await _receivers(scenario, provider, "AB")
    await scenario.command(
        scenario.mass.players.cmd_set_members(
            _player_of(leader).player_id, [_player_of(member).player_id]
        )
    )
    await scenario.idle()

    with _failing_connections(RESET_IN_SETPEERS, RESET_IN_SETPEERS) as processes:
        task = await _play(scenario, leader)

        assert task.done()
        with pytest.raises(PlayerCommandFailed):
            await task
        await scenario.advance(AIRPLAY_RECONNECT_DELAY)

    assert len(processes) == 2
    assert leader.session is None
    assert member.session is None


@contextmanager
def _failing_connections(*failures: tuple[str, ...]) -> Iterator[list[_Cli]]:
    """
    Let the first connections fail, one for each given failure.

    :param failures: What cliairplay writes to stderr for each of them.
    :return: The processes that were started, in order.
    """
    processes: list[_Cli] = []
    connect = _Cli.start

    async def _start(process: _Cli) -> None:
        processes.append(process)
        if len(processes) > len(failures):
            await connect(process)
            return
        for line in failures[len(processes) - 1]:
            process._lines.put_nowait(line)
        process.end()

    with patch.object(_Cli, "start", _start):
        yield processes


async def _play(scenario: Scenario, protocol: AirPlayPlayer) -> Task[Any]:
    """Start a track on a player, and return the command while the clock stands still."""
    await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
    return await scenario.command(
        scenario.mass.player_queues.play_media(_player_of(protocol).player_id, TEST_TRACK_URI)
    )


def _assert_idle(scenario: Scenario, protocol: AirPlayPlayer) -> None:
    """Assert that neither a player nor its queue plays."""
    player = _player_of(protocol)
    queue = scenario.queue(player.player_id)
    assert queue is not None
    assert queue.state == PlaybackState.IDLE
    assert player.playback_state == PlaybackState.IDLE
    assert protocol.session is None
