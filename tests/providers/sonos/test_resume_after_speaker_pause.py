"""
Tests for a Sonos speaker that plays again at the speaker itself after a pause in a stream.

A track that is served neither as a file nor as HLS is a stream the speaker can not ask a part of. Told to play on at the
speaker itself after a pause in it, the speaker asks for the track again, drops the answer and
moves on to the next track. That second request has the track loaded again where it was paused.
"""

from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from music_assistant_models.enums import MediaType
from music_assistant_models.queue_item import QueueItem

from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_player import _connected_player, _scheduled_tasks

QUEUE_ID = "queue1"
ITEM_ID = "track1"
GENERATION = 3


def _paused_speaker(
    state: str = "PAUSED",
    position: float = 42.6,
    seek_position: int = 0,
    playback_speed: float = 1.0,
    current_item_id: str = ITEM_ID,
    reported_item_id: str = ITEM_ID,
    served_as_file: bool = False,
    media_type: MediaType = MediaType.TRACK,
) -> tuple[SonosPlayer, MagicMock, list[Coroutine[Any, Any, None]]]:
    """
    Create a speaker that leads its group and plays a cloud queue, paused in one of its items.

    :param state: The playback state the speaker reports: PAUSED, BUFFERING or PLAYING.
    :param position: The position the speaker reports in the stream of the item.
    :param seek_position: The position in the item its stream started at.
    :param playback_speed: The playback speed of the queue.
    :param current_item_id: The item the MA queue plays now.
    :param reported_item_id: The item the speaker's playback status names.
    :param served_as_file: Whether the items are served to the speaker in parts: as a file or
        as HLS.
    :param media_type: The media type of the item the MA queue plays now.
    :return: The speaker, its mocked mass and the coroutines it scheduled.
    """
    player, mass, client = _connected_player()
    player._cache = {}
    player._attr_name = "Kitchen"
    player._config = MagicMock()
    player._config.name = None
    client.player.is_coordinator = True
    player.cloud_queue_id = QUEUE_ID
    player.cloud_queue_item_generation = GENERATION
    queue_item = QueueItem(
        queue_id=QUEUE_ID, queue_item_id=current_item_id, name=current_item_id, duration=180
    )
    queue_item.streamdetails = MagicMock(seek_position=seek_position, media_type=media_type)
    mass.player_queues.current_play_start.return_value = seek_position
    mass.player_queues.get.side_effect = lambda queue_id: (
        MagicMock(current_item=queue_item, playback_speed=playback_speed)
        if queue_id == QUEUE_ID
        else None
    )
    mass.player_queues.play_index = AsyncMock()
    mass.streams.pauses_in_place.return_value = served_as_file

    @asynccontextmanager
    async def _lock(_player_id: str) -> AsyncIterator[None]:
        yield

    mass.players.get_group_and_player_lock = _lock
    group = client.player.group
    group.playback_item_id = player.wire_item_id(reported_item_id)
    group.playback_state = SonosPlayBackState(f"PLAYBACK_STATE_{state}")
    group.position = position
    return player, mass, _scheduled_tasks(mass)


def _ask_twice(player: SonosPlayer, queue_item_id: str = ITEM_ID) -> None:
    """Let the speaker fetch the audio of a queue position, and then fetch it again."""
    player.on_queue_position_served(1, queue_item_id)
    player.on_queue_position_served(1, queue_item_id)


@pytest.mark.parametrize("state", ["PAUSED", "BUFFERING"])
async def test_an_item_asked_again_while_paused_in_it_is_loaded_again_where_it_was_paused(
    state: str,
) -> None:
    """The item the speaker asks for again while paused or buffering in it plays on from there."""
    player, mass, scheduled = _paused_speaker(state=state)

    _ask_twice(player)

    assert len(scheduled) == 1
    await scheduled[0]
    mass.player_queues.play_index.assert_awaited_once_with(QUEUE_ID, ITEM_ID, 42)


async def test_the_position_counts_from_the_start_of_the_item_at_the_speed_of_the_queue() -> None:
    """The seek position the stream started at is added to the stream position times the speed."""
    player, mass, scheduled = _paused_speaker(position=10.9, seek_position=30, playback_speed=1.5)

    _ask_twice(player)

    await scheduled[0]
    # 30 + 10.9 * 1.5 = 46.35
    mass.player_queues.play_index.assert_awaited_once_with(QUEUE_ID, ITEM_ID, 46)


async def test_the_position_counts_from_the_start_of_the_play_the_speaker_is_paused_in() -> None:
    """The repeat that loaded from the start does not move the start of the play from 30 s."""
    player, mass, scheduled = _paused_speaker(position=10.9, seek_position=0)
    mass.player_queues.current_play_start.return_value = 30

    _ask_twice(player)

    await scheduled[0]
    mass.player_queues.play_index.assert_awaited_once_with(QUEUE_ID, ITEM_ID, 40)
    mass.player_queues.current_play_start.assert_called_with(QUEUE_ID)


def test_the_first_request_for_an_item_loads_nothing() -> None:
    """A speaker that fetches a position for the first time just plays what it got."""
    player, _, scheduled = _paused_speaker()

    player.on_queue_position_served(1, ITEM_ID)

    assert not scheduled


def test_a_speaker_that_plays_its_track_is_left_alone() -> None:
    """A speaker that reads PLAYING fetched a repeat of the track it plays ahead."""
    player, _, scheduled = _paused_speaker(state="PLAYING")

    _ask_twice(player)

    assert not scheduled


def test_an_item_served_in_parts_is_resumed_by_the_speaker_itself() -> None:
    """A speaker asks for the rest of a file or HLS stream it was paused in by itself."""
    player, _, scheduled = _paused_speaker(served_as_file=True)

    _ask_twice(player)

    assert not scheduled


def test_an_item_that_is_not_the_one_the_queue_plays_is_not_loaded() -> None:
    """
    An item the queue does not play now is asked again as it is, whatever the speaker reports.

    Such as the track before, right after a skip back at the speaker that the queue has not
    followed yet.
    """
    player, _, scheduled = _paused_speaker(current_item_id="track2")

    _ask_twice(player)

    assert not scheduled


def test_an_item_the_speaker_does_not_report_paused_in_is_not_loaded() -> None:
    """A speaker whose status names another item is not paused in the item it asks for."""
    player, _, scheduled = _paused_speaker(reported_item_id="track2")

    _ask_twice(player)

    assert not scheduled


def test_another_item_at_a_position_served_before_is_not_asked_again() -> None:
    """A position that held another item before, as after a queue edit, is a first request."""
    player, _, scheduled = _paused_speaker()

    player.on_queue_position_served(1, "track0")
    player.on_queue_position_served(1, ITEM_ID)

    assert not scheduled


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.AUDIO_SOURCE])
def test_a_radio_station_or_live_source_keeps_its_own_restart(media_type: MediaType) -> None:
    """An item without an end is not loaded again at a position."""
    player, _, scheduled = _paused_speaker(media_type=media_type)

    _ask_twice(player)

    assert not scheduled


@pytest.mark.parametrize("state", ["not_connected", "not_the_coordinator"])
def test_a_speaker_that_does_not_lead_its_group_or_is_gone_loads_nothing(state: str) -> None:
    """Only the connected speaker that leads its group plays the cloud queue."""
    player, _, scheduled = _paused_speaker()
    if state == "not_connected":
        player.connected = False
    else:
        cast("MagicMock", player.client).player.is_coordinator = False

    _ask_twice(player)

    assert not scheduled


@pytest.mark.parametrize("loaded_as", ["_flow_media", "_stream_media"])
def test_the_one_item_of_a_flow_stream_or_stream_item_keeps_its_own_resume(
    loaded_as: str,
) -> None:
    """A flow stream or stream item is loaded anew once the speaker plays again by itself."""
    player, _, scheduled = _paused_speaker()
    setattr(player, loaded_as, MagicMock())

    _ask_twice(player)

    assert not scheduled


@pytest.mark.parametrize("change", ["loaded_anew", "let_go"])
async def test_the_reload_leaves_a_cloud_queue_that_changed_before_it_got_the_lock(
    change: str,
) -> None:
    """A command that held the lock first loaded the cloud queue anew or let it go."""
    player, mass, scheduled = _paused_speaker()
    _ask_twice(player)

    if change == "loaded_anew":
        player.cloud_queue_item_generation += 1
    else:
        player.cloud_queue_id = None
    await scheduled[0]

    mass.player_queues.play_index.assert_not_awaited()
