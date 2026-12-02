"""Tests for the playback method of a ``PlayerProtocol``, which decides whether it plays in flow mode."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.config.migrations import _migrate_flow_mode_to_playback_method
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.msx_bridge.player import MSXPlayer
from music_assistant.providers.raumfeld.player import RaumfeldPlayer
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from music_assistant.providers.universal_group.player import UniversalGroupPlayer

QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
NO_QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA}


class _RequiresFlowModeProtocol(PlayerProtocol):
    """A protocol that declares it needs flow mode, like AirPlay."""

    @property
    def requires_flow_mode(self) -> bool:
        """Return that it needs flow mode."""
        return True


def _protocol(
    protocol_class: type[PlayerProtocol],
    stored: Any = None,
    features: set[PlayerFeature] | None = None,
) -> Any:
    """
    Return a protocol of the given class whose config holds the given playback method.

    Typed as Any, as some classes are given attributes their __init__ would otherwise set.

    :param protocol_class: The protocol class to create.
    :param stored: The stored playback method.
    :param features: The features the protocol reports.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; the playback method
    # only reads the config and the features
    protocol: Any = object.__new__(protocol_class)
    protocol._cache = {}
    protocol._attr_supported_features = set(features or ())
    values = {CONF_PLAYBACK_METHOD: stored}
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    protocol._config = config
    return protocol


def _sync_group(leader_flow_mode: bool | None) -> Any:
    """
    Return a sync group whose leader plays in flow mode or not, or that has no leader.

    :param leader_flow_mode: Whether its leader plays in flow mode, None for no leader.
    """
    group = _protocol(SyncGroupPlayer)
    group.sync_leader = None if leader_flow_mode is None else MagicMock(flow_mode=leader_flow_mode)
    return group


def _raumfeld(stored: Any = None) -> Any:
    """
    Return a Raumfeld room with the given stored playback method.

    :param stored: The stored playback method.
    """
    room = _protocol(RaumfeldPlayer, stored, QUEUE_FEATURES)
    # no external source is presented, so it reports its own features
    room._presented_external = MagicMock(return_value=object())
    return room


@pytest.mark.parametrize(
    ("protocol", "methods", "default"),
    [
        (
            _protocol(PlayerProtocol, features=QUEUE_FEATURES),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
        (
            _protocol(PlayerProtocol, features=NO_QUEUE_FEATURES),
            {PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _protocol(_RequiresFlowModeProtocol, features=QUEUE_FEATURES),
            {PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _raumfeld(),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _protocol(MSXPlayer, features=NO_QUEUE_FEATURES),
            {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.TRACK_BY_TRACK,
        ),
        (
            _protocol(UniversalGroupPlayer, features=QUEUE_FEATURES),
            {PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (_sync_group(True), {PlaybackMethod.CONTINUOUS}, PlaybackMethod.CONTINUOUS),
        (
            _sync_group(False),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
    ],
    ids=[
        "takes_a_next_track",
        "takes_no_next_track",
        "requires_flow_mode",
        "raumfeld",
        "msx_bridge",
        "universal_group",
        "sync_group_leader_in_flow_mode",
        "sync_group_leader_track_by_track",
    ],
)
def test_methods_and_default_per_kind_of_protocol(
    protocol: PlayerProtocol, methods: set[PlaybackMethod], default: PlaybackMethod
) -> None:
    """A protocol offers what it can do, and defaults to what it does without a choice."""
    assert protocol.playback_methods == methods
    assert protocol.default_playback_method is default
    assert protocol.playback_method is default


@pytest.mark.parametrize(
    ("stored", "method"),
    [
        ("continuous", PlaybackMethod.CONTINUOUS),
        ("player_queue", PlaybackMethod.PLAYER_QUEUE),
        (None, PlaybackMethod.PLAYER_QUEUE),
        # a method the protocol does not offer, stored before it stopped offering it
        ("track_by_track", PlaybackMethod.PLAYER_QUEUE),
        # half-written data
        ("unknown", PlaybackMethod.PLAYER_QUEUE),
        (True, PlaybackMethod.PLAYER_QUEUE),
    ],
)
def test_playback_method_is_the_stored_one_the_protocol_offers(
    stored: Any, method: PlaybackMethod
) -> None:
    """A stored method the protocol cannot do falls back to its default."""
    assert _protocol(PlayerProtocol, stored, QUEUE_FEATURES).playback_method is method


def test_a_stored_method_falls_back_on_a_protocol_that_cannot_do_it() -> None:
    """A protocol that offers the continuous stream only plays one, whatever is stored."""
    protocol = _protocol(PlayerProtocol, "player_queue", NO_QUEUE_FEATURES)

    assert protocol.playback_method is PlaybackMethod.CONTINUOUS
    assert protocol.flow_mode is True


@pytest.mark.parametrize(
    ("stored", "flow_mode"),
    [("continuous", True), ("player_queue", False), (None, False), ("track_by_track", False)],
)
def test_flow_mode_follows_the_playback_method(stored: str | None, flow_mode: bool) -> None:
    """The protocol plays in flow mode exactly when its playback method is the stream."""
    assert _protocol(PlayerProtocol, stored, QUEUE_FEATURES).flow_mode is flow_mode


@pytest.mark.parametrize(
    ("stored", "flow_mode"),
    [("continuous", True), ("track_by_track", False), (None, False), ("player_queue", False)],
)
def test_msx_bridge_plays_track_by_track_unless_the_stream_is_picked(
    stored: str | None, flow_mode: bool
) -> None:
    """The MSX bridge never gets its next track handed over, so that method falls back."""
    assert _protocol(MSXPlayer, stored, NO_QUEUE_FEATURES).flow_mode is flow_mode


# (kind of protocol, a factory of it with a stored playback method, whether it showed the
# flow mode switch, the default of that switch, the provider domain of its record)
_KINDS: list[tuple[str, Any, bool, bool, str]] = [
    (
        "takes_a_next_track",
        lambda stored: _protocol(PlayerProtocol, stored, QUEUE_FEATURES),
        True,
        False,
        "chromecast",
    ),
    (
        "takes_no_next_track",
        lambda stored: _protocol(PlayerProtocol, stored, NO_QUEUE_FEATURES),
        False,
        False,
        "heos",
    ),
    ("raumfeld", _raumfeld, True, True, "raumfeld"),
    (
        "msx_bridge",
        lambda stored: _protocol(MSXPlayer, stored, NO_QUEUE_FEATURES),
        True,
        False,
        "msx_bridge",
    ),
    (
        "sendspin_legacy_clients_allowed",
        lambda stored: _protocol(PlayerProtocol, stored, NO_QUEUE_FEATURES),
        False,
        False,
        "sendspin",
    ),
    (
        "sendspin_legacy_clients_off",
        lambda stored: _protocol(PlayerProtocol, stored, QUEUE_FEATURES),
        False,
        False,
        "sendspin",
    ),
    (
        "airplay",
        lambda stored: _protocol(_RequiresFlowModeProtocol, stored, NO_QUEUE_FEATURES),
        False,
        False,
        "airplay",
    ),
    (
        "universal_group",
        lambda stored: _protocol(UniversalGroupPlayer, stored, QUEUE_FEATURES),
        False,
        False,
        "universal_group",
    ),
]


def _flow_mode_before(protocol: PlayerProtocol, switch: bool | None) -> bool:
    """
    Return whether a protocol played in flow mode by the rule before the playback method.

    :param protocol: The protocol.
    :param switch: The value of its flow mode switch: stored, else the default of the switch,
        None for a protocol that did not show the switch.
    """
    return switch is True or protocol.requires_flow_mode


def _stored_after_upgrade(domain: str, stored_switch: bool | None) -> str | None:
    """
    Return the playback method the migration stores for a protocol's flow mode switch.

    :param domain: The provider domain of the protocol record.
    :param stored_switch: The stored value of the switch, None for nothing stored.
    """
    values: dict[str, Any] = {} if stored_switch is None else {"flow_mode": stored_switch}
    data: dict[str, Any] = {"player_protocols": {"p1": {"provider": domain, "values": values}}}
    _migrate_flow_mode_to_playback_method(data)
    stored: str | None = data["player_protocols"]["p1"]["values"].get(CONF_PLAYBACK_METHOD)
    return stored


@pytest.mark.parametrize(
    ("factory", "had_switch", "switch_default", "domain", "stored_switch"),
    [
        pytest.param(factory, had_switch, switch_default, domain, stored, id=f"{kind}-{stored}")
        for kind, factory, had_switch, switch_default, domain in _KINDS
        # a protocol without the switch never stored a value for it
        for stored in ((None, True, False) if had_switch else (None,))
    ],
)
def test_nothing_plays_differently_after_the_upgrade(
    factory: Any, had_switch: bool, switch_default: bool, domain: str, stored_switch: bool | None
) -> None:
    """Every kind of protocol plays in flow mode after the upgrade exactly when it did before."""
    switch = (switch_default if stored_switch is None else stored_switch) if had_switch else None
    before = _flow_mode_before(factory(None), switch)

    after = factory(_stored_after_upgrade(domain, stored_switch)).flow_mode

    assert after is before


@pytest.mark.parametrize(("leader_flow_mode", "flow_mode"), [(True, True), (False, False)])
def test_a_sync_group_follows_its_leader(leader_flow_mode: bool, flow_mode: bool) -> None:
    """A sync group shows no playback method and plays in flow mode as its leader does."""
    assert _sync_group(leader_flow_mode).flow_mode is flow_mode
