"""Tests for a Sendspin play_media that waits for the outgoing playback while its player moves."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryServerPairingStore
from aiosendspin.server import SendspinServer
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.player import SendspinPlayer

if TYPE_CHECKING:
    from aiosendspin.server.client import SendspinClient


@pytest.fixture
async def server() -> AsyncGenerator[SendspinServer]:
    """Run the test with a Sendspin server, closed when the test ends."""
    sendspin_server = SendspinServer(
        asyncio.get_running_loop(),
        Identity.generate(),
        "test",
        pairing_store=InMemoryServerPairingStore(),
    )
    yield sendspin_server
    await sendspin_server.close()


def _player(
    client: SendspinClient,
) -> tuple[SendspinPlayer, Mock, asyncio.Event, asyncio.Event]:
    """
    Build a real (but un-__init__'d) SendspinPlayer for a client.

    Cancelling its playback waits until the test lets the outgoing playback finish.

    :param client: The Sendspin client of the player.
    :return: The player, its playback session, the event set once the cancel is awaited,
        and the event to set to let the cancel finish.
    """
    cancel_entered = asyncio.Event()
    cleanup_done = asyncio.Event()
    player = object.__new__(SendspinPlayer)
    player._protocol_id = client.client_id
    player.logger = Mock()
    player.api = client

    async def cancel(*_args: object, **_kwargs: object) -> None:
        cancel_entered.set()
        await cleanup_done.wait()

    def start(_media: PlayerMedia) -> None:
        # what SendspinPlaybackSession._create_push_stream does once the playback task runs
        client.group.start_stream()

    session = Mock(cancel=AsyncMock(side_effect=cancel), start=AsyncMock(side_effect=start))
    player.playback_session = session
    player._get_cast_bridge_manager = Mock(return_value=None)  # type: ignore[method-assign]
    player._player = SimpleNamespace(  # type: ignore[assignment]
        current_media=None, playback_state=PlaybackState.PLAYING
    )
    player.update_state = Mock()  # type: ignore[method-assign,misc]
    player._publish_source_controls = Mock()  # type: ignore[method-assign]
    player._schedule_membership_sync = Mock()  # type: ignore[method-assign]
    player.mass = Mock(create_task=Mock(side_effect=lambda coro, **_kwargs: coro.close()))
    client.add_event_listener(player.event_cb)
    return player, session, cancel_entered, cleanup_done


async def _play_media(player: SendspinPlayer, uri: str) -> None:
    with (
        patch.object(SendspinPlayer, "synced_to", new_callable=PropertyMock, return_value=None),
        patch.object(SendspinPlayer, "display_name", new_callable=PropertyMock, return_value="A"),
    ):
        await SendspinPlayer.play_media(
            player, PlayerMedia(uri=uri, media_type=MediaType.TRACK, title=uri)
        )


async def test_track_change_waiting_for_cleanup_does_not_start_in_the_group_it_moved_to(
    server: SendspinServer,
) -> None:
    """A move into another playing group leaves that group's stream alone."""
    client_a = server.get_or_create_client("a")
    group_a = client_a.group
    group_b = server.get_or_create_client("b").group
    group_a.start_stream()
    stream_b = group_b.start_stream()
    player_a, session_a, cancel_entered, cleanup_done = _player(client_a)

    call = asyncio.create_task(_play_media(player_a, "track-2"))
    await cancel_entered.wait()
    # the steps of a switch from A's controller into B's playing group
    await group_a.remove_client(client_a)
    await group_b.add_client(client_a)
    assert client_a.group is group_b
    assert not stream_b.is_stopped
    cleanup_done.set()
    await call

    assert not stream_b.is_stopped
    session_a.start.assert_not_awaited()


async def test_track_change_on_an_unchanged_group_starts(server: SendspinServer) -> None:
    """Without a move the replacement track starts once the outgoing playback is cleaned up."""
    client_a = server.get_or_create_client("a")
    client_a.group.start_stream()
    player_a, session_a, cancel_entered, cleanup_done = _player(client_a)

    call = asyncio.create_task(_play_media(player_a, "track-2"))
    await cancel_entered.wait()
    cleanup_done.set()
    await call

    session_a.start.assert_awaited_once()
