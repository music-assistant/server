"""Tests for whether a ``PlayerProtocol`` can crossfade the tracks of a queue with its playback method."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.models.player_protocol import PlayerProtocol

QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
GAPLESS_QUEUE_FEATURES = {*QUEUE_FEATURES, PlayerFeature.GAPLESS_PLAYBACK}


class _EveryMethodProtocol(PlayerProtocol):
    """A protocol that offers every playback method."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return every playback method."""
        return set(PlaybackMethod)


def _protocol(stored: str | None, features: set[PlayerFeature]) -> Any:
    """
    Return a protocol with the given stored playback method and features.

    :param stored: The stored playback method.
    :param features: The features the protocol reports.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; the playback method
    # only reads the config and the features
    protocol: Any = object.__new__(_EveryMethodProtocol)
    protocol._cache = {}
    protocol._attr_supported_features = set(features)
    config = MagicMock()
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: stored if key == CONF_PLAYBACK_METHOD else default
    )
    protocol._config = config
    return protocol


@pytest.mark.parametrize(
    ("stored", "features", "can_crossfade"),
    [
        (PlaybackMethod.CONTINUOUS, QUEUE_FEATURES, True),
        (PlaybackMethod.CONTINUOUS, GAPLESS_QUEUE_FEATURES, True),
        (PlaybackMethod.PLAYER_QUEUE, GAPLESS_QUEUE_FEATURES, True),
        (PlaybackMethod.PLAYER_QUEUE, QUEUE_FEATURES, False),
        (PlaybackMethod.TRACK_BY_TRACK, GAPLESS_QUEUE_FEATURES, False),
        (PlaybackMethod.TRACK_BY_TRACK, QUEUE_FEATURES, False),
    ],
    ids=[
        "continuous stream",
        "continuous stream on a gapless player",
        "queued on a gapless player",
        "queued on a player without gapless",
        "track by track on a gapless player",
        "track by track",
    ],
)
def test_can_crossfade_follows_the_playback_method(
    stored: PlaybackMethod, features: set[PlayerFeature], can_crossfade: bool
) -> None:
    """A protocol crossfades with a continuous stream, or queued on the player with gapless."""
    assert _protocol(stored.value, features).can_crossfade is can_crossfade
