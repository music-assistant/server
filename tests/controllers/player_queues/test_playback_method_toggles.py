"""
Tests that crossfade and the audio overlay can only be switched on where the playback method plays them.

Crossfade needs a protocol that mixes one item into the next with its playback method, the overlay
a continuous stream. Switching either on elsewhere is refused with an error that names the method to pick;
switching off always works. The protocol that counts is the one the queue's player plays through,
and for a group whose leader plays its stream, that leader's: the error then names the leader. A
sync group without a leader is not refused, as the member that will lead it is not known yet.
The queue's `crossfade_available` tells clients up front whether switching crossfade on is accepted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import EventType, PlayerFeature
from music_assistant_models.errors import InvalidCommand
from music_assistant_models.media_items import ProviderMapping, SoundEffect
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from music_assistant.providers.universal_group.player import UniversalGroupPlayer
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
STRINGS_FILE = Path(__file__).parents[3] / "music_assistant/controllers/player_queues/strings.json"


def _protocol(*, mixes_item_boundaries: bool, flow_mode: bool) -> MagicMock:
    """
    Return a protocol that renders its own stream.

    :param mixes_item_boundaries: Whether it mixes one item into the next with its method.
    :param flow_mode: Whether it plays a continuous stream.
    """
    protocol = MagicMock(mixes_item_boundaries=mixes_item_boundaries, flow_mode=flow_mode)
    protocol.resolve_output_protocol.return_value = protocol
    protocol.player.player_id = QUEUE_ID
    return protocol


def _real_protocol(
    protocol_class: type[PlayerProtocol],
    player_id: str | None = None,
    name: str = "",
    stored: str | None = None,
    features: set[PlayerFeature] | None = None,
) -> Any:
    """
    Return a protocol object of the given class, attached to a player with the given id and name.

    :param protocol_class: The protocol class to create.
    :param player_id: The id of its player, None for a protocol that is not attached.
    :param name: The name of its player.
    :param stored: The stored playback method.
    :param features: The features the protocol reports.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; what is tested here only
    # reads the config, the features and the player
    protocol: Any = object.__new__(protocol_class)
    protocol._cache = {}
    protocol._attr_supported_features = set(features or ())
    values = {CONF_PLAYBACK_METHOD: stored}
    protocol._config = MagicMock()
    protocol._config.get_value = MagicMock(
        side_effect=lambda key, default=None: values.get(key, default)
    )
    protocol._player = None
    if player_id is not None:
        protocol._player = MagicMock(player_id=player_id)
        protocol._player.name = name
    return protocol


class _TrackByTrackProtocol(PlayerProtocol):
    """A protocol that offers the track by track playback method."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods the player can play a queue with."""
        return {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}


def _sync_group(leader_protocol: PlayerProtocol | None, *, playing: bool = True) -> Any:
    """
    Return a sync group of the queue's player, led by a member that plays the given protocol.

    :param leader_protocol: The protocol its leader plays over, None when it is not known.
    :param playing: Whether the group has a leader, i.e. a session runs.
    """
    group = _real_protocol(SyncGroupPlayer, QUEUE_ID, "Group A")
    group.sync_leader = None
    if playing:
        group.sync_leader = MagicMock(flow_mode=False, device_protocol=None)
        group.sync_leader.resolve_output_protocol.return_value = leader_protocol
    return group


def _controller(protocol: Any, *, global_crossfade: bool = False, name: str = "Player A") -> Any:
    """
    Build a bare controller with one queue whose player plays through the given protocol.

    :param protocol: The protocol the player plays through, None while that is unknown.
    :param global_crossfade: The global crossfade default.
    :param name: The name of the queue's player.
    """
    ctrl: Any = bare_queue_controller()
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
    queue = PlayerQueue(queue_id=QUEUE_ID, active=True, display_name=name, available=True, items=0)
    queue_data = PlayerQueueData(queue=queue)
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl._resolve_default_toggles(queue_data)
    return ctrl


def test_crossfade_is_refused_where_the_playback_method_cannot_crossfade() -> None:
    """Switching crossfade on is refused, and nothing about the queue changes."""
    ctrl = _controller(_protocol(mixes_item_boundaries=False, flow_mode=False))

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
    ctrl = _controller(
        _protocol(mixes_item_boundaries=False, flow_mode=False), global_crossfade=True
    )

    with pytest.raises(InvalidCommand):
        ctrl.set_crossfade(QUEUE_ID, True)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is None


@pytest.mark.parametrize("global_crossfade", [True, False])
def test_crossfade_can_always_be_switched_off(global_crossfade: bool) -> None:
    """Switching crossfade off works whatever the playback method."""
    ctrl = _controller(
        _protocol(mixes_item_boundaries=False, flow_mode=False), global_crossfade=global_crossfade
    )

    ctrl.set_crossfade(QUEUE_ID, False)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is False
    assert ctrl._queue_data[QUEUE_ID].queue.crossfade_enabled is False


@pytest.mark.parametrize(
    "protocol",
    [
        _protocol(mixes_item_boundaries=True, flow_mode=False),
        _protocol(mixes_item_boundaries=True, flow_mode=True),
    ],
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


async def test_a_playing_sync_group_is_judged_by_the_protocol_of_its_leader() -> None:
    """A sync group led by a gapless player queue crossfades, and names the leader for the overlay."""
    leader = _real_protocol(
        PlayerProtocol,
        "player_b",
        "Player B",
        stored=PlaybackMethod.PLAYER_QUEUE.value,
        features={PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK},
    )
    ctrl = _controller(_sync_group(leader), name="Group A")

    ctrl.set_crossfade(QUEUE_ID, True)
    with pytest.raises(InvalidCommand) as err:
        await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True
    assert err.value.translation_key == "overlay_needs_leader_continuous_stream"
    assert err.value.translation_args == ["Group A", "Player B"]


def test_a_sync_group_led_by_a_player_that_can_not_crossfade_names_its_leader() -> None:
    """A sync group led by a player without gapless is refused, and the error names the leader."""
    leader = _real_protocol(
        PlayerProtocol,
        "player_b",
        "Player B",
        features={PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE},
    )
    ctrl = _controller(_sync_group(leader), name="Group A")

    with pytest.raises(InvalidCommand) as err:
        ctrl.set_crossfade(QUEUE_ID, True)

    assert err.value.translation_key == "crossfade_needs_leader_playback_method"
    assert err.value.translation_args == ["Group A", "Player B"]


@pytest.mark.parametrize(
    "group",
    [_sync_group(None, playing=False), _sync_group(None)],
    ids=["no session", "leader over an unknown protocol"],
)
async def test_a_sync_group_without_a_known_leader_refuses_nothing(group: Any) -> None:
    """The member that leads a group is only known once it plays, so nothing is refused before."""
    ctrl = _controller(group, name="Group A")

    ctrl.set_crossfade(QUEUE_ID, True)
    await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True
    assert ctrl._queue_data[QUEUE_ID].queue.overlay_enabled is True


async def test_a_universal_group_plays_both() -> None:
    """A universal group always plays a continuous stream, so both are switched on."""
    group = _real_protocol(UniversalGroupPlayer)
    group._attr_group_members = []
    ctrl = _controller(group, name="Group A")
    # judged by its own continuous stream, not passed over as a group without a leader
    assert ctrl.get_playback_protocol(QUEUE_ID) is group

    ctrl.set_crossfade(QUEUE_ID, True)
    await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True
    assert ctrl._queue_data[QUEUE_ID].queue.overlay_enabled is True


def test_an_unknown_protocol_refuses_nothing() -> None:
    """A player whose protocol is not known, such as while its device is away, is not refused."""
    ctrl = _controller(None)
    ctrl.mass.players.get_player.return_value = None

    ctrl.set_crossfade(QUEUE_ID, True)

    assert ctrl._queue_data[QUEUE_ID].crossfade_override is True


async def test_the_overlay_is_refused_without_a_continuous_stream() -> None:
    """Switching the overlay on is refused, and neither its sound nor its volume changes."""
    ctrl = _controller(_protocol(mixes_item_boundaries=True, flow_mode=False))

    with pytest.raises(InvalidCommand) as err:
        await ctrl.set_overlay(
            QUEUE_ID, enabled=True, source="ambient://sound_effect/rain", volume=50
        )

    assert err.value.translation_key == "overlay_needs_continuous_stream"
    assert err.value.translation_args == ["Player A"]
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.overlay_enabled is False
    assert queue.overlay_source is None
    assert queue.overlay_volume != 50
    ctrl.signal_update.assert_not_called()


async def test_the_overlay_can_always_be_switched_off_and_tuned() -> None:
    """Switching the overlay off, or picking its sound and volume, works on any playback method."""
    ctrl = _controller(_protocol(mixes_item_boundaries=False, flow_mode=False))
    queue = ctrl._queue_data[QUEUE_ID].queue
    queue.overlay_enabled = True

    await ctrl.set_overlay(QUEUE_ID, source="ambient://sound_effect/rain", volume=50)
    await ctrl.set_overlay(QUEUE_ID, enabled=False)

    assert queue.overlay_enabled is False
    assert queue.overlay_source is not None
    assert queue.overlay_volume == 50


async def test_the_overlay_is_switched_on_with_a_continuous_stream() -> None:
    """A player with a continuous stream gets the overlay switched on."""
    ctrl = _controller(_protocol(mixes_item_boundaries=True, flow_mode=True))

    await ctrl.set_overlay(QUEUE_ID, enabled=True, source="ambient://sound_effect/rain")

    assert ctrl._queue_data[QUEUE_ID].queue.overlay_enabled is True


@pytest.mark.parametrize(
    ("key", "settings_of"),
    [
        ("crossfade_needs_playback_method", "{0}"),
        ("overlay_needs_continuous_stream", "{0}"),
        ("crossfade_needs_leader_playback_method", "{1}"),
        ("overlay_needs_leader_continuous_stream", "{1}"),
    ],
)
def test_the_error_texts_name_the_method_and_the_player_to_change(
    key: str, settings_of: str
) -> None:
    """Each error tells which playback method to pick, in the settings of which player."""
    text = json.loads(STRINGS_FILE.read_text())["errors"][key]

    assert '"Continuous stream"' in text
    assert f"in the settings of {settings_of}." in text


_GAPLESS_QUEUE_FEATURES = {
    PlayerFeature.PLAY_MEDIA,
    PlayerFeature.ENQUEUE,
    PlayerFeature.GAPLESS_PLAYBACK,
}
# a player that takes its next item ahead of time but does not play gapless, such as a Cast device
_QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}


def _universal_group() -> Any:
    """Return a universal group of the queue's player."""
    group = _real_protocol(UniversalGroupPlayer)
    group._attr_group_members = []
    return group


@pytest.mark.parametrize(
    ("protocol", "available"),
    [
        (
            _real_protocol(
                PlayerProtocol,
                QUEUE_ID,
                stored=PlaybackMethod.PLAYER_QUEUE.value,
                features=_GAPLESS_QUEUE_FEATURES,
            ),
            True,
        ),
        (
            _real_protocol(
                PlayerProtocol,
                QUEUE_ID,
                stored=PlaybackMethod.PLAYER_QUEUE.value,
                features=_QUEUE_FEATURES,
            ),
            False,
        ),
        (
            _real_protocol(
                PlayerProtocol,
                QUEUE_ID,
                stored=PlaybackMethod.CONTINUOUS.value,
                features=_QUEUE_FEATURES,
            ),
            True,
        ),
        (
            _real_protocol(
                _TrackByTrackProtocol,
                QUEUE_ID,
                stored=PlaybackMethod.TRACK_BY_TRACK.value,
                features={PlayerFeature.PLAY_MEDIA, PlayerFeature.GAPLESS_PLAYBACK},
            ),
            False,
        ),
        (
            _sync_group(
                _real_protocol(
                    PlayerProtocol,
                    "player_b",
                    "Player B",
                    stored=PlaybackMethod.PLAYER_QUEUE.value,
                    features=_GAPLESS_QUEUE_FEATURES,
                )
            ),
            True,
        ),
        (
            _sync_group(
                _real_protocol(PlayerProtocol, "player_b", "Player B", features=_QUEUE_FEATURES)
            ),
            False,
        ),
        (_sync_group(None, playing=False), True),
        (_universal_group(), True),
        (None, True),
    ],
    ids=[
        "gapless player queue",
        "player queue without gapless",
        "continuous stream",
        "track by track",
        "sync group led by a gapless player queue",
        "sync group led by a player queue without gapless",
        "sync group without a leader",
        "universal group",
        "unknown protocol",
    ],
)
def test_crossfade_available_matches_what_switching_crossfade_on_accepts(
    protocol: Any, available: bool
) -> None:
    """The flag is set by the same rule that refuses crossfade, and only a change is published."""
    ctrl = _controller(protocol)
    queue = ctrl._queue_data[QUEUE_ID].queue

    ctrl._refresh_crossfade_available(QUEUE_ID)

    assert queue.crossfade_available is available
    # the model starts out available, so only a player that can not crossfade is published
    assert ctrl.signal_update.call_count == (0 if available else 1)
    if available:
        ctrl.set_crossfade(QUEUE_ID, True)
        assert queue.crossfade_enabled is True
    else:
        with pytest.raises(InvalidCommand):
            ctrl.set_crossfade(QUEUE_ID, True)
        assert queue.crossfade_enabled is False


def _switchable_protocol(player_id: str, name: str = "") -> tuple[Any, dict[str, Any]]:
    """
    Return a player queue protocol without gapless and the values its config reads.

    :param player_id: The id of its player.
    :param name: The name of its player.
    """
    protocol = _real_protocol(PlayerProtocol, player_id, name, features=_QUEUE_FEATURES)
    values: dict[str, Any] = {CONF_PLAYBACK_METHOD: PlaybackMethod.CONTINUOUS.value}
    protocol._config.get_value = MagicMock(
        side_effect=lambda key, default=None: values.get(key, default)
    )
    return protocol, values


def _switch_playback_method(protocol: Any, values: dict[str, Any], method: PlaybackMethod) -> None:
    """
    Store another playback method for a protocol, as a saved config does.

    :param protocol: The protocol.
    :param values: The values its config reads.
    :param method: The playback method to store.
    """
    values[CONF_PLAYBACK_METHOD] = method.value
    protocol._cache.clear()


def _crossfade_available(ctrl: Any) -> bool:
    """Return the flag the queue publishes, read anew for each assert."""
    return bool(ctrl._queue_data[QUEUE_ID].queue.crossfade_available)


def test_crossfade_available_follows_the_playback_method_of_the_player() -> None:
    """A changed playback method flips the flag with the next player update, published once."""
    protocol, values = _switchable_protocol(QUEUE_ID)
    ctrl = _controller(protocol)
    player = MagicMock(player_id=QUEUE_ID, extra_data={}, active_source="other")

    ctrl.on_player_update(player, {})
    assert _crossfade_available(ctrl) is True
    ctrl.signal_update.assert_not_called()

    _switch_playback_method(protocol, values, PlaybackMethod.PLAYER_QUEUE)
    ctrl.on_player_update(player, {})
    ctrl.on_player_update(player, {})

    assert _crossfade_available(ctrl) is False
    ctrl.signal_update.assert_called_once_with(QUEUE_ID)

    _switch_playback_method(protocol, values, PlaybackMethod.CONTINUOUS)
    ctrl.on_player_update(player, {})

    assert _crossfade_available(ctrl) is True
    assert ctrl.signal_update.call_count == 2


async def test_crossfade_available_follows_a_saved_config_of_the_leader_of_a_group() -> None:
    """A saved player config refreshes every queue, also a group led by that player."""
    leader, values = _switchable_protocol("player_b", "Player B")
    ctrl = _controller(_sync_group(leader), name="Group A")
    queue = ctrl._queue_data[QUEUE_ID].queue
    # no queue has an id of its own stored
    ctrl.mass.config.get.return_value = None

    await ctrl.setup(MagicMock())
    ctrl.mass.subscribe.assert_called_once_with(
        ctrl._on_player_config_updated, EventType.PLAYER_CONFIG_UPDATED
    )
    _switch_playback_method(leader, values, PlaybackMethod.PLAYER_QUEUE)
    ctrl._on_player_config_updated(MagicMock())

    assert queue.crossfade_available is False
    ctrl.signal_update.assert_called_once_with(QUEUE_ID)
