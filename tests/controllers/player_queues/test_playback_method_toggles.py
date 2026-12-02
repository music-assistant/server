"""
Tests that crossfade and the audio overlay can only be switched on where the playback method plays them.

Crossfade needs a protocol that can crossfade with its playback method, the overlay a continuous
stream. Switching either on elsewhere is refused with an error that names the method to pick;
switching off always works. The protocol that counts is the one the queue's player plays through,
and for a group whose leader plays its stream, that leader's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.errors import InvalidCommand
from music_assistant_models.media_items import ProviderMapping, SoundEffect
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData

QUEUE_ID = "q1"
STRINGS_FILE = Path(__file__).parents[3] / "music_assistant/controllers/player_queues/strings.json"


def _protocol(*, can_crossfade: bool, flow_mode: bool) -> MagicMock:
    """
    Return a protocol that renders its own stream.

    :param can_crossfade: Whether it can crossfade with its playback method.
    :param flow_mode: Whether it plays a continuous stream.
    """
    protocol = MagicMock(can_crossfade=can_crossfade, flow_mode=flow_mode)
    protocol.resolve_output_protocol.return_value = protocol
    return protocol


def _controller(protocol: MagicMock | None, *, global_crossfade: bool = False) -> Any:
    """
    Build a bare controller with one queue whose player plays through the given protocol.

    :param protocol: The protocol the player plays through, None while that is unknown.
    :param global_crossfade: The global crossfade default.
    """
    ctrl: Any = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.signal_update = Mock()
    ctrl.resume = AsyncMock()
    ctrl.update_next_item_on_player = Mock()
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_playback_protocol.return_value = protocol
    ctrl.mass.config.get_raw_core_config_value.side_effect = lambda _module, key, default: (
        global_crossfade if key == "crossfade_enabled" else default
    )
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    ctrl.mass.music.get_item_by_uri = AsyncMock(
        return_value=SoundEffect(
            item_id="rain",
            provider="ambient",
            name="Rain",
            provider_mappings={
                ProviderMapping(
                    item_id="rain", provider_domain="ambient", provider_instance="ambient"
                )
            },
        )
    )
    queue = PlayerQueue(
        queue_id=QUEUE_ID, active=True, display_name="Player A", available=True, items=0
    )
    queue_data = PlayerQueueData(queue=queue)
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl._resolve_default_toggles(queue_data)
    return ctrl


def test_crossfade_is_refused_where_the_playback_method_cannot_crossfade() -> None:
    """Switching crossfade on is refused, and nothing about the queue changes."""
    ctrl = _controller(_protocol(can_crossfade=False, flow_mode=False))

    with pytest.raises(InvalidCommand) as err:
        ctrl.set_crossfade(QUEUE_ID, True)

    assert err.value.translation_key == "crossfade_needs_playback_method"
    assert err.value.translation_args == ["Player A"]
    queue_data = ctrl._queue_data[QUEUE_ID]
    assert queue_data.crossfade_override is None
    assert queue_data.queue.crossfade_enabled is False
    ctrl.signal_update.assert_not_called()


def test_crossfade_is_refused_also_while_the_global_default_has_it_on() -> None:
    """A queue that has crossfade on from the global default can not have it switched on."""
    ctrl = _controller(_protocol(can_crossfade=False, flow_mode=False), global_crossfade=True)

    with pytest.raises(InvalidCommand):
        ctrl.set_crossfade(QUEUE_ID, True)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is None


@pytest.mark.parametrize("global_crossfade", [True, False])
def test_crossfade_can_always_be_switched_off(global_crossfade: bool) -> None:
    """Switching crossfade off works whatever the playback method."""
    ctrl = _controller(
        _protocol(can_crossfade=False, flow_mode=False), global_crossfade=global_crossfade
    )

    ctrl.set_crossfade(QUEUE_ID, False)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is False
    assert ctrl._queue_data[QUEUE_ID].queue.crossfade_enabled is False


@pytest.mark.parametrize(
    "protocol",
    [_protocol(can_crossfade=True, flow_mode=False), _protocol(can_crossfade=True, flow_mode=True)],
    ids=["queued on a gapless player", "continuous stream"],
)
def test_crossfade_is_switched_on_where_the_playback_method_can_crossfade(
    protocol: MagicMock,
) -> None:
    """A protocol that can crossfade gets crossfade switched on."""
    ctrl = _controller(protocol)

    ctrl.set_crossfade(QUEUE_ID, True)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True
    assert ctrl._queue_data[QUEUE_ID].queue.crossfade_enabled is True


async def test_a_group_is_judged_by_the_protocol_of_its_leader() -> None:
    """A group whose leader plays its stream follows the playback method of that leader."""
    leader = _protocol(can_crossfade=False, flow_mode=False)
    group = _protocol(can_crossfade=True, flow_mode=True)
    group.resolve_output_protocol.return_value = leader
    ctrl = _controller(group)

    with pytest.raises(InvalidCommand):
        ctrl.set_crossfade(QUEUE_ID, True)
    with pytest.raises(InvalidCommand):
        await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")


def test_an_unknown_protocol_refuses_nothing() -> None:
    """A player whose protocol is not known, such as while its device is away, is not refused."""
    ctrl = _controller(None)
    ctrl.mass.players.get_player.return_value = None

    ctrl.set_crossfade(QUEUE_ID, True)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True


async def test_the_overlay_is_refused_without_a_continuous_stream() -> None:
    """Switching the overlay on is refused, and neither its sound nor its volume changes."""
    ctrl = _controller(_protocol(can_crossfade=True, flow_mode=False))

    with pytest.raises(InvalidCommand) as err:
        await ctrl.set_overlay(
            QUEUE_ID, enabled=True, source="ambient://sound_effect/rain", volume=50
        )

    assert err.value.translation_key == "overlay_needs_continuous_stream"
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.overlay_enabled is False
    assert queue.overlay_source is None
    assert queue.overlay_volume != 50
    ctrl.signal_update.assert_not_called()


async def test_the_overlay_can_always_be_switched_off_and_tuned() -> None:
    """Switching the overlay off, or picking its sound and volume, works on any playback method."""
    ctrl = _controller(_protocol(can_crossfade=False, flow_mode=False))
    queue = ctrl._queue_data[QUEUE_ID].queue
    queue.overlay_enabled = True

    await ctrl.set_overlay(QUEUE_ID, source="ambient://sound_effect/rain", volume=50)
    await ctrl.set_overlay(QUEUE_ID, enabled=False)

    assert queue.overlay_enabled is False
    assert queue.overlay_source is not None
    assert queue.overlay_volume == 50


async def test_the_overlay_is_switched_on_with_a_continuous_stream() -> None:
    """A player with a continuous stream gets the overlay switched on."""
    ctrl = _controller(_protocol(can_crossfade=True, flow_mode=True))

    await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")

    assert ctrl._queue_data[QUEUE_ID].queue.overlay_enabled is True


def test_the_error_texts_name_the_playback_method_to_pick() -> None:
    """Both errors have a text that tells the user which playback method to pick."""
    errors = json.loads(STRINGS_FILE.read_text())["errors"]

    assert '"Continuous stream"' in errors["crossfade_needs_playback_method"]
    assert "{0}" in errors["crossfade_needs_playback_method"]
    assert '"Continuous stream"' in errors["overlay_needs_continuous_stream"]
