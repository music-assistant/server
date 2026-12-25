"""Tests for a Snapcast leader that leaves its own group."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, call

from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.sync_group.constants import SGP_PREFIX
from tests.common import bind_queue_id, use_queue_id_binding

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.snapcast.provider import SnapCastProvider

# the snapclients of the group the leader owns, by the protocol id of each
CLIENTS = {"ma_leader": "leader", "ma_member": "member", "ma_other": "other"}
LEADER_PLAYER_ID = "pl_leader"
# the sync group (a minted player id) plays its stream on the group
SYNC_GROUP_ID = "pl0123456789ab"
STREAM_ID = "music-stream"
# the leader steps out to the default stream, the clients that stay keep the stream
LEADER_STEPS_OUT = call(
    target_player_id="ma_leader", target_stream_id="default", others_stream_id=STREAM_ID
)


def _leader(*, sync_group: bool = False) -> tuple[SnapCastPlayer, MagicMock]:
    """
    Return the leader of a snapcast group of three clients, and its provider.

    :param sync_group: The group plays the stream of a sync group, else of the leader's own queue.
    """
    player = SnapCastPlayer.__new__(SnapCastPlayer)
    player._protocol_id = "ma_leader"
    player._state_update_lock = asyncio.Lock()
    player._process_snapcast_client_state = AsyncMock(return_value=False)  # type: ignore[method-assign]
    group = MagicMock(clients=list(CLIENTS.values()), stream=STREAM_ID)
    provider = MagicMock()
    provider.ensure_player_owned_group = AsyncMock(return_value=group)
    provider.isolate_player_to_dedicated_group = AsyncMock()
    provider._get_ma_id.side_effect = {client: ma_id for ma_id, client in CLIENTS.items()}.get
    player._provider = cast("SnapCastProvider", provider)
    mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    mass.players.get_player.side_effect = {
        SYNC_GROUP_ID: MagicMock(own_protocol=MagicMock(protocol_id=f"{SGP_PREFIX}abc")),
        LEADER_PLAYER_ID: MagicMock(own_protocol=MagicMock(protocol_id="ma_leader")),
    }.get
    source_id = SYNC_GROUP_ID if sync_group else bind_queue_id(mass.player_queues, LEADER_PLAYER_ID)
    provider.get_snap_ma_stream.return_value = SimpleNamespace(
        media=SimpleNamespace(source_id=source_id)
    )
    player.mass = cast("MusicAssistant", mass)
    return player, provider


async def test_a_leader_that_leaves_its_own_group_keeps_the_stream_for_the_others() -> None:
    """The leader of an ad-hoc group leaves; the clients that stay keep its stream."""
    player, provider = _leader()

    await player.set_members(player_ids_to_remove=["ma_leader"])

    assert provider.isolate_player_to_dedicated_group.await_args_list == [LEADER_STEPS_OUT]


async def test_a_client_removed_with_the_leader_goes_to_the_default_stream() -> None:
    """A client removed along with the leader leaves the stream; the one that stays keeps it."""
    player, provider = _leader()

    await player.set_members(player_ids_to_remove=["ma_leader", "ma_other"])

    assert provider.isolate_player_to_dedicated_group.await_args_list == [
        call("ma_other", target_stream_id="default"),
        LEADER_STEPS_OUT,
    ]


async def test_leaving_a_sync_group_keeps_its_other_members_together() -> None:
    """The leader steps out of the session of a sync group; its other clients keep the stream."""
    player, provider = _leader(sync_group=True)

    await player.set_members(player_ids_to_remove=["ma_leader"])

    assert provider.isolate_player_to_dedicated_group.await_args_list == [LEADER_STEPS_OUT]
