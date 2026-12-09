"""Tests for the playback method of a ``PlayerProtocol``, which decides whether it plays in flow mode."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import PlayerFeature

import music_assistant.providers
from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.config.migrations import _migrate_flow_mode_to_playback_method
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers._demo_player_provider.player import DemoPlayer
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.player import AirPlayPlayer, GenericAirPlayPlayer
from music_assistant.providers.airplay.speaker import AirPlaySpeaker
from music_assistant.providers.alexa import AlexaPlayer
from music_assistant.providers.amplipi.player import AmpliPiZonePlayer
from music_assistant.providers.bluesound.player import BluesoundPlayer
from music_assistant.providers.bose_soundtouch.player import BoseSoundTouchPlayer
from music_assistant.providers.chromecast.player import ChromecastPlayer
from music_assistant.providers.dlna.player import DLNAPlayer
from music_assistant.providers.fully_kiosk.player import FullyKioskPlayer
from music_assistant.providers.hass_players.player import HomeAssistantPlayer
from music_assistant.providers.heos.player import HeosPlayer
from music_assistant.providers.mpd.player import MPDPlayer
from music_assistant.providers.musiccast.player import MusicCastPlayer
from music_assistant.providers.raumfeld.player import RaumfeldPlayer
from music_assistant.providers.roku_media_assistant.player import MediaAssistantPlayer
from music_assistant.providers.samsung_wam.player import WamPlayer
from music_assistant.providers.sendspin.multi_channel import SendspinMultiChannelPlayer
from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos_s1.player import SonosPlayer as SonosS1Player
from music_assistant.providers.squeezelite.player import SqueezelitePlayer
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from music_assistant.providers.universal_group.player import UniversalGroupPlayer
from music_assistant.providers.wiim.player import WiimPlayer
from music_assistant.providers.yandex_station.player import YandexStationPlayer
from tests.common import MockProtocol, MockProvider

QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
NO_QUEUE_FEATURES = {PlayerFeature.PLAY_MEDIA}
TRACK_BY_TRACK = PlaybackMethod.TRACK_BY_TRACK
PLAYER_QUEUE = PlaybackMethod.PLAYER_QUEUE
CONTINUOUS = PlaybackMethod.CONTINUOUS


class _RequiresFlowModeProtocol(PlayerProtocol):
    """A protocol of a provider from outside the repo that says it needs flow mode."""

    @property
    def requires_flow_mode(self) -> bool:
        """Return that it needs flow mode."""
        return True


class _NoFlowModeProtocol(PlayerProtocol):
    """A protocol of a provider from outside the repo that says it needs no flow mode."""

    @property
    def requires_flow_mode(self) -> bool:
        """Return that it needs no flow mode."""
        return False


class _MSXProtocol(PlayerProtocol):
    """A protocol that declares what the MSX bridge of the community catalog declares."""

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return track by track and the continuous stream."""
        return {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return track by track."""
        return PlaybackMethod.TRACK_BY_TRACK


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


def _universal_group(stored: Any = None) -> Any:
    """
    Return a universal group without members, with the given stored playback method.

    :param stored: The stored playback method.
    """
    group = _protocol(UniversalGroupPlayer, stored)
    group._player = None
    group._attr_group_members = []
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


def _airplay(stored: Any = None) -> Any:
    """
    Return an AirPlay player with the given stored playback method.

    :param stored: The stored playback method.
    """
    player = _protocol(AirPlayPlayer, stored)
    # a device that carries no set of speakers, which reports its own features
    player.airplay_discovery_info = None
    return player


@pytest.mark.parametrize(
    ("protocol", "methods", "default"),
    [
        (
            _protocol(PlayerProtocol, features=QUEUE_FEATURES),
            {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
        (
            _protocol(PlayerProtocol, features=NO_QUEUE_FEATURES),
            {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _protocol(_RequiresFlowModeProtocol, features=QUEUE_FEATURES),
            {PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _protocol(_NoFlowModeProtocol, features=NO_QUEUE_FEATURES),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
        (
            _raumfeld(),
            {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.CONTINUOUS,
        ),
        (
            _protocol(_MSXProtocol, features=NO_QUEUE_FEATURES),
            {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.TRACK_BY_TRACK,
        ),
        (_universal_group(), {PlaybackMethod.CONTINUOUS}, PlaybackMethod.CONTINUOUS),
        (_sync_group(True), {PlaybackMethod.CONTINUOUS}, PlaybackMethod.CONTINUOUS),
        (
            _sync_group(False),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
        (
            _sync_group(None),
            {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS},
            PlaybackMethod.PLAYER_QUEUE,
        ),
    ],
    ids=[
        "takes_a_next_track",
        "takes_no_next_track",
        "outside_provider_requires_flow_mode",
        "outside_provider_requires_no_flow_mode",
        "raumfeld",
        "msx_bridge",
        "universal_group",
        "sync_group_leader_in_flow_mode",
        "sync_group_leader_track_by_track",
        "sync_group_without_leader",
    ],
)
def test_methods_and_default_per_kind_of_protocol(
    protocol: PlayerProtocol, methods: set[PlaybackMethod], default: PlaybackMethod
) -> None:
    """A protocol offers what it can do, and defaults to what it does without a choice."""
    assert protocol.playback_methods == methods
    assert protocol.default_playback_method is default
    assert protocol.playback_method is default


# every protocol class that ships and plays media, with the features it reports, the methods it
# offers and its default
_SHIPPING: list[Any] = [
    pytest.param(AirPlayPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="airplay"),
    pytest.param(
        GenericAirPlayPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="airplay_generic"
    ),
    pytest.param(AirPlaySpeaker, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="airplay_speaker"),
    pytest.param(
        AirPlayControlPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="airplay_control"
    ),
    pytest.param(AlexaPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="alexa"),
    pytest.param(AmpliPiZonePlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="amplipi"),
    pytest.param(
        BluesoundPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        TRACK_BY_TRACK,
        id="bluesound",
    ),
    pytest.param(
        BoseSoundTouchPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        CONTINUOUS,
        id="bose_soundtouch",
    ),
    pytest.param(
        ChromecastPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="chromecast",
    ),
    pytest.param(
        DLNAPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="dlna_takes_a_next_track",
    ),
    pytest.param(
        DLNAPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        CONTINUOUS,
        id="dlna_takes_no_next_track",
    ),
    pytest.param(
        FullyKioskPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        CONTINUOUS,
        id="fully_kiosk",
    ),
    pytest.param(
        HomeAssistantPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        CONTINUOUS,
        id="hass_players",
    ),
    pytest.param(
        HeosPlayer, NO_QUEUE_FEATURES, {TRACK_BY_TRACK, CONTINUOUS}, CONTINUOUS, id="heos"
    ),
    pytest.param(MPDPlayer, NO_QUEUE_FEATURES, {TRACK_BY_TRACK, CONTINUOUS}, CONTINUOUS, id="mpd"),
    pytest.param(
        MusicCastPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="musiccast",
    ),
    pytest.param(
        RaumfeldPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        CONTINUOUS,
        id="raumfeld",
    ),
    pytest.param(
        MediaAssistantPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="roku",
    ),
    pytest.param(
        WamPlayer, NO_QUEUE_FEATURES, {TRACK_BY_TRACK, CONTINUOUS}, CONTINUOUS, id="samsung_wam"
    ),
    pytest.param(
        SendspinPlayer,
        NO_QUEUE_FEATURES,
        {CONTINUOUS},
        CONTINUOUS,
        id="sendspin_legacy_clients_allowed",
    ),
    pytest.param(
        SendspinPlayer,
        QUEUE_FEATURES,
        {PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="sendspin_legacy_clients_off",
    ),
    pytest.param(
        SendspinMultiChannelPlayer,
        QUEUE_FEATURES,
        {PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="sendspin_multi_channel",
    ),
    pytest.param(SnapCastPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="snapcast"),
    pytest.param(SonosPlayer, QUEUE_FEATURES, {PLAYER_QUEUE, CONTINUOUS}, PLAYER_QUEUE, id="sonos"),
    pytest.param(
        SonosS1Player,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="sonos_s1",
    ),
    pytest.param(
        SqueezelitePlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="squeezelite",
    ),
    # a sync group follows its leader, see above
    pytest.param(
        SyncGroupPlayer,
        NO_QUEUE_FEATURES,
        {PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="sync_group_without_leader",
    ),
    pytest.param(
        UniversalGroupPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="universal_group"
    ),
    pytest.param(
        WiimPlayer,
        QUEUE_FEATURES,
        {TRACK_BY_TRACK, PLAYER_QUEUE, CONTINUOUS},
        PLAYER_QUEUE,
        id="wiim",
    ),
    pytest.param(
        YandexStationPlayer,
        NO_QUEUE_FEATURES,
        {TRACK_BY_TRACK, CONTINUOUS},
        CONTINUOUS,
        id="yandex_station",
    ),
    pytest.param(DemoPlayer, NO_QUEUE_FEATURES, {CONTINUOUS}, CONTINUOUS, id="demo"),
]


@pytest.mark.parametrize(("protocol_class", "features", "methods", "default"), _SHIPPING)
def test_methods_and_default_of_every_player_that_ships(
    protocol_class: type[PlayerProtocol],
    features: set[PlayerFeature],
    methods: set[PlaybackMethod],
    default: PlaybackMethod,
) -> None:
    """Every player offers the methods it can do, and keeps the default it plays without a choice."""
    protocol = _protocol(protocol_class)
    # the features of some players depend on their device, here they are the ones it reports
    with patch.object(
        protocol_class, "supported_features", new_callable=PropertyMock, return_value=features
    ):
        assert protocol.playback_methods == methods
        assert protocol.default_playback_method is default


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
    # a Sonos speaker is handed its next track, and leaves track by track out
    assert _protocol(SonosPlayer, stored, QUEUE_FEATURES).playback_method is method


def test_a_stored_method_falls_back_on_a_protocol_that_cannot_do_it() -> None:
    """A protocol that offers the continuous stream only plays one, whatever is stored."""
    protocol = _protocol(PlayerProtocol, "player_queue", NO_QUEUE_FEATURES)

    assert protocol.playback_method is PlaybackMethod.CONTINUOUS
    assert protocol.flow_mode is True


def test_flow_mode_follows_a_change_of_the_features() -> None:
    """A protocol that gains the queue feature leaves flow mode at the next state update."""
    protocol = _protocol(PlayerProtocol, "player_queue", NO_QUEUE_FEATURES)
    assert protocol.flow_mode is True

    protocol._attr_supported_features = set(QUEUE_FEATURES)
    protocol.invalidate_cache()

    assert protocol.playback_method is PlaybackMethod.PLAYER_QUEUE
    assert protocol.flow_mode is False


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
    assert _protocol(_MSXProtocol, stored, NO_QUEUE_FEATURES).flow_mode is flow_mode


# (kind of protocol, a factory of it with a stored playback method, whether it required flow
# mode, whether it showed the flow mode switch, the default of that switch, the provider domain
# of its record)
_KINDS: list[tuple[str, Any, bool, bool, bool, str]] = [
    (
        "takes_a_next_track",
        lambda stored: _protocol(PlayerProtocol, stored, QUEUE_FEATURES),
        False,
        True,
        False,
        "chromecast",
    ),
    (
        "takes_no_next_track",
        lambda stored: _protocol(PlayerProtocol, stored, NO_QUEUE_FEATURES),
        True,
        False,
        False,
        "heos",
    ),
    ("raumfeld", _raumfeld, False, True, True, "raumfeld"),
    (
        "msx_bridge",
        lambda stored: _protocol(_MSXProtocol, stored, NO_QUEUE_FEATURES),
        False,
        True,
        False,
        "msx_bridge",
    ),
    (
        "sendspin_legacy_clients_allowed",
        lambda stored: _protocol(PlayerProtocol, stored, NO_QUEUE_FEATURES),
        True,
        False,
        False,
        "sendspin",
    ),
    (
        "sendspin_legacy_clients_off",
        lambda stored: _protocol(PlayerProtocol, stored, QUEUE_FEATURES),
        False,
        False,
        False,
        "sendspin",
    ),
    ("airplay", _airplay, True, False, False, "airplay"),
    ("universal_group", _universal_group, True, False, False, "universal_group"),
]


def _flow_mode_before(required_flow_mode: bool, switch: bool | None) -> bool:
    """
    Return whether a protocol played in flow mode by the rule before the playback method.

    :param required_flow_mode: Whether the protocol required flow mode.
    :param switch: The value of its flow mode switch: stored, else the default of the switch,
        None for a protocol that did not show the switch.
    """
    return switch is True or required_flow_mode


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
    ("factory", "required_flow_mode", "had_switch", "switch_default", "domain", "stored_switch"),
    [
        pytest.param(
            factory,
            required_flow_mode,
            had_switch,
            switch_default,
            domain,
            stored,
            id=f"{kind}-{stored}",
        )
        for kind, factory, required_flow_mode, had_switch, switch_default, domain in _KINDS
        # a protocol without the switch did not read a value it still held
        for stored in (None, True, False)
    ],
)
def test_nothing_plays_differently_after_the_upgrade(
    factory: Any,
    required_flow_mode: bool,
    had_switch: bool,
    switch_default: bool,
    domain: str,
    stored_switch: bool | None,
) -> None:
    """Every kind of protocol plays in flow mode after the upgrade exactly when it did before."""
    switch = (switch_default if stored_switch is None else stored_switch) if had_switch else None
    before = _flow_mode_before(required_flow_mode, switch)

    after = factory(_stored_after_upgrade(domain, stored_switch)).flow_mode

    assert after is before


@pytest.mark.parametrize(("leader_flow_mode", "flow_mode"), [(True, True), (False, False)])
def test_a_sync_group_follows_its_leader(leader_flow_mode: bool, flow_mode: bool) -> None:
    """A sync group shows no playback method and plays in flow mode as its leader does."""
    assert _sync_group(leader_flow_mode).flow_mode is flow_mode


def test_a_sync_group_follows_a_new_leader() -> None:
    """A sync group that gets a leader in flow mode plays in flow mode from the next state update."""
    group = _sync_group(None)
    assert group.flow_mode is False

    group.sync_leader = MagicMock(flow_mode=True)
    group.invalidate_cache()

    assert group.playback_method is PlaybackMethod.CONTINUOUS
    assert group.flow_mode is True


def _names_defined_by(node: ast.stmt) -> set[str]:
    """
    Return the names a statement in a class body defines.

    :param node: The statement.
    """
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return {node.name}
    targets = node.targets if isinstance(node, ast.Assign) else []
    if isinstance(node, ast.AnnAssign):
        targets = [node.target]
    return {target.id for target in targets if isinstance(target, ast.Name)}


def test_no_provider_in_the_repo_overrides_requires_flow_mode() -> None:
    """Every player provider in the repo declares its playback methods instead."""
    providers_dir = Path(music_assistant.providers.__file__).parent
    overrides = [
        f"{path.relative_to(providers_dir)}:{node.lineno}"
        for path in sorted(providers_dir.rglob("*.py"))
        for class_node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(class_node, ast.ClassDef)
        for node in class_node.body
        if "requires_flow_mode" in _names_defined_by(node)
    ]

    assert overrides == []


def test_a_class_that_overrides_requires_flow_mode_is_warned_about_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning names the class once, however many players it has."""
    with caplog.at_level(logging.WARNING):

        class _OutsideProtocol(MockProtocol):
            """A protocol of a provider from outside the repo that says it needs flow mode."""

            @property
            def requires_flow_mode(self) -> bool:
                """Return that it needs flow mode."""
                return True

        class _DeclaringProtocol(MockProtocol):
            """A protocol that declares its playback methods."""

            @property
            def playback_methods(self) -> set[PlaybackMethod]:
                """Return the continuous stream only."""
                return {PlaybackMethod.CONTINUOUS}

        provider = MockProvider("outside")
        players = [_OutsideProtocol(provider, f"player_{index}", "Player") for index in (1, 2)]
        _DeclaringProtocol(provider, "player_3", "Player")

    assert all(player.playback_methods == {PlaybackMethod.CONTINUOUS} for player in players)
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "requires_flow_mode" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "_OutsideProtocol overrides requires_flow_mode" in warnings[0]
    assert "declare playback_methods instead" in warnings[0]
