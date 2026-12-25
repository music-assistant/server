"""Protocols and a queue controller that judge the playback method in the ai_radio tests."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import MagicMock

from music_assistant_models.enums import PlayerFeature
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from tests.common import bare_queue_controller


class _EveryMethodProtocol(PlayerProtocol):
    """A protocol that offers every playback method."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return every playback method."""
        return set(PlaybackMethod)


def _bare_protocol(
    protocol_class: type[PlayerProtocol],
    method: PlaybackMethod | None,
    features: set[PlayerFeature],
    player_id: str,
    name: str,
) -> Any:
    """
    Return a protocol object of the given class without the provider wiring of its __init__.

    :param protocol_class: The protocol class to create.
    :param method: The stored playback method, None for none.
    :param features: The features the protocol reports.
    :param player_id: The id of the player it is attached to.
    :param name: The name of that player.
    """
    # what is judged here only reads the config, the features and the player
    protocol: Any = object.__new__(protocol_class)
    protocol._cache = {}
    protocol._attr_supported_features = set(features)
    stored = method.value if method is not None else None
    protocol._config = MagicMock()
    protocol._config.get_value = MagicMock(
        side_effect=lambda key, default=None: stored if key == CONF_PLAYBACK_METHOD else default
    )
    protocol._player = MagicMock(player_id=player_id)
    protocol._player.name = name
    return protocol


def playback_protocol(
    method: PlaybackMethod, *, gapless: bool, player_id: str = "player_a", name: str = "Player A"
) -> PlayerProtocol:
    """
    Return the protocol of a player that plays a queue with the given playback method.

    :param method: The playback method.
    :param gapless: Whether the player plays gapless.
    :param player_id: The id of the player.
    :param name: The name of the player.
    """
    features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
    if gapless:
        features.add(PlayerFeature.GAPLESS_PLAYBACK)
    return cast(
        "PlayerProtocol", _bare_protocol(_EveryMethodProtocol, method, features, player_id, name)
    )


def sync_group(leader: PlayerProtocol | None, *, player_id: str = "player_a") -> PlayerProtocol:
    """
    Return the protocol of a sync group named "Group A", led by a member over the given protocol.

    :param leader: The protocol its leader plays over, None for a group that has no leader yet.
    :param player_id: The id of the group player.
    """
    group = _bare_protocol(SyncGroupPlayer, None, set(), player_id, "Group A")
    group.sync_leader = None
    if leader is not None:
        group.sync_leader = MagicMock(flow_mode=False, device_protocol=None)
        group.sync_leader.resolve_output_protocol.return_value = leader
    return cast("PlayerProtocol", group)


def queue_controller(
    protocol: PlayerProtocol | None, *, queue_id: str = "player_a", name: str = "Player A"
) -> PlayerQueuesController:
    """
    Return a queue controller with one queue, whose player plays through the given protocol.

    :param protocol: The protocol the queue's player plays through, None while it is unknown.
    :param queue_id: The id of the queue.
    :param name: The name of the queue's player.
    """
    controller: Any = bare_queue_controller()
    controller.mass = MagicMock()
    controller.mass.players.get_playback_protocol.return_value = protocol
    queue = PlayerQueue(queue_id=queue_id, active=True, display_name=name, available=True, items=0)
    controller._queue_data = {queue_id: PlayerQueueData(queue=queue)}
    return cast("PlayerQueuesController", controller)
