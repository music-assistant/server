"""Tests for the Sendspin group leader switch with a visualizer next in line (support#7029)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from music_assistant.providers.sendspin import player as player_module
from music_assistant.providers.sendspin.player import SendspinPlayer, SendspinVisualizerPlayer

if TYPE_CHECKING:
    import pytest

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


def test_a_member_reports_the_live_group_right_after_a_handover() -> None:
    """
    A member that inherited the session reports its group at once, leader first.

    Its group_members only follows the group a moment later, while a group player
    that just handed the session over checks straight away which members it reaches.
    """
    badkamer = MagicMock()
    badkamer._attr_group_members = []
    badkamer.provider.multi_channel_player_of.return_value = None
    badkamer.api.group.clients = _clients("hue", "badkamer", "living")

    live = SendspinPlayer.live_session_members.fget(badkamer)  # type: ignore[attr-defined]

    assert live == ["badkamer", "hue", "living"]
