"""Tests for the Sendspin clients that render no audio."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.sendspin.provider import SendspinProvider

DISPLAY_ROLES = ["controller@v1", "metadata@v1", "artwork@v1"]


def _provider(roles: dict[str, list[str]]) -> SendspinProvider:
    """Return a provider whose connected clients negotiated the given roles."""
    provider = SendspinProvider.__new__(SendspinProvider)
    provider._virtual_players = {}
    provider._multi_channel_speakers = {}
    provider.server_api = MagicMock()
    provider.server_api.get_client.side_effect = lambda client_id: (
        MagicMock(client_id=client_id, negotiated_role_ids=roles[client_id])
        if client_id in roles
        else None
    )
    return provider


@pytest.mark.parametrize(
    ("negotiated_role_ids", "silent"),
    [
        (["player@v1", "metadata@v1"], False),
        (["player@_bridge"], False),
        (DISPLAY_ROLES, True),
        (["visualizer@v1"], True),
        (["visualizer@_bridge"], True),
    ],
)
def test_only_a_client_with_the_player_role_renders_audio(
    negotiated_role_ids: list[str], silent: bool
) -> None:
    """A display or a visualizer renders no audio, a speaker or a bridged speaker does."""
    provider = _provider({"client": negotiated_role_ids})

    assert provider.is_silent_client("client") is silent


async def test_a_display_that_follows_a_speaker_is_no_member_of_its_playback_session() -> None:
    """A display in the group of a speaker shows what plays but gets no output of its own."""
    provider = _provider({"bedroom": ["player@v1"], "screen": DISPLAY_ROLES})
    speaker = MagicMock()
    speaker.protocol_id = "bedroom"
    speaker.provider = provider
    speaker._attr_group_members = []
    speaker.playback_session.sync_members = AsyncMock()
    group = speaker.api.group
    group.clients = [provider.server_api.get_client(c) for c in ("bedroom", "screen")]

    await SendspinPlayer._sync_membership_from_group(speaker, group)

    assert speaker._attr_group_members == ["bedroom", "screen"]
    speaker.playback_session.sync_members.assert_awaited_once_with(set())
