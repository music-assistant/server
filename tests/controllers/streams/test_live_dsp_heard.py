"""Tests for when a player plays a position of a stream that follows DSP changes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import PlaybackState

from .test_live_item_pacing import QUEUE_ID, _make_controller, _play

if TYPE_CHECKING:
    from music_assistant.controllers.streams.controller import StreamsController

NOW = 1000.0


def _protocol(position: float | None, state: PlaybackState = PlaybackState.PLAYING) -> Any:
    """Return the protocol a stream is served to, at the position it reports as of now."""
    return SimpleNamespace(playback_state=state, corrected_elapsed_time=position)


def _playing_item(controller: StreamsController, queue_item_id: str) -> None:
    """Let the queue play an item, which its stream started 30 seconds into."""
    item = SimpleNamespace(
        queue_item_id=queue_item_id, streamdetails=SimpleNamespace(seek_position=30)
    )
    cast("Any", controller.mass).player_queues.get.return_value = SimpleNamespace(current_item=item)


@pytest.mark.parametrize(
    ("item", "seconds", "heard_in"),
    [
        (None, 32.5, 12.5),
        ((QUEUE_ID, "s1", "item-1"), 32.5, 12.5),
        # a position the player is past already
        (None, 15.0, 0.0),
    ],
)
async def test_a_position_of_the_playing_stream_is_heard_once_the_player_reaches_it(
    item: tuple[str, str, str] | None, seconds: float, heard_in: float
) -> None:
    """A position is heard as far ahead as it lies past the one the player reports."""
    controller = _make_controller([NOW])
    _playing_item(controller, "item-1")

    assert controller._heard_at(_protocol(20.0), item, seconds) == NOW + heard_in


async def test_a_position_of_the_next_item_is_heard_after_the_rest_of_the_playing_one() -> None:
    """A stream of the item after the playing one starts where the playing item's stream ends."""
    controller = _make_controller([NOW])
    # the playing item's stream was one second long
    await _play(controller, "s1")
    _playing_item(controller, "item-1")

    heard = controller._heard_at(_protocol(0.25), (QUEUE_ID, "s1", "item-2"), 4.0)

    assert heard == NOW + 0.75 + 4.0


@pytest.mark.parametrize(
    "case",
    [
        "paused",
        "no position reported",
        "the playing item's stream length is unknown",
        "an earlier stream of the same item, as with repeat one",
    ],
)
async def test_a_position_the_player_cannot_place_gets_no_moment(case: str) -> None:
    """No moment is told where the reported position does not lead to the stream's position."""
    controller = _make_controller([NOW])
    item = (QUEUE_ID, "s1", "item-1")
    protocol = _protocol(20.0)
    if case == "paused":
        protocol = _protocol(20.0, PlaybackState.PAUSED)
    elif case == "no position reported":
        protocol = _protocol(None)
    elif case == "the playing item's stream length is unknown":
        await _play(controller, "another session")
        item = (QUEUE_ID, "s1", "item-2")
    else:
        # the stream that ended and the one asked about both play item-1
        await _play(controller, "s1")
    _playing_item(controller, "item-1")

    assert controller._heard_at(protocol, item, 32.5) is None
