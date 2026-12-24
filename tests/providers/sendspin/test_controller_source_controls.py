"""Tests for the controller commands and ordering a Sendspin player takes from a source."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiosendspin.models import MediaCommand
from aiosendspin.models.types import RepeatMode as SendspinRepeatMode
from music_assistant_models.enums import RepeatMode
from music_assistant_models.player import PlayerSource

from music_assistant.controllers.players import PlayerController
from music_assistant.providers.sendspin.player import SUPPORTED_GROUP_COMMANDS, SendspinPlayer


def _leader_player(owner: SimpleNamespace, groups: dict[str, SimpleNamespace]) -> MagicMock:
    """Return a mocked Sendspin group leader that plays for an owner."""
    player = MagicMock()
    player.protocol_id = "client"
    player._content_takeover_pending = False
    player.provider.multi_channel_player_of.return_value = None
    player.api.group.clients = [
        SimpleNamespace(client_id="client", negotiated_role_ids=["player@v1"])
    ]
    player.player = owner
    player.mass.players.get_active_queue.return_value = None
    player.mass.players.get_player = groups.get
    player.mass.players.get_playback_owner = partial(
        PlayerController.get_playback_owner, player.mass.players
    )
    for name in (
        "_playback_owner",
        "_active_queue_or_source",
        "_publish_source_controls",
        "_publish_repeat_shuffle",
    ):
        setattr(player, name, partial(getattr(SendspinPlayer, name), player))
    player._repeat_shuffle = SendspinPlayer._repeat_shuffle
    return player


def _app_source() -> PlayerSource:
    """Return an app source that handles repeat and shuffle."""
    return PlayerSource(
        id="source://app",
        name="App",
        can_shuffle=True,
        can_repeat=True,
        shuffle_enabled=True,
        repeat_mode=RepeatMode.ALL,
    )


def test_group_member_follows_the_controls_of_its_groups_source() -> None:
    """Only the controls a source can handle are offered, and its ordering is shown."""
    source = _app_source()
    group = SimpleNamespace(
        player_id="group", active_source=source.id, source_list=[source], synced_to=None
    )
    member = SimpleNamespace(player_id="member", synced_to=None, active_group="group")
    player = _leader_player(member, {"group": group})

    SendspinPlayer.on_player_updated(player, "group")

    player._controller_role.set_supported_commands.assert_called_once_with(
        [
            MediaCommand.PLAY,
            MediaCommand.STOP,
            MediaCommand.REPEAT_OFF,
            MediaCommand.REPEAT_ONE,
            MediaCommand.REPEAT_ALL,
            MediaCommand.SHUFFLE,
            MediaCommand.UNSHUFFLE,
        ]
    )
    player._controller_role.set_repeat.assert_called_once_with(SendspinRepeatMode.ALL)
    player._controller_role.set_shuffle.assert_called_once_with(shuffle=True)


def test_registering_player_offers_its_queue_commands() -> None:
    """A player whose own queue is not loaded yet keeps the queue commands."""
    queue_placeholder = PlayerSource(id="member", name="Music Assistant Queue", passive=False)
    member = SimpleNamespace(
        player_id="member",
        active_source="member",
        source_list=[queue_placeholder],
        synced_to=None,
        active_group=None,
    )
    player = _leader_player(member, {})

    SendspinPlayer.on_player_updated(player, "member")

    player._controller_role.set_supported_commands.assert_called_once_with(SUPPORTED_GROUP_COMMANDS)


def test_leader_publishes_controls_beside_a_multi_channel_speaker() -> None:
    """A speaker of a multi-channel player listed first does not take the controls."""
    source = _app_source()
    member = SimpleNamespace(
        player_id="member",
        active_source=source.id,
        source_list=[source],
        synced_to=None,
        active_group=None,
    )
    player = _leader_player(member, {})
    player.provider.multi_channel_player_of.side_effect = {"speaker": "multi"}.get
    player.api.group.clients.insert(
        0, SimpleNamespace(client_id="speaker", negotiated_role_ids=["player@v1"])
    )

    SendspinPlayer.on_player_updated(player, "member")

    player._controller_role.set_repeat.assert_called_once_with(SendspinRepeatMode.ALL)


async def test_aborted_takeover_publishes_the_controls_it_held_back() -> None:
    """A source change during a takeover that fails reaches the controller."""
    source = _app_source()
    member = SimpleNamespace(
        player_id="member",
        active_source=source.id,
        source_list=[source],
        synced_to=None,
        active_group=None,
    )
    player = _leader_player(member, {})
    player._metadata_generation = 0
    player._metadata_lock = asyncio.Lock()
    player._clear_current_media_metadata = AsyncMock()

    token = await SendspinPlayer.on_group_content_takeover(player)
    SendspinPlayer.on_player_updated(player, "member")
    player._controller_role.set_repeat.assert_not_called()
    await SendspinPlayer.on_group_content_takeover_aborted(player, token)

    player._controller_role.set_repeat.assert_called_once_with(SendspinRepeatMode.ALL)
