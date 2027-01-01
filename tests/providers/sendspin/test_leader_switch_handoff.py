"""
Tests for the Sendspin group leader that hands its session over when it leaves its group.

The cases with a visualizer next in line come from support#7029.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.providers.sendspin import player as player_module
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from music_assistant.providers.sendspin.player import SendspinPlayer, SendspinVisualizerPlayer
from tests.providers.sendspin.test_per_track_playback import (
    _T0,
    _chunks,
    _media,
    _next_item_in,
    _player,
    _session,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# the queue item a player shows, its elapsed time and when that was last updated
type _Report = tuple[str | None, float | None, float | None]

_ROLES = {"living": ["player@v1"], "hue": ["visualizer@v1"], "badkamer": ["player@v1"]}


def _clients(*client_ids: str) -> list[MagicMock]:
    """Build Sendspin clients with the negotiated roles of the reported setup."""
    return [
        MagicMock(client_id=client_id, negotiated_role_ids=_ROLES[client_id])
        for client_id in client_ids
    ]


async def test_leader_hands_session_to_first_player_after_a_visualizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A visualizer next in line is skipped so the session goes to the next audio player."""
    monkeypatch.setattr(player_module, "SendspinPlaybackSession", MagicMock())
    leader = MagicMock()
    leader.protocol_id = "living"
    leader.playback_session.playback_task.done.return_value = False
    leader.playback_session.transfer_to = AsyncMock()
    leader.api.group.remove_client = AsyncMock()
    leader.api.group.clients = _clients("living", "hue", "badkamer")
    session = leader.playback_session
    badkamer = MagicMock(spec=SendspinPlayer)
    players = {"living": leader, "hue": MagicMock(spec=SendspinVisualizerPlayer)}
    players["badkamer"] = badkamer
    leader.provider.get_protocol.side_effect = lambda player_id, *_a, **_kw: players[player_id]
    leader.provider.layout_owner.side_effect = leader.provider.get_protocol.side_effect
    leader.provider.multi_channel_player_of.return_value = None

    await SendspinPlayer.set_members(leader, player_ids_to_remove=["living"])

    session.transfer_to.assert_awaited_once_with(badkamer)
    assert badkamer.playback_session is session


async def test_audio_player_leads_a_group_where_a_visualizer_comes_first() -> None:
    """The player that inherited the session keeps feeding the visualizer ahead of it."""
    badkamer = MagicMock()
    badkamer.protocol_id = "badkamer"
    badkamer._attr_group_members = []
    badkamer.playback_session.sync_members = AsyncMock()
    badkamer.provider.multi_channel_player_of.return_value = None
    badkamer.provider.is_silent_client.return_value = False
    group = badkamer.api.group
    group.clients = _clients("hue", "badkamer")

    await SendspinPlayer._sync_membership_from_group(badkamer, group)

    assert badkamer._attr_group_members == ["badkamer", "hue"]
    badkamer.playback_session.sync_members.assert_awaited_once_with({"hue"})


async def test_a_member_that_joined_late_reports_the_position_of_the_session_it_takes_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new owner reports where the session is, not what it played before it joined."""
    member = _sendspin_player("badkamer")
    # what it played on its own until it joined, two minutes in
    member._attr_elapsed_time = 120.0
    member._attr_elapsed_time_last_updated = 1_000.0

    owner_reported, member_reports = await _leave_the_group_while_playing(
        monkeypatch, member, timer="sendspin_first_heard_", now_us=lambda _session: _T0 + 250_000
    )

    assert owner_reported[0] == "item-1"
    assert owner_reported[1] == pytest.approx(0.25)
    assert member_reports == owner_reported


async def test_the_new_owner_reports_the_position_in_the_second_item_of_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a later item of the session, the new owner reports that item's position."""
    member = _sendspin_player("badkamer")
    # its own position from before the session started
    member._attr_elapsed_time = 0.0
    member._attr_elapsed_time_last_updated = 1_000.0

    owner_reported, member_reports = await _leave_the_group_while_playing(
        monkeypatch,
        member,
        timer="sendspin_item_start_",
        now_us=lambda session: cast("int", session.item_start_us("item-2", _T0)) + 50_000,
    )

    # 0.35 s into the session audio, 0.05 s into its second item
    assert owner_reported[0] == "item-2"
    assert owner_reported[1] == pytest.approx(0.05)
    assert member_reports == owner_reported


async def test_the_leader_that_hands_its_session_over_shows_none_of_its_items() -> None:
    """The old leader shows no item of the session, which a queue would take as playing."""
    leader = _player_reporting_its_position("living")
    leader._attr_current_media = _media("item-1")
    member = _player_reporting_its_position("badkamer")

    await SendspinPlaybackSession(leader).transfer_to(member)

    assert member.current_media == _media("item-1")
    assert leader.current_media is None


def _player_reporting_its_position(protocol_id: str) -> MagicMock:
    """Build a player that reports the elapsed time its session writes."""
    player = _player()
    player.protocol_id = protocol_id
    type(player).elapsed_time = property(lambda self: self._attr_elapsed_time)
    type(player).elapsed_time_last_updated = property(
        lambda self: self._attr_elapsed_time_last_updated
    )
    return player


def _sendspin_player(protocol_id: str) -> MagicMock:
    """Build a Sendspin player that can take a session over."""
    player = _player_reporting_its_position(protocol_id)
    player.follow_session_sample_rate = AsyncMock()
    player.__class__ = SendspinPlayer  # type: ignore[assignment]
    return player


def _report_of(player: MagicMock) -> _Report:
    """Return the item a player shows and the position it reports."""
    media = player.current_media
    return (
        media.queue_item_id if media else None,
        player.elapsed_time,
        player.elapsed_time_last_updated,
    )


async def _leave_the_group_while_playing(
    monkeypatch: pytest.MonkeyPatch,
    member: MagicMock,
    timer: str,
    now_us: Callable[[SendspinPlaybackSession], int],
) -> tuple[_Report, _Report]:
    """
    Have the leader report its position while it plays two items, then leave its group.

    :param member: The member that takes the session over.
    :param timer: The task id prefix of the timeline timer that reports the position.
    :param now_us: The clock time at which that timer fires, from the session.
    :return: What the leader reported last, and what the member reports right after the switch.
    """
    leader = _player_reporting_its_position("living")
    first, second = _media("item-1"), _media("item-2")
    leader._attr_current_media = first
    leader.mass.player_queues.get_next_item.side_effect = _next_item_in(["item-1", "item-2"])
    sources = {"item-1": 3, "item-2": 2}
    leader.mass.streams.get_stream.side_effect = lambda media, *_args, **_kwargs: _chunks(
        sources[media.queue_item_id]
    )
    leader.api.group.remove_client = AsyncMock()
    leader.api.group.clients = _clients("living", "badkamer")
    players = {"living": leader, "badkamer": member}
    leader.provider.get_protocol.side_effect = lambda player_id, *_a, **_kw: players[player_id]
    leader.provider.layout_owner.side_effect = leader.provider.get_protocol.side_effect
    leader.provider.multi_channel_player_of.return_value = None
    leader.provider.get_client_session_format = AsyncMock(return_value=None)
    session, push_stream = _session(monkeypatch, leader)
    leader.playback_session = session
    reports: list[_Report] = []

    async def _report_then_leave(_self: SendspinPlaybackSession) -> None:
        call_later = cast("MagicMock", leader.mass.call_later)
        report = next(
            call.args[1]
            for call in reversed(call_later.call_args_list)
            if call.kwargs["task_id"].startswith(timer)
        )
        push_stream.now = now_us(_self)
        await report()
        reports.append(_report_of(leader))
        # the leader leaves before any next timeline update
        await SendspinPlayer.set_members(leader, player_ids_to_remove=["living"])
        reports.append(_report_of(member))

    monkeypatch.setattr(SendspinPlaybackSession, "_wait_for_buffer_drain", _report_then_leave)
    assert session.set_next_media(second)
    session.playback_task = asyncio.create_task(session._run_playback(first))
    await session.playback_task
    assert member.playback_session is session
    owner_reported, member_reports = reports
    return owner_reported, member_reports
