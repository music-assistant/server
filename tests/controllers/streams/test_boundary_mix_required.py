"""Tests for a queue requiring its item boundaries mixed on behalf of an owner (e.g. a plugin)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode, MediaType

from music_assistant.controllers.streams import StreamsController


def _controller() -> Any:
    """Return a streams controller with one queue."""
    controller: Any = StreamsController.__new__(StreamsController)
    controller._boundary_mix_owners = {}
    controller.mass = mass = MagicMock()
    mass.player_queues.get.return_value = SimpleNamespace(queue_id="queue-1")
    return controller


def test_boundary_mix_stays_required_while_any_owner_requires_it() -> None:
    """Releasing one owner's claim leaves the boundaries required while another holds one."""
    controller = _controller()

    controller.set_boundary_mix_required("queue-1", "ai_radio", True)
    controller.set_boundary_mix_required("queue-1", "other_plugin", True)
    controller.set_boundary_mix_required("queue-1", "ai_radio", False)
    still_required = controller.boundary_mix_required("queue-1")
    controller.set_boundary_mix_required("queue-1", "other_plugin", False)

    assert still_required
    assert not controller.boundary_mix_required("queue-1")
    assert not controller.boundary_mix_required("queue-2")


@pytest.mark.parametrize(
    ("crossfade", "media_type", "mix_owner", "tail_overlap", "blends"),
    [
        (False, MediaType.TRACK, False, None, False),
        (True, MediaType.TRACK, False, None, True),
        # only a track is crossfaded
        (True, MediaType.SOUND_EFFECT, False, None, False),
        (False, MediaType.SOUND_EFFECT, True, None, True),
        (False, MediaType.TRACK, True, None, True),
        (False, MediaType.TRACK, False, 1.5, True),
    ],
)
def test_a_flow_stream_blends_its_items_when_their_boundaries_are_mixed(
    crossfade: bool,
    media_type: MediaType,
    mix_owner: bool,
    tail_overlap: float | None,
    blends: bool,
) -> None:
    """A crossfade, a declared tail overlap and a plugin that asks for it blend the items."""
    controller = _controller()
    controller.get_crossfade_mode = lambda _queue: (
        CrossfadeMode.STANDARD_CROSSFADE if crossfade else CrossfadeMode.DISABLED
    )
    controller.set_boundary_mix_required("queue-1", "plugin", mix_owner)
    queue = controller.mass.player_queues.get.return_value
    start_item = SimpleNamespace(
        media_type=media_type, streamdetails=SimpleNamespace(tail_overlap=tail_overlap)
    )

    assert controller.flow_stream_blends_items(queue, start_item) is blends


def test_a_flow_stream_of_an_item_without_stream_details_blends_nothing() -> None:
    """An item that is not resolved yet declares no tail overlap."""
    controller = _controller()
    controller.get_crossfade_mode = lambda _queue: CrossfadeMode.DISABLED
    queue = controller.mass.player_queues.get.return_value
    start_item = SimpleNamespace(media_type=MediaType.TRACK, streamdetails=None)

    assert controller.flow_stream_blends_items(queue, start_item) is False
