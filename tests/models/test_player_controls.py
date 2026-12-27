"""
Tests for Player control auto-select and explicit config logic.

Covers the power_control, volume_control, and mute_control properties
on the Player model, including:
- Explicit config values (native, fake, none)
- Explicit config pointing to a protocol or player control
- Auto-select without selection: native -> active output -> any audio protocol -> none;
  a native step-only volume control does not fall back to an absolute protocol
- Auto-select with "auto" selected: active output while it plays -> native ->
  idle active output -> any audio protocol -> none; native step-only volume is authoritative
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.constants import (
    PLAYER_CONTROL_FAKE,
    PLAYER_CONTROL_NATIVE,
    PLAYER_CONTROL_NONE,
)
from music_assistant_models.enums import PlaybackState, PlayerFeature, PlayerType, ProtocolRole
from music_assistant_models.player_control import PlayerControl

from music_assistant.constants import (
    CONF_MUTE_CONTROL,
    CONF_POWER_CONTROL,
    CONF_POWER_CONTROL_CUTS_POWER,
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    CONF_VOLUME_CONTROL,
    PLAYER_CONTROL_PROTOCOL,
)
from music_assistant.models.player import Player
from music_assistant.models.player_protocol import PlayerProtocol
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass

_PROTO_DOMAIN = "test_protocol"

# the volume and mute control of a player, with the feature each resolves for
_CONTROLS = pytest.mark.parametrize(
    ("feature", "control"),
    [
        (PlayerFeature.VOLUME_SET, "_volume_control"),
        (PlayerFeature.VOLUME_MUTE, "_mute_control"),
    ],
)


@pytest.fixture
def mock_mass() -> MagicMock:
    """Create a mock MusicAssistant instance."""
    mass = mock_player_mass()
    mass.loop = None
    mass.config.get_player_value = MagicMock(return_value=None)
    mass.config.get_raw_core_config_value = MagicMock(return_value="GLOBAL")
    mass.get_providers = MagicMock(return_value=[])
    return mass


def _make_config_side_effect(
    overrides: dict[str, str | bool | None],
) -> Any:
    """Create a side_effect for get_player_value."""

    def _side_effect(_pid: str, key: str, *_args: Any) -> str | bool | None:
        return overrides.get(key)

    return _side_effect


def _select_auto(mock_mass: MagicMock) -> None:
    """Select "auto" as the volume and mute control of the players."""
    mock_mass.config.get_player_value = MagicMock(
        side_effect=_make_config_side_effect(
            {
                CONF_VOLUME_CONTROL: PLAYER_CONTROL_PROTOCOL,
                CONF_MUTE_CONTROL: PLAYER_CONTROL_PROTOCOL,
            }
        )
    )


def _create_player(
    mock_mass: MagicMock,
    features: set[PlayerFeature] | None = None,
) -> Player:
    """Create a player whose native protocol has the given features."""
    provider = MockProvider("test", mass=mock_mass)
    player, protocol = attach_mock(provider, "main_player", "Main")
    protocol._attr_supported_features = features or set()
    player._cache.clear()
    return player


def _own(player: Player) -> PlayerProtocol:
    """Return the native protocol of a player."""
    assert player.own_protocol is not None
    return player.own_protocol


def _create_protocol(
    mock_mass: MagicMock,
    player_id: str,
    features: set[PlayerFeature],
    available: bool = True,
) -> MockProtocol:
    """Create an audio protocol that is attached to no player yet (see _link_protocols)."""
    provider = MockProvider(_PROTO_DOMAIN, mass=mock_mass)
    protocol = MockProtocol(provider, player_id, f"Protocol {player_id}", ProtocolRole.AUDIO)
    protocol._attr_supported_features = features
    protocol._attr_available = available
    mock_mass.players._protocols[player_id] = protocol
    return protocol


def _make_protocol_link(protocol_id: str, protocol_domain: str = _PROTO_DOMAIN) -> tuple[str, str]:
    """Name an audio protocol and the domain of its provider, for _link_protocols."""
    return protocol_id, protocol_domain


def _link_protocols(
    player: Player,
    protocols: list[tuple[str, str]],
    active_protocol_id: str | None = None,
) -> None:
    """Attach audio protocols to a player and optionally make one the active output."""
    for protocol_id, domain in protocols:
        protocol = player.mass.players._protocols[protocol_id]
        cast("MockProvider", protocol.provider).domain = domain
        player.add_protocol(protocol, ProtocolRole.AUDIO)
        protocol.set_player(player)
    if active_protocol_id is not None:
        player.set_active_output_protocol(active_protocol_id)
    player._cache.clear()


class TestPowerControlExplicitConfig:
    """Test power_control with explicit config values."""

    def test_explicit_native(self, mock_mass: MagicMock) -> None:
        """Power control returns native when explicitly configured and feature is supported."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        # NATIVE control requires the player to actually advertise POWER —
        # otherwise the getter degrades to NONE (e.g. when a group player
        # drops POWER from its feature set on upgrade but its stale config
        # still says NATIVE).
        player = _create_player(mock_mass, features={PlayerFeature.POWER})
        assert player._power_control == PLAYER_CONTROL_NATIVE

    def test_explicit_native_degrades_when_feature_missing(self, mock_mass: MagicMock) -> None:
        """Stale NATIVE config falls back to NONE when the player no longer advertises POWER."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        # no POWER in features → the explicit NATIVE in config is invalid
        player = _create_player(mock_mass)
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_explicit_fake(self, mock_mass: MagicMock) -> None:
        """Power control returns fake when explicitly configured."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: PLAYER_CONTROL_FAKE})
        )
        player = _create_player(mock_mass)
        assert player._power_control == PLAYER_CONTROL_FAKE

    def test_explicit_none(self, mock_mass: MagicMock) -> None:
        """Power control returns none when explicitly configured."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: PLAYER_CONTROL_NONE})
        )
        player = _create_player(mock_mass, features={PlayerFeature.POWER})
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_explicit_protocol_id_ignored(self, mock_mass: MagicMock) -> None:
        """Protocol player IDs are not valid for power control; falls through to auto-select."""
        _create_protocol(mock_mass, "protocol_1", {PlayerFeature.POWER}, available=True)
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: "protocol_1"})
        )
        mock_mass.players.get_player_control = MagicMock(return_value=None)
        player = _create_player(mock_mass)
        # protocols handle their own power at the protocol level
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_explicit_protocol_unavailable_falls_through(self, mock_mass: MagicMock) -> None:
        """When explicitly set to unavailable protocol, falls to auto-select."""
        _create_protocol(mock_mass, "protocol_1", {PlayerFeature.POWER}, available=False)
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: "protocol_1"})
        )
        mock_mass.players.get_player_control = MagicMock(return_value=None)
        player = _create_player(mock_mass)
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_explicit_player_control_id(self, mock_mass: MagicMock) -> None:
        """Power control returns player control ID when set and control exists."""
        control = MagicMock()
        control.id = "ext_control_1"
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: "ext_control_1"})
        )
        mock_mass.players.get_player_control = MagicMock(return_value=control)
        player = _create_player(mock_mass)
        assert player._power_control == "ext_control_1"


class TestPowerControlAutoSelect:
    """Test power_control auto-select logic (config is None or 'auto')."""

    def test_auto_prefers_native(self, mock_mass: MagicMock) -> None:
        """Auto-select returns native when player supports POWER feature."""
        player = _create_player(mock_mass, features={PlayerFeature.POWER})
        assert player._power_control == PLAYER_CONTROL_NATIVE

    def test_auto_does_not_use_protocol(self, mock_mass: MagicMock) -> None:
        """Auto-select does not use protocols for power; they handle it themselves."""
        _create_protocol(mock_mass, "proto_power", {PlayerFeature.POWER})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_power")],
            active_protocol_id="proto_power",
        )
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_auto_returns_none_without_active_protocol(self, mock_mass: MagicMock) -> None:
        """Auto-select returns NONE when protocol exists but is not active."""
        _create_protocol(mock_mass, "proto_power", {PlayerFeature.POWER})
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_power")])
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_auto_returns_none_when_nothing_available(self, mock_mass: MagicMock) -> None:
        """Auto-select returns NONE when no native and no protocols."""
        player = _create_player(mock_mass)
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_auto_with_config_set_to_auto(self, mock_mass: MagicMock) -> None:
        """Explicit 'auto' config value triggers the same auto-select."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL: "auto"})
        )
        player = _create_player(mock_mass, features={PlayerFeature.POWER})
        assert player._power_control == PLAYER_CONTROL_NATIVE


class TestOfflineByPowerControl:
    """A player is off, or starting up, at an external power control that cuts its power."""

    def _smart_plug(
        self, mock_mass: MagicMock, power_state: bool, cuts_power: bool = True
    ) -> PlayerControl:
        """
        Make an external control the power control of every player.

        :param power_state: Whether the control is switched on.
        :param cuts_power: Whether the players are set to have their power cut by it.
        :return: The control.
        """
        control = PlayerControl(
            id="switch.smart_plug",
            provider="hass",
            name="Smart plug",
            supports_power=True,
            power_state=power_state,
        )
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect(
                {CONF_POWER_CONTROL: control.id, CONF_POWER_CONTROL_CUTS_POWER: cuts_power}
            )
        )
        mock_mass.players.get_player_control = MagicMock(
            side_effect=lambda control_id: control if control_id == control.id else None
        )
        return control

    def _player_on_a_plug(
        self,
        mock_mass: MagicMock,
        power_state: bool,
        reachable: bool = False,
        cuts_power: bool = True,
        player_type: PlayerType = PlayerType.PLAYER,
    ) -> Player:
        """
        Create a player whose power control is an external control.

        :param power_state: Whether the control is switched on.
        :param reachable: Whether the own protocol of the player reaches its device.
        :param cuts_power: Whether the player is set to have its power cut by the control.
        :param player_type: The type of the player.
        """
        self._smart_plug(mock_mass, power_state, cuts_power)
        player = _create_player(mock_mass)
        _own(player)._attr_type = player_type
        _own(player)._attr_available = reachable
        player._cache.clear()
        player.set_initialized()
        player.update_state(signal_event=False)
        return player

    def _with_receiver(self, mock_mass: MagicMock, player: Player) -> None:
        """Attach an audio protocol that still reaches the device of a player."""
        _create_protocol(mock_mass, "airplay_1", {PlayerFeature.PLAY_MEDIA})
        _link_protocols(player, [_make_protocol_link("airplay_1", "airplay")])
        player.refresh_state(signal_event=False)

    @pytest.mark.parametrize("reachable", [False, True], ids=["unreachable", "reachable"])
    def test_control_off_reports_available_and_off(
        self, mock_mass: MagicMock, reachable: bool
    ) -> None:
        """A player whose control is off is available and off, whatever its protocol reads."""
        player = self._player_on_a_plug(mock_mass, power_state=False, reachable=reachable)

        assert player.power_control_cuts_power is True
        assert player.offline_by_power_control is True
        assert player.available_for_playback is False
        assert player.available is True
        assert player.powered is False

    def test_another_protocol_that_reads_available_does_not_tell(
        self, mock_mass: MagicMock
    ) -> None:
        """A player whose control is off is off, whatever a receiver of it reads."""
        player = self._player_on_a_plug(mock_mass, power_state=False)
        self._with_receiver(mock_mass, player)

        assert player._reachable is True
        assert player.offline_by_power_control is True
        assert player.available_for_playback is False
        assert player.available is True
        assert player.powered is False

    def test_control_on_reports_unavailable(self, mock_mass: MagicMock) -> None:
        """An unreachable device whose control is on is a real fault: unavailable."""
        player = self._player_on_a_plug(mock_mass, power_state=True)

        assert player.offline_by_power_control is False
        assert player.available is False

    @pytest.mark.parametrize("reachable", [False, True], ids=["unreachable", "reachable"])
    def test_starting_up_keeps_it_available_and_not_playable(
        self, mock_mass: MagicMock, reachable: bool
    ) -> None:
        """A player that starts up is available and on, and can not be played to yet."""
        player = self._player_on_a_plug(mock_mass, power_state=True, reachable=reachable)
        player.set_startup_ends_at(1030.0)
        player.update_state(signal_event=False)

        assert player.startup_ends_at == 1030.0
        assert player.offline_by_power_control is True
        assert player.available_for_playback is False
        assert player.available is True
        assert player.powered is True

    def test_the_end_of_the_startup_shows_at_the_next_state_calculation(
        self, mock_mass: MagicMock
    ) -> None:
        """A start-up time that is over changes the player's state at its next update."""
        player = self._player_on_a_plug(mock_mass, power_state=True)
        player.set_startup_ends_at(1030.0)
        player.update_state(signal_event=False)
        assert player.available is True

        player.set_startup_ends_at(None)
        player.update_state(signal_event=False)

        assert player.offline_by_power_control is False
        assert player.available is False

    def test_player_whose_control_is_on_plays_through_another_protocol(
        self, mock_mass: MagicMock
    ) -> None:
        """With its control on and no start-up time running, a player plays through what reaches it."""
        player = self._player_on_a_plug(mock_mass, power_state=True)
        self._with_receiver(mock_mass, player)

        assert player.offline_by_power_control is False
        assert player.available_for_playback is True
        assert player.available is True

    @pytest.mark.parametrize("reachable", [False, True], ids=["unreachable", "reachable"])
    def test_a_control_that_does_not_cut_the_power_is_a_plain_switch(
        self, mock_mass: MagicMock, reachable: bool
    ) -> None:
        """Without the setting, a player is there as long as its protocols reach it."""
        player = self._player_on_a_plug(
            mock_mass, power_state=False, reachable=reachable, cuts_power=False
        )
        player.set_startup_ends_at(1030.0)
        player.update_state(signal_event=False)

        assert player.power_control_cuts_power is False
        assert player.offline_by_power_control is False
        assert player.available_for_playback is reachable
        assert player.available is reachable
        assert player.powered is False

    def test_group_players_are_left_out(self, mock_mass: MagicMock) -> None:
        """A group player keeps reporting its own availability."""
        player = self._player_on_a_plug(mock_mass, power_state=False, player_type=PlayerType.GROUP)

        assert player.power_control_cuts_power is False
        assert player.offline_by_power_control is False
        assert player.available is False

    def test_native_power_control_reports_unavailable(self, mock_mass: MagicMock) -> None:
        """Without an external power control the setting counts for nothing."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_POWER_CONTROL_CUTS_POWER: True})
        )
        player = _create_player(mock_mass, features={PlayerFeature.POWER})
        _own(player)._attr_available = False
        player.set_initialized()
        player.update_state(signal_event=False)

        assert player._power_control == PLAYER_CONTROL_NATIVE
        assert player.power_control_cuts_power is False
        assert player.offline_by_power_control is False
        assert player.available is False

    def test_device_cut_off_mid_song_reports_idle(self, mock_mass: MagicMock) -> None:
        """A device that lost power while playing plays nothing, whatever it last reported."""
        control = self._smart_plug(mock_mass, power_state=False)
        player = _create_player(mock_mass)
        _own(player)._attr_playback_state = PlaybackState.PLAYING
        player.set_initialized()
        player.update_state(signal_event=False)

        assert player.playback_state == PlaybackState.IDLE

        # once its power is back, it reports its own state again
        control.power_state = True
        player.refresh_state(signal_event=False)
        state_when_back = player.state
        assert state_when_back.playback_state == PlaybackState.PLAYING

    def test_disabled_player_is_not_available_for_playback(self, mock_mass: MagicMock) -> None:
        """A disabled player can not be played to, even when its provider keeps it listed."""
        player = _create_player(mock_mass)
        player._config.enabled = False
        player._cache.clear()

        assert player._reachable is True
        assert player.available_for_playback is False


class TestVolumeControlExplicitConfig:
    """Test volume_control with explicit config values."""

    def test_explicit_native(self, mock_mass: MagicMock) -> None:
        """Volume control returns native when explicitly configured."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        # NATIVE control requires the player to actually advertise VOLUME_SET —
        # otherwise the getter drops the stale value and falls back to auto-select.
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_SET})
        assert player._volume_control == PLAYER_CONTROL_NATIVE

    def test_explicit_native_degrades_when_feature_missing(self, mock_mass: MagicMock) -> None:
        """Stale NATIVE config falls back to NONE when the player no longer advertises VOLUME_SET."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        assert player._volume_control == PLAYER_CONTROL_NONE
        # the resolved control is what the final feature set is derived from, so the state has
        # to be recalculated to prove the invalid control does not put VOLUME_SET back
        player.set_initialized()
        player.update_state(signal_event=False)
        assert PlayerFeature.VOLUME_SET not in player.supported_features

    def test_explicit_native_degrades_to_protocol(self, mock_mass: MagicMock) -> None:
        """Stale NATIVE config degrades to a protocol that can drive the volume."""
        _create_protocol(mock_mass, "proto_vol", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_vol")])
        assert player._volume_control == "proto_vol"

    def test_explicit_none(self, mock_mass: MagicMock) -> None:
        """Volume control returns none even with native support."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_NONE})
        )
        player = _create_player(
            mock_mass,
            features={PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_STEP},
        )
        assert player._volume_control == PLAYER_CONTROL_NONE

        player.set_initialized()
        player.update_state(signal_event=False)

        assert PlayerFeature.VOLUME_SET not in player.supported_features
        assert PlayerFeature.VOLUME_STEP not in player.supported_features

    def test_explicit_protocol_id(self, mock_mass: MagicMock) -> None:
        """Volume control returns protocol when set and available."""
        _create_protocol(mock_mass, "vol_player", {PlayerFeature.VOLUME_SET}, available=True)
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: "vol_player"})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("vol_player")])
        assert player._volume_control == "vol_player"


class TestVolumeControlAutoSelect:
    """Test volume_control auto-select logic."""

    def test_auto_prefers_native(self, mock_mass: MagicMock) -> None:
        """Auto-select returns native when player supports VOLUME_SET."""
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_SET})
        assert player._volume_control == PLAYER_CONTROL_NATIVE

    def test_auto_falls_back_to_protocol(self, mock_mass: MagicMock) -> None:
        """Auto-select returns protocol for volume."""
        _create_protocol(mock_mass, "proto_vol", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_vol")])
        assert player._volume_control == "proto_vol"

    def test_auto_prefers_native_step_over_absolute_protocol(self, mock_mass: MagicMock) -> None:
        """Native step-only volume does not inherit absolute volume from a linked protocol."""
        _create_protocol(mock_mass, "proto_vol", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_STEP})
        _link_protocols(player, [_make_protocol_link("proto_vol")], active_protocol_id="proto_vol")

        assert player._volume_control == PLAYER_CONTROL_NONE

        player.set_initialized()
        player.update_state(signal_event=False)
        assert PlayerFeature.VOLUME_STEP in player.supported_features
        assert PlayerFeature.VOLUME_SET not in player.supported_features

    def test_auto_returns_none_when_nothing_available(self, mock_mass: MagicMock) -> None:
        """Auto-select returns NONE when nothing supports volume."""
        player = _create_player(mock_mass)
        assert player._volume_control == PLAYER_CONTROL_NONE


class TestMuteControlExplicitConfig:
    """Test mute_control with explicit config values."""

    def test_explicit_native(self, mock_mass: MagicMock) -> None:
        """Mute control returns native when explicitly configured."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        # NATIVE control requires the player to actually advertise VOLUME_MUTE —
        # otherwise the getter drops the stale value and falls back to auto-select.
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_MUTE})
        assert player._mute_control == PLAYER_CONTROL_NATIVE

    def test_explicit_native_degrades_when_feature_missing(self, mock_mass: MagicMock) -> None:
        """Stale NATIVE config falls back to NONE when the player no longer advertises the feature."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        assert player._mute_control == PLAYER_CONTROL_NONE
        # the resolved control is what the final feature set is derived from, so the state has
        # to be recalculated to prove the invalid control does not put VOLUME_MUTE back
        player.set_initialized()
        player.update_state(signal_event=False)
        assert PlayerFeature.VOLUME_MUTE not in player.supported_features

    def test_explicit_native_degrades_to_protocol(self, mock_mass: MagicMock) -> None:
        """Stale NATIVE config degrades to a protocol that can drive the mute."""
        _create_protocol(mock_mass, "proto_mute", {PlayerFeature.VOLUME_MUTE})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_mute")])
        assert player._mute_control == "proto_mute"

    def test_explicit_none(self, mock_mass: MagicMock) -> None:
        """Mute control returns none when explicitly configured."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_NONE})
        )
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_MUTE})
        assert player._mute_control == PLAYER_CONTROL_NONE

    def test_explicit_fake(self, mock_mass: MagicMock) -> None:
        """Mute control returns fake when explicitly configured and a volume control exists."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_FAKE})
        )
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_SET})
        assert player._mute_control == PLAYER_CONTROL_FAKE

    def test_explicit_fake_degrades_without_volume_control(self, mock_mass: MagicMock) -> None:
        """Fake mute drives the volume control, so it degrades to NONE without one."""
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect(
                {
                    CONF_MUTE_CONTROL: PLAYER_CONTROL_FAKE,
                    CONF_VOLUME_CONTROL: PLAYER_CONTROL_NONE,
                }
            )
        )
        # a native mute capability is irrelevant here: the user explicitly picked fake
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_MUTE})
        assert player._mute_control == PLAYER_CONTROL_NONE
        assert PlayerFeature.VOLUME_MUTE not in player.supported_features


class TestMuteControlAutoSelect:
    """Test mute_control auto-select logic."""

    def test_auto_prefers_native(self, mock_mass: MagicMock) -> None:
        """Auto-select returns native when player supports VOLUME_MUTE."""
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_MUTE})
        assert player._mute_control == PLAYER_CONTROL_NATIVE

    def test_auto_falls_back_to_protocol(self, mock_mass: MagicMock) -> None:
        """Auto-select returns protocol for mute."""
        _create_protocol(mock_mass, "proto_mute", {PlayerFeature.VOLUME_MUTE})
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_mute")])
        assert player._mute_control == "proto_mute"

    def test_auto_returns_none_when_nothing_available(self, mock_mass: MagicMock) -> None:
        """Auto-select returns NONE when nothing supports mute."""
        player = _create_player(mock_mass)
        assert player._mute_control == PLAYER_CONTROL_NONE


class TestProtocolPlayerPreferActive:
    """Test that auto-select prefers the active output protocol."""

    def test_prefers_active_protocol(self, mock_mass: MagicMock) -> None:
        """Auto-select prefers the active output protocol."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
            active_protocol_id="proto_b",
        )
        assert player._volume_control == "proto_b"

    def test_falls_back_to_any_when_no_active(self, mock_mass: MagicMock) -> None:
        """When no active protocol, falls back to first available."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player._volume_control == "proto_a"

    def test_power_requires_active_protocol(self, mock_mass: MagicMock) -> None:
        """Power auto-select requires active protocol; returns NONE without one."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.POWER})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a")],
        )
        # no active protocol set -> power returns NONE
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_power_ignores_active_protocol(self, mock_mass: MagicMock) -> None:
        """Power auto-select does not use protocols even when active."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.POWER})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a")],
            active_protocol_id="proto_a",
        )
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_volume_skips_unavailable_protocol(self, mock_mass: MagicMock) -> None:
        """Volume auto-select skips unavailable protocols."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET}, available=False)
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET}, available=True)
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player._volume_control == "proto_b"


class TestIdleActiveOutput:
    """Test the volume and mute control of a player whose active output plays nothing."""

    @_CONTROLS
    def test_idle_output_gives_way_to_own_protocol(
        self, mock_mass: MagicMock, feature: PlayerFeature, control: str
    ) -> None:
        """With "auto" selected, an idle active output leaves the control to the own protocol."""
        _select_auto(mock_mass)
        _create_protocol(mock_mass, "proto_a", {feature})
        player = _create_player(mock_mass, features={feature})
        _link_protocols(player, [_make_protocol_link("proto_a", "airplay")], "proto_a")
        assert getattr(player, control) == PLAYER_CONTROL_NATIVE

    @_CONTROLS
    @pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
    def test_rendering_output_keeps_the_control(
        self, mock_mass: MagicMock, feature: PlayerFeature, control: str, state: PlaybackState
    ) -> None:
        """With "auto" selected, an active output that plays or is paused keeps the control."""
        _select_auto(mock_mass)
        protocol = _create_protocol(mock_mass, "proto_a", {feature})
        protocol._attr_playback_state = state
        player = _create_player(mock_mass, features={feature})
        _link_protocols(player, [_make_protocol_link("proto_a", "airplay")], "proto_a")
        assert getattr(player, control) == "proto_a"

    @_CONTROLS
    @pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
    def test_rendering_output_leaves_the_control_to_own_protocol_without_a_selection(
        self, mock_mass: MagicMock, feature: PlayerFeature, control: str, state: PlaybackState
    ) -> None:
        """Without a selection the own protocol keeps the control from an output that plays."""
        protocol = _create_protocol(mock_mass, "proto_a", {feature})
        protocol._attr_playback_state = state
        player = _create_player(mock_mass, features={feature})
        _link_protocols(player, [_make_protocol_link("proto_a", "airplay")], "proto_a")
        assert getattr(player, control) == PLAYER_CONTROL_NATIVE

    @_CONTROLS
    def test_idle_output_keeps_the_control_without_own_control(
        self, mock_mass: MagicMock, feature: PlayerFeature, control: str
    ) -> None:
        """A player whose own protocol has no such control keeps it on its idle active output."""
        _create_protocol(mock_mass, "proto_a", {feature})
        _create_protocol(mock_mass, "proto_b", {feature})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a"), _make_protocol_link("proto_b")],
            "proto_b",
        )
        assert getattr(player, control) == "proto_b"


class TestControlDomainPriority:
    """Test the protocol domain order that the ambient volume/mute fallback applies."""

    def test_prefers_domain_that_takes_commands_while_idle(self, mock_mass: MagicMock) -> None:
        """A domain that accepts commands while idle owns the volume."""
        _create_protocol(mock_mass, "airplay_child", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "cast_child", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        # airplay links first, but only cast can take a volume command while idle
        _link_protocols(
            player,
            [
                _make_protocol_link("airplay_child", protocol_domain="airplay"),
                _make_protocol_link("cast_child", protocol_domain="chromecast"),
            ],
        )
        assert player._volume_control == "cast_child"

    def test_unknown_domain_sorts_last(self, mock_mass: MagicMock) -> None:
        """A domain outside the priority table loses from a known one."""
        _create_protocol(mock_mass, "other_child", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "sendspin_child", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("other_child", protocol_domain="something_else"),
                _make_protocol_link("sendspin_child", protocol_domain="sendspin"),
            ],
        )
        assert player._volume_control == "sendspin_child"

    def test_volume_and_mute_may_land_on_different_siblings(self, mock_mass: MagicMock) -> None:
        """
        Volume and mute resolve independently, so they can pick different interfaces.

        A DLNA renderer derives VOLUME_SET and VOLUME_MUTE from separate
        RenderingControl actions, so it may advertise one without the other. The
        ambient controls then split across siblings; only the output-scoped
        variants keep a resolution inside one signal path.
        """
        _create_protocol(mock_mass, "dlna_child", {PlayerFeature.VOLUME_SET})
        _create_protocol(
            mock_mass,
            "airplay_child",
            {PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE},
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("dlna_child", protocol_domain="dlna"),
                _make_protocol_link("airplay_child", protocol_domain="airplay"),
            ],
        )
        # dlna outranks airplay for volume, but has no mute to offer
        assert player._volume_control == "dlna_child"
        assert player._mute_control == "airplay_child"
        # the output-scoped variants stay within the named signal path
        assert player.volume_control_for_output("dlna_child") == "dlna_child"
        assert player.mute_control_for_output("dlna_child") == PLAYER_CONTROL_NONE


class TestPreferredOutputProtocolAutoValue:
    """Test that 'auto' preferred output protocol is treated as no preference."""

    def test_preferred_auto_power_ignores_protocol(self, mock_mass: MagicMock) -> None:
        """With preferred='auto', power control does not use protocols."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.POWER})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_PREFERRED_OUTPUT_PROTOCOL: "auto"})
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a")],
            active_protocol_id="proto_a",
        )
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_preferred_auto_falls_back_for_volume(self, mock_mass: MagicMock) -> None:
        """With preferred='auto', volume control falls back to any linked protocol."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_PREFERRED_OUTPUT_PROTOCOL: "auto"})
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a")],
        )
        # volume doesn't require active, so it falls back to linked protocol
        assert player._volume_control == "proto_a"

    def test_preferred_auto_no_active_power_returns_none(self, mock_mass: MagicMock) -> None:
        """With preferred='auto' and no active protocol, power returns NONE."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.POWER})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_PREFERRED_OUTPUT_PROTOCOL: "auto"})
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [_make_protocol_link("proto_a")],
        )
        assert player._power_control == PLAYER_CONTROL_NONE

    def test_preferred_pointing_at_another_players_output_is_ignored(
        self, mock_mass: MagicMock
    ) -> None:
        """A preference left behind by a relink does not steal another speaker's output."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "other_proto", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_PREFERRED_OUTPUT_PROTOCOL: "other_proto"})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player._volume_control == "proto_a"


class TestActiveOutputProtocolClearCancellation:
    """Test that setting the active output protocol cancels a pending clear."""

    def test_set_cancels_pending_clear_task(self, mock_mass: MagicMock) -> None:
        """
        Setting a protocol cancels the scheduled clear for the same player.

        This is the mechanism that stops a new session's freshly set protocol
        from being wiped by a clear scheduled after the previous group stop.
        """
        player = _create_player(mock_mass)

        player.set_active_output_protocol("ap_1")

        mock_mass.cancel_task.assert_called_once_with(f"clear_active_protocol_{player.player_id}")


class TestControlForOutput:
    """Test the output-scoped volume/mute control resolution."""

    def test_resolves_named_output_without_active_protocol(self, mock_mass: MagicMock) -> None:
        """
        The named output owns the volume even when no protocol is marked active.

        This is the ordering trap the ambient volume_control falls into: with nothing
        active it picks a sibling interface, which made a joining AirPlay speaker
        decide another control owned the volume and play at unity gain.
        """
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        # the ambient answer picks the first linked protocol, the output-scoped one
        # answers for the interface that is actually about to render
        assert player._volume_control == "proto_a"
        assert player.volume_control_for_output("proto_b") == "proto_b"

    def test_ignores_active_protocol_pointing_elsewhere(self, mock_mass: MagicMock) -> None:
        """A protocol marked active does not override the named output."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
            active_protocol_id="proto_a",
        )
        assert player.volume_control_for_output("proto_b") == "proto_b"

    def test_returns_none_when_output_lacks_feature(self, mock_mass: MagicMock) -> None:
        """No fallback to a sibling: an output without the feature does not own it."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", set())
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player._volume_control == "proto_a"
        assert player.volume_control_for_output("proto_b") == PLAYER_CONTROL_NONE

    def test_native_player_owns_the_output_without_a_selection(self, mock_mass: MagicMock) -> None:
        """Without a selection the native protocol owns the level and mute of any output."""
        features = {PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE}
        _create_protocol(mock_mass, "proto_a", features)
        player = _create_player(mock_mass, features=features)
        _link_protocols(player, [_make_protocol_link("proto_a", "airplay")])
        assert player.volume_control_for_output("proto_a") == PLAYER_CONTROL_NATIVE
        assert player.mute_control_for_output("proto_a") == PLAYER_CONTROL_NATIVE

    def test_output_with_the_feature_owns_it_on_a_native_player_too(
        self, mock_mass: MagicMock
    ) -> None:
        """
        The protocol that renders the audio owns its level, also next to native volume.

        The user selected "auto" as the volume control of the player.
        """
        _select_auto(mock_mass)
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", set())
        player = _create_player(mock_mass, features={PlayerFeature.VOLUME_SET})
        _link_protocols(
            player,
            [_make_protocol_link("proto_a"), _make_protocol_link("proto_b", "other_protocol")],
        )
        assert player.volume_control_for_output("proto_a") == "proto_a"
        # an output without the feature leaves the level to the native protocol
        assert player.volume_control_for_output("proto_b") == PLAYER_CONTROL_NATIVE
        assert player.volume_control_for_output("native") == PLAYER_CONTROL_NATIVE

    def test_stale_native_degrades_to_named_output(self, mock_mass: MagicMock) -> None:
        """A stored NATIVE the player can no longer back hands the output to its own protocol."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player.volume_control_for_output("proto_a") == "proto_a"
        # the device-wide resolver must agree, otherwise the two disagree on the same config
        assert player._volume_control == "proto_a"

    def test_stale_native_mute_degrades_to_named_output(self, mock_mass: MagicMock) -> None:
        """The mute resolver applies the same stale-NATIVE rule as the volume one."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_MUTE})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_NATIVE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player.mute_control_for_output("proto_a") == "proto_a"

    def test_explicit_config_wins(self, mock_mass: MagicMock) -> None:
        """An explicitly configured control is a device-wide statement, so it still wins."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: PLAYER_CONTROL_FAKE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player.volume_control_for_output("proto_a") == PLAYER_CONTROL_FAKE

    def test_unknown_output_returns_none(self, mock_mass: MagicMock) -> None:
        """An output that cannot be resolved owns nothing."""
        player = _create_player(mock_mass)
        assert player.volume_control_for_output("nope") == PLAYER_CONTROL_NONE

    def test_mute_resolves_named_output(self, mock_mass: MagicMock) -> None:
        """Mute resolves against the named output the same way volume does."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_MUTE})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_MUTE})
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player._mute_control == "proto_a"
        assert player.mute_control_for_output("proto_b") == "proto_b"

    def test_mute_returns_none_when_output_lacks_feature(self, mock_mass: MagicMock) -> None:
        """An output with volume but no mute does not own the mute."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player.mute_control_for_output("proto_a") == PLAYER_CONTROL_NONE

    def test_explicit_player_id_config_beats_named_output(self, mock_mass: MagicMock) -> None:
        """An explicitly configured control outranks the output carrying the audio."""
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_VOLUME_CONTROL: "proto_a"})
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player.volume_control_for_output("proto_b") == "proto_a"

    def test_does_not_require_output_to_be_available(self, mock_mass: MagicMock) -> None:
        """
        An unavailable reading does not hand the volume to a different interface.

        The caller names the output it is about to stream to, so a stale registry
        reading is no reason to fall back to a sibling that isn't in the signal path.
        """
        _create_protocol(mock_mass, "proto_a", {PlayerFeature.VOLUME_SET})
        _create_protocol(mock_mass, "proto_b", {PlayerFeature.VOLUME_SET}, available=False)
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
            ],
        )
        assert player._volume_control == "proto_a"
        assert player.volume_control_for_output("proto_b") == "proto_b"

    def test_fake_mute_degrades_without_volume_control_on_output(
        self, mock_mass: MagicMock
    ) -> None:
        """Fake mute drives the volume to zero, so it needs a volume control to drive."""
        _create_protocol(mock_mass, "proto_a", set())
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({CONF_MUTE_CONTROL: PLAYER_CONTROL_FAKE})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert player.volume_control_for_output("proto_a") == PLAYER_CONTROL_NONE
        assert player.mute_control_for_output("proto_a") == PLAYER_CONTROL_NONE


# whether an output owns the volume or the mute, with the feature and config key of each
_OWNED_CONTROLS = pytest.mark.parametrize(
    ("feature", "conf_key", "owns"),
    [
        (PlayerFeature.VOLUME_SET, CONF_VOLUME_CONTROL, "output_owns_volume"),
        (PlayerFeature.VOLUME_MUTE, CONF_MUTE_CONTROL, "output_owns_mute"),
    ],
)


class TestOutputOwnsControl:
    """Test whether an output handles the volume and mute of the audio it renders itself."""

    @_OWNED_CONTROLS
    def test_output_that_is_its_own_control_owns_it(
        self, mock_mass: MagicMock, feature: PlayerFeature, conf_key: str, owns: str
    ) -> None:
        """Each output with the feature owns it on a player without a control of its own."""
        _create_protocol(mock_mass, "proto_a", {feature})
        _create_protocol(mock_mass, "proto_b", {feature})
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a"), _make_protocol_link("proto_b")])
        assert getattr(player, owns)("proto_a") is True
        assert getattr(player, owns)("proto_b") is True

    @_OWNED_CONTROLS
    def test_native_control_is_owned_by_the_own_protocol_only(
        self, mock_mass: MagicMock, feature: PlayerFeature, conf_key: str, owns: str
    ) -> None:
        """The control of the device itself is not that of an audio output rendering for it."""
        _create_protocol(mock_mass, "proto_a", {feature})
        player = _create_player(mock_mass, features={feature})
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert getattr(player, owns)("proto_a") is False
        assert getattr(player, owns)(_own(player).protocol_id) is True
        assert getattr(player, owns)("native") is True

    @_OWNED_CONTROLS
    def test_control_of_a_bridge_is_owned_by_the_output_it_rides_on(
        self, mock_mass: MagicMock, feature: PlayerFeature, conf_key: str, owns: str
    ) -> None:
        """A bridge forwards to the output it rides on, and to no other output."""
        _create_protocol(mock_mass, "proto_a", {feature})
        _create_protocol(mock_mass, "proto_b", {feature})
        bridge = _create_protocol(mock_mass, "bridge", {feature})
        bridge._attr_underlying_protocol_id = "proto_a"
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({conf_key: "bridge"})
        )
        player = _create_player(mock_mass)
        _link_protocols(
            player,
            [
                _make_protocol_link("proto_a"),
                _make_protocol_link("proto_b"),
                _make_protocol_link("bridge"),
            ],
        )
        assert getattr(player, owns)("proto_a") is True
        assert getattr(player, owns)("bridge") is True
        assert getattr(player, owns)("proto_b") is False

    @_OWNED_CONTROLS
    def test_control_of_a_sibling_output_is_not_owned(
        self, mock_mass: MagicMock, feature: PlayerFeature, conf_key: str, owns: str
    ) -> None:
        """An output does not own a control the user gave to another output."""
        _create_protocol(mock_mass, "proto_a", {feature})
        _create_protocol(mock_mass, "proto_b", {feature})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({conf_key: "proto_a"})
        )
        player = _create_player(mock_mass)
        _link_protocols(player, [_make_protocol_link("proto_a"), _make_protocol_link("proto_b")])
        assert getattr(player, owns)("proto_a") is True
        assert getattr(player, owns)("proto_b") is False

    @_OWNED_CONTROLS
    @pytest.mark.parametrize("selected", [PLAYER_CONTROL_NONE, PLAYER_CONTROL_FAKE])
    def test_control_that_is_no_protocol_is_owned_by_no_output(
        self,
        mock_mass: MagicMock,
        feature: PlayerFeature,
        conf_key: str,
        owns: str,
        selected: str,
    ) -> None:
        """No output owns a control that none of the protocols of the player stands for."""
        _create_protocol(mock_mass, "proto_a", {feature})
        mock_mass.config.get_player_value = MagicMock(
            side_effect=_make_config_side_effect({conf_key: selected})
        )
        player = _create_player(mock_mass, features={feature})
        _link_protocols(player, [_make_protocol_link("proto_a")])
        assert getattr(player, owns)("proto_a") is False
        assert getattr(player, owns)("native") is False

    @_OWNED_CONTROLS
    def test_unknown_output_owns_nothing(
        self, mock_mass: MagicMock, feature: PlayerFeature, conf_key: str, owns: str
    ) -> None:
        """An output that is not attached to the player owns nothing."""
        player = _create_player(mock_mass, features={feature})
        assert getattr(player, owns)("nope") is False
