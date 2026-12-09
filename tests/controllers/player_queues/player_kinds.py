"""
Protocols that stand for each kind of player a queue plays on.

They are the real protocol classes where a provider declares how it plays a queue (AirPlay, DLNA,
the groups), a protocol of a player that asks for each next track itself, and a protocol that
declares nothing but its features for the others, as those providers do. What a queue reads of
them (the playback method, the wait at the end of an item, the protocol that renders a group)
then comes from the code that ships.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.dlna.player import DLNAPlayer
from music_assistant.providers.mpd.player import MPDPlayer
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from music_assistant.providers.universal_group.player import UniversalGroupPlayer

QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
GAPLESS_QUEUE_FEATURES = {*QUEUE_FEATURES, PlayerFeature.GAPLESS_PLAYBACK}


class FeaturesOnlyProtocol(PlayerProtocol):
    """A protocol that declares nothing about its playback method beyond its features."""


class TrackByTrackProtocol(PlayerProtocol):
    """A protocol of a player that plays track by track, each next track started by the queue."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return track by track and the continuous stream."""
        return {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return track by track."""
        return PlaybackMethod.TRACK_BY_TRACK


class RequestsNextItemProtocol(TrackByTrackProtocol):
    """A protocol of a player that plays track by track and asks for each next track itself."""

    @property
    def requests_next_item(self) -> bool:
        """Return True."""
        return True


def gapless_player_queue() -> Any:
    """Return a player that is handed its next track and plays it gapless (Sonos, WiiM)."""
    return _protocol(FeaturesOnlyProtocol, GAPLESS_QUEUE_FEATURES)


def player_queue_without_gapless() -> Any:
    """Return a player that is handed its next track without playing it gapless (Cast, Roku)."""
    return _protocol(FeaturesOnlyProtocol, QUEUE_FEATURES)


def player_queue_set_to_continuous() -> Any:
    """Return a player that can be handed its next track, set to the continuous stream."""
    return _protocol(FeaturesOnlyProtocol, QUEUE_FEATURES, PlaybackMethod.CONTINUOUS)


def continuous_only() -> Any:
    """Return a player that gets a queue as one stream pushed to it (AirPlay)."""
    player = _protocol(AirPlayPlayer, set())
    # a device that carries no set of speakers, which reports its own features
    player.airplay_discovery_info = None
    return player


def no_next_track(stored: PlaybackMethod | None = None) -> Any:
    """
    Return a player that takes no next track (HEOS, Home Assistant).

    :param stored: The playback method the user picked, None for none.
    """
    return _protocol(FeaturesOnlyProtocol, {PlayerFeature.PLAY_MEDIA}, stored)


def dlna_renderer() -> Any:
    """Return a DLNA renderer that lists the action to set its next track."""
    return _protocol(DLNAPlayer, GAPLESS_QUEUE_FEATURES)


def asks_for_its_next_track() -> Any:
    """Return a player that plays track by track and asks for each next track itself."""
    return _protocol(RequestsNextItemProtocol, {PlayerFeature.PLAY_MEDIA, PlayerFeature.PAUSE})


def mpd_server(stored: PlaybackMethod | None = None) -> Any:
    """
    Return an MPD server, which is handed one item at a time.

    :param stored: The playback method the user picked, None for none.
    """
    return _protocol(MPDPlayer, {PlayerFeature.PLAY_MEDIA, PlayerFeature.PAUSE}, stored)


def track_by_track() -> Any:
    """Return a player that plays track by track, each next track started by the queue."""
    return _protocol(TrackByTrackProtocol, {PlayerFeature.PLAY_MEDIA})


def sync_group(leader_protocol: PlayerProtocol | None) -> Any:
    """
    Return a sync group whose leader plays its stream with the given protocol.

    :param leader_protocol: The protocol the leader plays the stream with, None for no leader.
    """
    group = _protocol(SyncGroupPlayer, set())
    if leader_protocol is not None:
        group.sync_leader = MagicMock(flow_mode=leader_protocol.flow_mode)
        group.sync_leader.resolve_output_protocol.return_value = leader_protocol
    return group


def universal_group() -> Any:
    """Return a universal group, which plays one stream for all of its members."""
    group = _protocol(UniversalGroupPlayer, {PlayerFeature.PLAY_MEDIA})
    # a group without members, whose features are then its own
    group._player = None
    group._attr_group_members = []
    return group


def _protocol(
    protocol_class: type[PlayerProtocol],
    features: set[PlayerFeature],
    stored: PlaybackMethod | None = None,
) -> Any:
    """
    Return a protocol of the given class with the given features and stored playback method.

    :param protocol_class: The protocol class.
    :param features: The features the protocol reports.
    :param stored: The playback method the user picked, None for none.
    """
    # the protocol's __init__ depends on a full provider and server; what a queue reads of it
    # only needs its config, its features and its class
    protocol: Any = object.__new__(protocol_class)
    protocol._cache = {}
    protocol._attr_supported_features = set(features)
    values = {CONF_PLAYBACK_METHOD: stored.value if stored else None}
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    protocol._config = config
    return protocol
