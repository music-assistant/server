"""
Tests for the source and media a resume is given, as a client names them.

A client names a queue by the id of its player, where the player holds the queue's own id. A
live source keeps the player id it is keyed on.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType

from music_assistant.controllers.players import PlayerController
from music_assistant.models.player import PlayerMedia
from tests.common import bind_queue_id, use_queue_id_binding

PLAYER_ID = "player_1"
SOURCE_URI = "spotify_connect--abc://audio_source/main"


def _controller() -> tuple[Any, str]:
    """Return a controller with one player that has a queue, and the id of that queue."""
    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = "INFO"
    controller = PlayerController(mass)
    mass.players = controller
    queues = mass.player_queues
    queues.mass = mass
    use_queue_id_binding(queues)
    player = MagicMock()
    player.player_id = PLAYER_ID
    player.name = "Player 1"
    player.available = True
    player.offline_by_power_control = False
    player.synced_to = None
    player.active_group = None
    controller._players[PLAYER_ID] = player
    queue_id = bind_queue_id(queues, PLAYER_ID)
    queues.get = MagicMock(
        side_effect=lambda id_: MagicMock(queue_id=id_) if id_ == queue_id else None
    )
    controller._handle_cmd_resume = AsyncMock()  # type: ignore[method-assign]
    return controller, queue_id


@pytest.mark.parametrize(
    ("source", "held_as"),
    [(PLAYER_ID, "queue"), ("hdmi", "hdmi"), (SOURCE_URI, SOURCE_URI), (None, None)],
    ids=["queue_by_its_player", "device_input", "live_source", "none"],
)
async def test_a_source_is_passed_on_by_the_id_the_player_holds_it_by(
    source: str | None, held_as: str | None
) -> None:
    """Only a queue, named by its player, is passed on by another id: its own."""
    controller, queue_id = _controller()

    await controller.cmd_resume(PLAYER_ID, source=source)

    expected = queue_id if held_as == "queue" else held_as
    controller._handle_cmd_resume.assert_awaited_once_with(PLAYER_ID, expected, None)


async def test_media_of_the_queue_names_the_queue_by_its_own_id() -> None:
    """Media a client hands back names its queue by the player, and is passed on by the queue."""
    controller, queue_id = _controller()
    media = PlayerMedia(
        uri="http://ma.local/track.flac", media_type=MediaType.TRACK, source_id=PLAYER_ID
    )

    await controller.cmd_resume(PLAYER_ID, media=media)

    passed_media = controller._handle_cmd_resume.await_args.args[2]
    assert passed_media.source_id == queue_id
    assert passed_media.uri == media.uri


def _queue_item(source_id: str, session_id: str | None = None) -> PlayerMedia:
    """Return the media of a queue item, with the playback session only the server knows."""
    return PlayerMedia(
        uri="http://ma.local/track.flac",
        media_type=MediaType.TRACK,
        source_id=source_id,
        queue_item_id="item_1",
        queue_session_id=session_id,
    )


async def test_an_item_of_the_own_queue_without_its_session_resumes_the_queue() -> None:
    """An item of the own queue, as a client holds it, is passed on as the queue to resume."""
    controller, queue_id = _controller()

    await controller.cmd_resume(PLAYER_ID, media=_queue_item(PLAYER_ID))

    controller._handle_cmd_resume.assert_awaited_once_with(PLAYER_ID, queue_id, None)


@pytest.mark.parametrize(
    ("source", "session_id"),
    [("hdmi", None), (None, "session_1")],
    ids=["with_another_source", "with_its_session"],
)
async def test_an_item_of_the_own_queue_is_passed_on_unless_only_the_queue_can_play_it(
    source: str | None, session_id: str | None
) -> None:
    """With a source to resume, or with its session, the item is passed on as media."""
    controller, queue_id = _controller()

    await controller.cmd_resume(PLAYER_ID, source=source, media=_queue_item(PLAYER_ID, session_id))

    passed_source, passed_media = controller._handle_cmd_resume.await_args.args[1:]
    assert passed_source == source
    assert (passed_media.source_id, passed_media.queue_item_id) == (queue_id, "item_1")


@pytest.mark.parametrize(
    "media",
    [
        # a live source is keyed on the player it plays on
        PlayerMedia(uri=SOURCE_URI, media_type=MediaType.AUDIO_SOURCE, source_id=PLAYER_ID),
        PlayerMedia(uri="http://radio.example/live.mp3", source_id="tunein"),
        PlayerMedia(uri="http://radio.example/live.mp3"),
    ],
    ids=["live_source", "device_source", "no_source"],
)
async def test_other_media_is_passed_on_as_it_is(media: PlayerMedia) -> None:
    """Media of anything but a queue keeps its source, and stays the object the client sent."""
    controller, _queue_id = _controller()

    await controller.cmd_resume(PLAYER_ID, media=media)

    assert controller._handle_cmd_resume.await_args.args[2] is media
