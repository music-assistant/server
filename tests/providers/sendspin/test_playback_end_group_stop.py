"""
Tests for the group stop when a Sendspin playback ends without a successor (support#7204).

A stopped push stream leaves the Sendspin group playing, and its players copy that state. A
playback that fails, or whose leader leaves the group, has nobody to take the group over, so
it stops the group itself. A cancel for new media, a seek or a stop leaves the group to its
caller, which starts the next stream or stops the group itself.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.providers.sendspin.test_per_track_playback import (
    _chunks,
    _media,
    _player,
    _real_sleep,
    _session,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
    from tests.providers.sendspin.test_per_track_playback import _FakePushStream


async def _source_that_plays_on() -> AsyncIterator[bytes]:
    async for chunk in _chunks(3):
        yield chunk
    await asyncio.Event().wait()


async def _source_that_fails() -> AsyncIterator[bytes]:
    async for chunk in _chunks(3):
        yield chunk
    raise OSError("Timeout while contacting DNS servers")


def _grouped_player(*, other_stream_started: bool = False) -> MagicMock:
    """
    Build a leader whose group the session streams to.

    :param other_stream_started: Whether another playback started a stream on the group.
    """
    player = _player()
    player.provider.server_api.allow_noncompliant_clients = False
    player.api.group.has_active_stream = other_stream_started
    return player


async def _start_playing(
    monkeypatch: pytest.MonkeyPatch, player: MagicMock
) -> tuple[SendspinPlaybackSession, _FakePushStream]:
    """Start a session and wait until it committed audio."""
    session, push_stream = _session(monkeypatch, player)
    await session.start(_media("item-1"))
    while push_stream._commits == 0:
        await _real_sleep(0)
    return session, push_stream


@pytest.mark.parametrize("other_stream_started", [False, True], ids=["alone", "taken over"])
async def test_a_playback_whose_source_fails_stops_its_group(
    monkeypatch: pytest.MonkeyPatch, other_stream_started: bool
) -> None:
    """The group of a failed playback stops where it stood, unless another stream took it."""
    player = _grouped_player(other_stream_started=other_stream_started)
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: _source_that_fails()
    group_stop = cast("AsyncMock", player.api.group.stop)
    session, _ = await _start_playing(monkeypatch, player)
    playback = session.playback_task
    assert playback is not None

    with pytest.raises(OSError, match="DNS"):
        await playback

    if other_stream_started:
        group_stop.assert_not_awaited()
    else:
        group_stop.assert_awaited_once_with(keep_progress=True)


async def test_a_playback_whose_leader_left_the_group_stops_that_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The group a leader left behind stops, and the group the leader is in now is left alone.

    Leaving the group moves the leader to a group of its own and cancels its playback.
    """
    player = _grouped_player()
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: _source_that_plays_on()
    session, _ = await _start_playing(monkeypatch, player)
    left_group = player.api.group
    player.api.group = MagicMock(stop=AsyncMock())

    await session.cancel("group changed")

    cast("AsyncMock", left_group.stop).assert_awaited_once_with(keep_progress=True)
    cast("AsyncMock", player.api.group.stop).assert_not_awaited()


@pytest.mark.parametrize(
    ("reason", "keep_stream"),
    [("new media requested", True), ("stop command", False)],
    ids=["new media", "stop"],
)
async def test_a_playback_cancelled_on_its_group_leaves_the_group_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, reason: str, keep_stream: bool
) -> None:
    """New media starts the next stream on the group, and a stop stops the group itself."""
    player = _grouped_player()
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: _source_that_plays_on()
    session, _ = await _start_playing(monkeypatch, player)

    await session.cancel(reason, keep_stream=keep_stream)

    assert session.playback_task is None
    cast("AsyncMock", player.api.group.stop).assert_not_awaited()
