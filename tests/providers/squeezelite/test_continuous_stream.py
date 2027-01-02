"""Tests for what a squeezelite player shows while it plays a queue as one continuous stream."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest
from aioslimproto.models import EventType as SlimEventType
from aioslimproto.models import SlimEvent
from music_assistant_models.enums import QueueOption
from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod

from .test_grouping import KITCHEN, _player_id, _squeezelite, _stop
from .test_live_source import _hold_media, _position

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from music_assistant.providers.squeezelite.player import SqueezelitePlayer
    from tests.scenarios.harness import Scenario

TRACK_URIS = ("test://track/0_0_0", "test://track/0_0_1")
TITLES = ("Test Track 0 - 0 - 0", "Test Track 0 - 0 - 1")


@pytest.mark.parametrize("kind", ["alone", "sync_group"])
async def test_the_client_shows_each_track_of_a_continuous_stream(
    scenario: Scenario, kind: str
) -> None:
    """
    The client shows the track that plays, with its length and the position in it.

    :param kind: A squeezelite player, or a Sync Group of one.
    """
    protocol = await _kitchen(scenario, PlaybackMethod.CONTINUOUS)
    player_id = _player_id(protocol)
    if kind == "sync_group":
        group = await scenario.mass.players.create_group_player("sync_group", "Group", [player_id])
        await scenario.idle()
        player_id = group.player_id

    await _play_two_tracks(scenario, player_id)
    _heartbeat(protocol, 5)
    await scenario.advance(2)
    _assert_shows(protocol, TITLES[0])
    assert _position(scenario, protocol) == pytest.approx(7, abs=1)

    _heartbeat(protocol, 65)
    await scenario.advance(2)
    _assert_shows(protocol, TITLES[1])
    assert _position(scenario, protocol) == pytest.approx(7, abs=1)
    await _stop(scenario, player_id)


@pytest.mark.parametrize("command", ["seek", "start_over"])
async def test_a_track_that_starts_again_is_shown_again(scenario: Scenario, command: str) -> None:
    """A seek or a restart gives the client a new stream of the track it already showed."""
    protocol = await _kitchen(scenario, PlaybackMethod.CONTINUOUS)
    player_id = _player_id(protocol)
    await _play_two_tracks(scenario, player_id)
    _heartbeat(protocol, 5)
    await scenario.advance(2)
    held = protocol.client.current_media
    assert held is not None

    queues = scenario.mass.player_queues
    await scenario.command(
        queues.seek(player_id, 30) if command == "seek" else queues.play_index(player_id, 0)
    )
    await scenario.advance(2)

    shown = protocol.client.current_media
    assert shown is not None
    assert shown.url != held.url
    _assert_shows(protocol, TITLES[0])
    await _stop(scenario, player_id)


async def test_the_next_track_a_client_holds_keeps_its_own_details(scenario: Scenario) -> None:
    """A client that gets a stream per track holds the next one while the first still plays."""
    protocol = await _kitchen(scenario, PlaybackMethod.PLAYER_QUEUE)
    player_id = _player_id(protocol)
    await scenario.play(player_id, TRACK_URIS[0])
    queue = scenario.queue(player_id)
    assert queue is not None
    await scenario.command(
        scenario.mass.player_queues.play_media(player_id, TRACK_URIS[1], option=QueueOption.ADD)
    )
    queue_data = scenario.mass.player_queues.queue_data(queue.queue_id)
    first, second = queue_data.items
    player = protocol.player
    assert player is not None
    next_media = player.queue_item_media(queue, second)
    await protocol.enqueue_next_media(replace(next_media, queue_session_id=queue_data.session_id))
    _assert_shows(protocol, TITLES[1])

    assert queue.current_item is first
    protocol.on_player_media_updated()
    await scenario.settle()

    _assert_shows(protocol, TITLES[1])
    await _stop(scenario, player_id)


async def _kitchen(scenario: Scenario, method: PlaybackMethod) -> SqueezelitePlayer:
    """Connect a squeezelite player that plays a queue with the given method."""
    await scenario.add_provider("squeezelite")
    protocol = await _squeezelite(scenario, KITCHEN, "Kitchen")
    _hold_media(protocol)
    scenario.mass.config.set_protocol_value(
        protocol.protocol_id, CONF_PLAYBACK_METHOD, method.value
    )
    await scenario.advance(20)
    return protocol


async def _play_two_tracks(scenario: Scenario, player_id: str) -> None:
    """Play two tracks of 60 s as one stream, of which the first was streamed in full."""
    await scenario.play(player_id, TRACK_URIS[0])
    await scenario.command(
        scenario.mass.player_queues.play_media(player_id, TRACK_URIS[1], option=QueueOption.ADD)
    )
    queue = scenario.queue(player_id)
    assert queue is not None
    queue_data = scenario.mass.player_queues.queue_data(queue.queue_id)
    # no audio is streamed here: this is what the stream server books while it serves the stream
    queue.flow_mode = True
    queue_data.flow_mode_stream_log = [
        PlayLogEntry(queue_data.items[0].queue_item_id, seconds_streamed=60),
        PlayLogEntry(queue_data.items[1].queue_item_id),
    ]


def _heartbeat(protocol: SqueezelitePlayer, position: int) -> None:
    """Let the client report its position in the stream."""
    cast("MagicMock", protocol.client).elapsed_seconds = position
    protocol.handle_slim_event(
        SlimEvent(type=SlimEventType.PLAYER_HEARTBEAT, player_id=protocol.protocol_id)
    )


def _assert_shows(protocol: SqueezelitePlayer, title: str) -> None:
    """Check that the client shows a track of the test provider, with its artist and cover."""
    shown = protocol.client.current_media
    assert shown is not None
    metadata = shown.metadata
    assert title in str(metadata.get("title")), metadata
    assert "Test Artist" in str(metadata.get("artist"))
    assert "/imageproxy/" in str(metadata.get("image_url"))
    assert metadata.get("duration") == 60
