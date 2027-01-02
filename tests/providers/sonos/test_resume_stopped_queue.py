"""
Tests for a Sonos speaker that is told to play while it holds nothing.

A stop has the speaker leave its playback session, so its play button finds nothing to play
and the speaker reports that it has no content. The queue that played on it is resumed then.
"""

import contextlib
import logging
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosonos.const import EventType as SonosEventType
from aiosonos.const import PlaybackErrorEvent
from aiosonos.exceptions import CommandTimeout
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_player import (
    _connected_player,
    _report_playing_our_queue,
    _scheduled_tasks,
)

if TYPE_CHECKING:
    from aiosonos.api.models import PlaybackError

QUEUE_ID = "queue1"


def _stopped_speaker(
    state: PlaybackState = PlaybackState.IDLE, items: int = 3
) -> tuple[SonosPlayer, MagicMock, PlayerQueue, list[Coroutine[Any, Any, None]]]:
    """
    Create a speaker that leads its group, with the MA queue that played on it.

    :param state: The playback state of the queue.
    :param items: The number of items in the queue.
    :return: The speaker, its mocked mass, the queue and the coroutines the speaker scheduled.
    """
    player, mass, client = _connected_player()
    client.player.is_coordinator = True
    player._player = MagicMock()
    player._player.name = "Bathroom"
    mass.streams.base_url = "http://192.168.1.10:9097"
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="Bathroom",
        available=True,
        items=items,
        state=state,
    )
    mass.players.get_active_queue.return_value = queue
    mass.player_queues.resume = AsyncMock()

    @asynccontextmanager
    async def _lock(_player_id: str) -> AsyncIterator[None]:
        yield

    mass.players.get_group_and_player_lock = _lock
    return player, mass, queue, _scheduled_tasks(mass)


def _no_content(**fields: object) -> PlaybackErrorEvent:
    """Build the report of a speaker that was told to play while it holds nothing."""
    body = cast(
        "PlaybackError",
        {
            "_objectType": "playbackError",
            "errorCode": "ERROR_PLAYBACK_NO_CONTENT",
            "reason": "ERROR_NO_CONTENT",
            **fields,
        },
    )
    return PlaybackErrorEvent(SonosEventType.PLAYBACK_ERROR, "group1", body)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the records logged at warning level or above."""
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "state", [PlaybackState.IDLE, PlaybackState.PAUSED], ids=["stopped", "stopped_for_a_pause"]
)
async def test_a_speaker_told_to_play_with_nothing_loaded_resumes_the_queue_that_played_on_it(
    caplog: pytest.LogCaptureFixture, state: PlaybackState
) -> None:
    """A speaker stopped by its queue, or stopped to pause it, plays the queue on from there."""
    player, mass, _, scheduled = _stopped_speaker(state=state)

    with caplog.at_level(logging.DEBUG, logger="test.sonos.player"):
        player._on_playback_error(_no_content())
        assert len(scheduled) == 1
        await scheduled[0]

    mass.players.get_active_queue.assert_called_with(player.player)
    mass.player_queues.resume.assert_awaited_once_with(QUEUE_ID)
    assert not _warnings(caplog)
    assert "Bathroom was told to play with nothing loaded, resuming queue Bathroom" in caplog.text


def test_a_queue_that_plays_is_not_resumed(caplog: pytest.LogCaptureFixture) -> None:
    """A queue that plays already is not started again, and the report stays a warning."""
    player, _, _, scheduled = _stopped_speaker(state=PlaybackState.PLAYING)

    with caplog.at_level(logging.DEBUG, logger="test.sonos.player"):
        player._on_playback_error(_no_content())

    assert not scheduled
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("queue", ["empty", "none"])
def test_without_a_queue_to_resume_the_report_stays_a_warning(
    caplog: pytest.LogCaptureFixture, queue: str
) -> None:
    """An empty queue, or none at all as for another source, has nothing to resume."""
    player, mass, _, scheduled = _stopped_speaker(items=0)
    if queue == "none":
        mass.players.get_active_queue.return_value = None

    with caplog.at_level(logging.DEBUG, logger="test.sonos.player"):
        player._on_playback_error(_no_content())

    assert not scheduled
    assert len(_warnings(caplog)) == 1
    assert "Bathroom reported ERROR_PLAYBACK_NO_CONTENT (ERROR_NO_CONTENT) for None" in (
        caplog.text
    )


def test_a_report_about_an_item_resumes_nothing() -> None:
    """A speaker that names an item had something loaded."""
    player, _, _, scheduled = _stopped_speaker()

    player._on_playback_error(_no_content(itemId="abc@3", trackName="Long Run 11"))

    assert not scheduled


def test_another_error_without_an_item_resumes_nothing() -> None:
    """Only the report of a speaker without content resumes the queue."""
    player, _, _, scheduled = _stopped_speaker()

    player._on_playback_error(_no_content(errorCode="ERROR_PLAYBACK_FAILED"))

    assert not scheduled


def test_a_speaker_synced_to_another_leaves_it_to_its_coordinator() -> None:
    """The coordinator plays for the whole group and reports for it."""
    player, mass, _, scheduled = _stopped_speaker()
    client = cast("MagicMock", player.client)
    client.player.is_coordinator = False
    client.player.group.coordinator_id = "coordinator"

    player._on_playback_error(_no_content())

    assert not scheduled
    mass.players.get_active_queue.assert_not_called()


@pytest.mark.parametrize("change", ["started", "emptied", "replaced"])
async def test_the_resume_leaves_a_queue_that_changed_before_it_got_the_lock(change: str) -> None:
    """A command that held the lock first started the queue, emptied it or played another."""
    player, mass, queue, scheduled = _stopped_speaker()
    player._on_playback_error(_no_content())

    if change == "started":
        queue.state = PlaybackState.PLAYING
    elif change == "emptied":
        queue.items = 0
    else:
        mass.players.get_active_queue.return_value = PlayerQueue(
            queue_id="queue2", active=True, display_name="Group", available=True, items=5
        )
    await scheduled[0]

    mass.player_queues.resume.assert_not_awaited()


@pytest.mark.parametrize("answer", ["accepted", "unanswered"])
async def test_a_load_the_speaker_could_not_fetch_is_not_repeated(
    caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    """
    A speaker that can not reach the stream server reports no content for each load.

    It accepts the load when the server refuses the connection, and leaves the load unanswered
    when nothing answers at all. Once it played again, its play button resumes the queue.
    """
    player, mass, _, scheduled = _stopped_speaker()
    client = cast("MagicMock", player.client)
    client.player.is_passive = False
    client.player.group_members = ["sonos_player"]
    client.player.group.active_session_id = "session"
    client.player.group.play_cloud_queue = AsyncMock(
        side_effect=CommandTimeout("loadCloudQueue", 10) if answer == "unanswered" else None
    )
    mass.streams.resolve_stream_url = AsyncMock(return_value="http://ma/single/track1.flac")
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        source_id=QUEUE_ID,
        queue_item_id="track1",
        queue_session_id="session-1",
    )

    with contextlib.suppress(CommandTimeout):
        await player.play_media(media)
    client.player.group.play_cloud_queue.assert_awaited_once()
    # the report on the load can still follow after a stop
    player._forget_queue()
    player._on_playback_error(_no_content())

    assert not scheduled
    assert len(_warnings(caplog)) == 1

    _report_playing_our_queue(client.player.group, cast("str", player.wire_item_id("track1")))
    player.update_attributes()
    player._forget_queue()
    player._on_playback_error(_no_content())

    assert len(scheduled) == 1
    await scheduled[0]
    mass.player_queues.resume.assert_awaited_once_with(QUEUE_ID)
