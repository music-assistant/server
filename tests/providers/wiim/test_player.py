"""Tests for WiiM player provider."""

import asyncio
import time
from types import MethodType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import PlaybackState, PlayerFeature, PlayerType
from music_assistant_models.errors import InvalidCommand, PlayerCommandFailed
from wiim import PlayingStatus, WiimDevice
from wiim.exceptions import (
    WiimDeviceException,
    WiimInvalidDataException,
    WiimRequestException,
)

from music_assistant.constants import PlaybackQuality
from music_assistant.mass import MusicAssistant
from music_assistant.models.player import Player, PlayerMedia
from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.providers.wiim import player as wiim_player
from music_assistant.providers.wiim.constants import (
    CONF_NATIVE_PLAYQUEUE,
    INPUT_MODE_SOURCES,
    PLAYER_ID_PREFIX,
    SOURCE_EXTERNAL,
    SOURCE_NETWORK,
    SOURCE_UNKNOWN,
)
from music_assistant.providers.wiim.grouping import NativeGroupRole
from music_assistant.providers.wiim.player import SDK_TO_MA_STATE, WiimPlayer
from tests.common import mock_player_mass


def _mock_native_groups() -> MagicMock:
    """Create a coordinator mock that reports a standalone topology by default."""
    groups = MagicMock()
    groups.role_of.return_value = NativeGroupRole.STANDALONE
    groups.members_of.return_value = []
    groups.channel_layout_of.return_value = None
    groups.can_group_with.return_value = set()
    groups.refresh_leader = AsyncMock()
    groups.reconcile = AsyncMock()
    groups.set_members = AsyncMock()
    groups.schedule_reconcile = MagicMock()
    groups.schedule_republish = MagicMock()
    groups.unregister = MagicMock()
    groups.is_unknown_leader_follower = MagicMock(return_value=False)
    groups.set_self_role = MagicMock(return_value=False)
    return groups


@pytest.fixture
def mock_wiim_device() -> MagicMock:
    """Create a mock WiimDevice."""
    device = MagicMock()
    device.name = "Test WiiM Pro"
    device.udn = "uuid:test-wiim-001"
    device.available = True
    device.volume = 50
    device.is_muted = False
    device.playing_status = None
    device.play_mode = None
    device.current_media = None
    device.model_name = "WiiM Pro"
    device.manufacturer = "Linkplay"
    device.firmware_version = "4.8.1"
    device.ip_address = "192.168.1.100"
    device.supports_http_api = True
    device.supported_input_modes = ("Network", "Bluetooth", "Line In", "Optical In")
    device.async_play = AsyncMock()
    device.async_pause = AsyncMock()
    device.async_stop = AsyncMock()
    device.async_next = AsyncMock()
    device.async_previous = AsyncMock()
    device.async_set_volume = AsyncMock()
    device.async_set_mute = AsyncMock()
    device.async_set_play_mode = AsyncMock()
    device.sync_device_duration_and_position = AsyncMock()
    device.async_update_http_status = AsyncMock()
    device.disconnect = AsyncMock()
    device.ensure_subscriptions = AsyncMock()
    device.general_event_callback = None
    device.rendering_control_event_callback = None
    device.av_transport_event_callback = None
    device.play_queue_event_callback = None
    return device


@pytest.fixture
def mock_controller() -> MagicMock:
    """Create a mock WiimController."""
    controller = MagicMock()
    snapshot = MagicMock()
    snapshot.role = "standalone"
    snapshot.leader_udn = "uuid:test-wiim-001"
    snapshot.member_udns = ("uuid:test-wiim-001",)
    controller.get_group_snapshot.return_value = snapshot
    controller.get_group_members.return_value = []
    controller.get_device.return_value = MagicMock()
    controller.async_join_group = AsyncMock()
    controller.async_ungroup_device = AsyncMock()
    return controller


@pytest.fixture
def mock_provider(mock_controller: MagicMock) -> MagicMock:
    """Create a mock WiimProvider."""
    provider = MagicMock()
    provider.wiim_controller = mock_controller
    provider.instance_id = "wiim_test"
    provider.domain = "wiim"
    provider.manifest = MagicMock()
    provider.manifest.domain = "wiim"
    provider.mass = mock_player_mass()
    provider.protocols = []
    provider.native_groups = _mock_native_groups()

    config = MagicMock()
    config.name = None
    config.default_name = "Test WiiM Pro"
    config.enabled = True
    config.player_type = None
    config.get_value = MagicMock(return_value=None)
    provider.mass.config.get_base_protocol_config.return_value = config
    return provider


def _attach(protocol: WiimPlayer) -> Player:
    """
    Attach a protocol to a player of its own whose id differs from the protocol id.

    :param protocol: The protocol to attach.
    """
    mass = protocol.mass
    player_id = f"pl_{protocol.protocol_id}"
    player = Player(
        mass,
        player_id,
        PlayerConfig(
            values={},
            provider=protocol.provider.instance_id,
            player_id=player_id,
            default_name=protocol.name,
            player_type=PlayerType.PLAYER,
        ),
    )
    mass.players._players[player_id] = player
    mass.players._protocols[protocol.protocol_id] = protocol
    player.add_protocol(protocol, protocol.role)
    protocol.set_player(player)
    player.set_initialized()
    return player


def _wiim_player(provider: MagicMock, protocol_id: str, device: MagicMock) -> WiimPlayer:
    """
    Return the protocol of a device whose SDK device is set up, as its attach does.

    :param provider: The mocked WiiM provider.
    :param protocol_id: Id of the protocol.
    :param device: The mocked SDK device.
    """
    upnp_device = MagicMock(
        friendly_name=device.name,
        model_name=device.model_name,
        manufacturer=device.manufacturer,
        udn=device.udn,
    )
    player = WiimPlayer(
        provider=provider,
        protocol_id=protocol_id,
        upnp_device=upnp_device,
        description_url=f"http://{device.ip_address}:49152/description.xml",
        ip_address=device.ip_address,
    )
    player._device = device
    player._attr_available = True
    return player


async def _connect(player: WiimPlayer) -> None:
    """
    Set the SDK device of a protocol up again, as its attach does.

    :param player: The protocol, holding the mocked SDK device to set up.
    """
    device = player.device
    player._device = None
    cast("MagicMock", player.mass).streams.get_source_ip = AsyncMock(return_value=None)
    cast("MagicMock", player._wiim_controller).add_device = AsyncMock()
    with patch(
        "music_assistant.providers.wiim.player.async_create_wiim_device",
        AsyncMock(return_value=device),
    ):
        await player._connect()


class TestSDKStateMapping:
    """Test SDK to MA state mapping."""

    def test_playing_maps_to_playing(self) -> None:
        """PLAYING should map to PlaybackState.PLAYING."""
        assert SDK_TO_MA_STATE[PlayingStatus.PLAYING] == PlaybackState.PLAYING

    def test_paused_maps_to_paused(self) -> None:
        """PAUSED should map to PlaybackState.PAUSED."""
        assert SDK_TO_MA_STATE[PlayingStatus.PAUSED] == PlaybackState.PAUSED

    def test_stopped_maps_to_idle(self) -> None:
        """STOPPED should map to PlaybackState.IDLE."""
        assert SDK_TO_MA_STATE[PlayingStatus.STOPPED] == PlaybackState.IDLE

    def test_loading_maps_to_playing(self) -> None:
        """LOADING should map to PlaybackState.PLAYING."""
        assert SDK_TO_MA_STATE[PlayingStatus.LOADING] == PlaybackState.PLAYING

    def test_all_sdk_states_mapped(self) -> None:
        """All non-UNKNOWN SDK states should have a mapping."""
        for status in PlayingStatus:
            if status != PlayingStatus.UNKNOWN:
                assert status in SDK_TO_MA_STATE, f"{status} not mapped"


class TestFalsePlayingFilter:
    """A uri-less PLAYING report in network mode must not become PLAYING state."""

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        return player

    def test_false_playing_ack_is_suppressed(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """
        The transient PLAYING ack without media loaded must keep the previous state.

        The device acks (group) transport commands with a short false PLAYING
        report before any track is loaded; propagating it causes a
        PLAYING->IDLE->PLAYING flicker downstream.
        """
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.IDLE

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.IDLE

    def test_loading_without_uri_is_suppressed(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """LOADING maps to PLAYING and gets the same uri-less filter."""
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.LOADING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.IDLE

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.IDLE

    def test_playing_kept_when_uri_drops_mid_playback(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The filter keeps the previous state; it never forces a playing player idle."""
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.PLAYING

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.PLAYING

    def test_playing_accepted_once_uri_present(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A PLAYING report with media loaded is a real start and passes through."""
        media = MagicMock()
        media.uri = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = media
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.IDLE

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.PLAYING

    def test_external_input_playing_without_uri_accepted(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """External inputs legitimately play without a URI and must not be filtered."""
        mock_wiim_device.play_mode = "Line In"
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.IDLE

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.PLAYING

    def test_unknown_play_mode_trusts_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Without a known play mode the device report is trusted (no suppression)."""
        mock_wiim_device.play_mode = None
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.IDLE

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.PLAYING

    def test_stopped_report_unaffected(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The filter only guards PLAYING-mapped reports; STOPPED passes through."""
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.STOPPED
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.PLAYING

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.IDLE


class TestActiveSourceMapping:
    """Network mode must resolve an active source with or without a registered queue."""

    def test_state_completes_before_the_queue_exists(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """
        A poll landing before the PlayerQueue is registered must still publish state.

        The player is initialised a moment before its queue, so the first poll after
        a restart finds no queue; aborting there left the player with no active
        source and no state update at all.
        """
        mock_provider.mass.player_queues.get.return_value = None
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == SOURCE_UNKNOWN
        player.update_state.assert_called_once()

    def test_queue_with_current_item_is_the_active_source(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A queue that holds a current item makes the player's own queue the source."""
        mock_provider.mass.player_queues.get = MagicMock()
        mock_provider.mass.player_queues.get.return_value.current_item = MagicMock()
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        owner = _attach(player)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id
        mock_provider.mass.player_queues.get.assert_called_with(owner.player_id)

    def test_idle_queue_falls_back_to_unknown(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A registered queue with nothing loaded is not the active source."""
        mock_provider.mass.player_queues.get = MagicMock()
        mock_provider.mass.player_queues.get.return_value.current_item = None
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        _attach(player)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == SOURCE_UNKNOWN

    def test_aux_in_is_the_active_source(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device playing from Aux In reports aux_in as its active source."""
        mock_wiim_device.play_mode = "Aux In"
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == "aux_in"


class TestInputTakeover:
    """A physical input the device switches to takes over from the MA queue it played."""

    @staticmethod
    async def _player_that_played_the_queue(
        mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> WiimPlayer:
        """
        Return a player that was playing its own MA queue in Network mode.

        :param mock_provider: The mocked WiiM provider.
        :param mock_wiim_device: The mocked device the player wraps.
        """
        mass = mock_provider.mass
        mass.player_queues.get = MagicMock()
        mass.player_queues.get.return_value.current_item = MagicMock()
        mock_wiim_device.supported_input_modes = tuple(INPUT_MODE_SOURCES)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        owner = _attach(player)
        owner.set_active_mass_source(owner.player_id)
        player._update_ma_state_from_sdk_cache()
        assert owner.active_source == owner.player_id
        return player

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("play_mode", "source_id"),
        [("TV", "hdmi"), ("Optical In", "optical"), ("Phono In", "phono_in"), ("Aux In", "aux_in")],
    )
    async def test_input_switch_ends_the_ma_source(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        play_mode: str,
        source_id: str,
    ) -> None:
        """
        Switching to an input, such as TV over HDMI ARC, makes that input the active source.

        :param play_mode: The input mode the device switched to.
        :param source_id: The source id that input is listed under.
        """
        player = await self._player_that_played_the_queue(mock_provider, mock_wiim_device)

        mock_wiim_device.play_mode = play_mode
        player._update_ma_state_from_sdk_cache()

        assert player.player is not None
        assert player.player.active_source == source_id


class TestSupportedFeatures:
    """Test that required features are declared."""

    def test_play_media_in_features(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """PLAY_MEDIA should be in supported features."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        assert PlayerFeature.PLAY_MEDIA in player._attr_supported_features

    def test_volume_features(self, mock_provider: MagicMock, mock_wiim_device: MagicMock) -> None:
        """VOLUME_SET and VOLUME_MUTE should be in supported features."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        assert PlayerFeature.VOLUME_SET in player._attr_supported_features
        assert PlayerFeature.VOLUME_MUTE in player._attr_supported_features

    def test_select_source_in_features(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """SELECT_SOURCE should be in supported features."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        assert PlayerFeature.SELECT_SOURCE in player._attr_supported_features


def test_a_wiim_player_plays_lossless_uncompressed_by_default(
    mock_provider: MagicMock, mock_wiim_device: MagicMock
) -> None:
    """A WiiM player that got no playback quality from its user plays uncompressed."""
    player = _wiim_player(provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device)

    assert player.default_playback_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED


def test_a_wiim_player_fetches_files(mock_provider: MagicMock, mock_wiim_device: MagicMock) -> None:
    """A WiiM player is built around files, so it gets a track as a file where that is possible."""
    player = _wiim_player(provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device)

    assert PlaybackQuirk.FETCHES_FILES in player.playback_quirks


def test_a_wiim_player_seeks_in_a_file_by_itself(
    mock_provider: MagicMock, mock_wiim_device: MagicMock
) -> None:
    """A WiiM player seeks in a track it plays as a file by asking for that part of it."""
    player = _wiim_player(provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device)

    assert player.can_seek_in_file is True


class TestGroupMembers:
    """Group membership is published from the coordinator's resolved topology."""

    def test_leader_publishes_coordinator_members(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A leader publishes exactly the members the coordinator resolved for it."""
        leader_player_id = f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}"
        managed_player_id = f"{PLAYER_ID_PREFIX}uuid:test-wiim-002"
        mock_provider.native_groups.members_of.return_value = [
            leader_player_id,
            managed_player_id,
        ]
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=leader_player_id,
            device=mock_wiim_device,
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        player._update_ma_state_from_sdk_cache()

        assert player._attr_group_members == [leader_player_id, managed_player_id]

    def test_follower_publishes_no_members(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A follower manages no members and clears its own delegated playback state."""
        mock_provider.native_groups.role_of.return_value = NativeGroupRole.FOLLOWER
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        player._attr_group_members = ["stale"]
        pre_group_state: PlaybackState = PlaybackState.PLAYING
        player._attr_playback_state = pre_group_state
        pre_group_media: PlayerMedia | None = cast("PlayerMedia", MagicMock())
        player._attr_current_media = pre_group_media

        player._update_ma_state_from_sdk_cache()

        assert player._attr_group_members == []
        assert player._attr_playback_state == PlaybackState.IDLE
        assert player._attr_current_media is None
        assert player._attr_active_source is None

    def test_unknown_leader_follower_locks_grouping(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A follower of an undiscovered group withdraws grouping so it is not regrouped."""
        mock_provider.native_groups.is_unknown_leader_follower.return_value = True
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )
        mock_provider.native_groups.is_unknown_leader_follower.return_value = True
        locked_when_unknown = player.grouping_locked
        mock_provider.native_groups.is_unknown_leader_follower.return_value = False
        locked_when_known = player.grouping_locked
        assert locked_when_unknown is True
        assert locked_when_known is False

    def test_becoming_follower_clears_active_output_protocol(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """An official device drops a still-active output when it becomes a native follower."""
        mock_provider.native_groups.role_of.return_value = NativeGroupRole.FOLLOWER
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )
        owner = _attach(player)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        owner.set_active_output_protocol("airplay_x")

        player._update_ma_state_from_sdk_cache()

        assert owner.active_output_protocol is None
        assert player._attr_playback_state == PlaybackState.IDLE

    def test_leaving_follower_keeps_output_cleared(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The dropped output is not restored once the device leaves the group."""
        mock_provider.native_groups.role_of.return_value = NativeGroupRole.FOLLOWER
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )
        owner = _attach(player)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        owner.set_active_output_protocol("airplay_x")
        player._update_ma_state_from_sdk_cache()
        assert owner.active_output_protocol is None

        mock_provider.native_groups.role_of.return_value = NativeGroupRole.STANDALONE
        player._update_ma_state_from_sdk_cache()

        assert owner.active_output_protocol is None


class TestSourceList:
    """Test dynamic source list construction."""

    @pytest.mark.asyncio
    async def test_setup_adds_device_input_modes(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Setting up the SDK device should add sources for device-supported input modes."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        source_ids = [s.id for s in player._attr_source_list]
        assert "bluetooth" in source_ids
        assert "line_in" in source_ids
        assert "optical" in source_ids

    @pytest.mark.asyncio
    async def test_setup_adds_passive_sources(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Setting up the SDK device should add passive sources (AirPlay, Spotify)."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        source_ids = [s.id for s in player._attr_source_list]
        assert "airplay" in source_ids
        assert "spotify" in source_ids

    @pytest.mark.asyncio
    async def test_setup_skips_unknown_input_modes(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Setting up the SDK device should skip input modes not in INPUT_MODE_SOURCES."""
        mock_wiim_device.supported_input_modes = ("Network", "FutureMode")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        source_ids = [s.id for s in player._attr_source_list]
        assert "futuremode" not in source_ids

    @pytest.mark.asyncio
    async def test_setup_adds_aux_in(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Setting up the SDK device should add Aux In when the device supports it."""
        mock_wiim_device.supported_input_modes = ("Network", "Aux In")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        source_ids = [s.id for s in player._attr_source_list]
        assert "aux_in" in source_ids

    @pytest.mark.asyncio
    async def test_setup_marks_the_physical_inputs(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The physical inputs are inputs; Bluetooth and the streaming sources are not."""
        mock_wiim_device.supported_input_modes = tuple(INPUT_MODE_SOURCES)
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        await _connect(player)
        assert {s.id: s.is_input for s in player._attr_source_list} == {
            "bluetooth": False,
            "line_in": True,
            "optical": True,
            "hdmi": True,
            "phono_in": True,
            "aux_in": True,
            "airplay": False,
            "spotify": False,
            "tidal": False,
            "qobuz": False,
            "amazon": False,
            "deezer": False,
            "youtube": False,
            "soundcloud": False,
            "external": False,
            "unknown": False,
        }


class TestVolumeCommand:
    """Test the volume command reaches the device."""

    @pytest.mark.asyncio
    async def test_volume_set_delegates_to_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Setting the volume should reach the device and land in the player state."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]

        async def _apply_volume(volume_level: int) -> None:
            mock_wiim_device.volume = volume_level

        mock_wiim_device.async_set_volume = AsyncMock(side_effect=_apply_volume)
        await player.volume_set(42)

        mock_wiim_device.async_set_volume.assert_awaited_once_with(42)
        assert player._attr_volume_level == 42

    @pytest.mark.asyncio
    async def test_volume_set_while_muted_keeps_mute(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A volume set while muted must not reach the device, whose firmware would unmute."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        mock_wiim_device.is_muted = True

        await player.volume_set(30)

        mock_wiim_device.async_set_volume.assert_not_awaited()
        assert player._attr_volume_level == 30
        assert player._attr_volume_muted is True

    @pytest.mark.asyncio
    async def test_unmute_sends_level_set_while_muted_first(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The level set while muted should reach the device before the unmute."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        mock_wiim_device.is_muted = True
        calls = MagicMock()
        calls.attach_mock(mock_wiim_device.async_set_volume, "set_volume")
        calls.attach_mock(mock_wiim_device.async_set_mute, "set_mute")

        await player.volume_set(30)
        assert calls.mock_calls == []
        await player.volume_mute(False)

        assert calls.mock_calls == [call.set_volume(30), call.set_mute(False)]

    @pytest.mark.asyncio
    async def test_unmute_on_device_drops_level_set_while_muted(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A speaker unmuted on the device itself should show the level it plays at."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        mock_wiim_device.is_muted = True
        await player.volume_set(30)

        mock_wiim_device.is_muted = False
        mock_wiim_device.volume = 55
        player._update_ma_state_from_sdk_cache()
        await player.volume_mute(False)

        assert player._attr_volume_level == 55
        mock_wiim_device.async_set_volume.assert_not_awaited()


class TestErrorHandling:
    """Test that command errors mark device unavailable."""

    @pytest.mark.asyncio
    async def test_play_error_refreshes_state(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Play command error should refresh state without marking unavailable."""
        mock_wiim_device.async_play.side_effect = WiimRequestException("timeout")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await player.play()
        assert player._attr_available is True
        player.update_state.assert_called()

    @pytest.mark.asyncio
    async def test_volume_set_error_refreshes_state(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Volume set error should refresh state without marking unavailable."""
        mock_wiim_device.async_set_volume.side_effect = WiimDeviceException("disconnected")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await player.volume_set(50)
        assert player._attr_available is True
        player.update_state.assert_called()

    @pytest.mark.asyncio
    async def test_volume_set_survives_invalid_data_from_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A speaker answering a volume command with something other than OK must not throw."""
        mock_wiim_device.async_set_volume = AsyncMock(
            side_effect=WiimInvalidDataException("did not return 'OK'")
        )
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await player.volume_set(42)
        assert player._attr_available is True

    @pytest.mark.asyncio
    async def test_select_source_survives_invalid_data_from_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A speaker rejecting a source change must not throw out of the command."""
        mock_wiim_device.async_set_play_mode = AsyncMock(
            side_effect=WiimInvalidDataException("did not return 'OK'")
        )
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await player.select_source("bluetooth")
        assert player._attr_available is True

    @pytest.mark.asyncio
    async def test_stop_error_refreshes_state(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Stop command error should refresh state without marking unavailable."""
        mock_wiim_device.async_stop.side_effect = WiimRequestException("connection lost")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await player.stop()
        assert player._attr_available is True
        player.update_state.assert_called()

    @pytest.mark.asyncio
    async def test_pause_error_refreshes_state(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Pause command error should raise and refresh state without marking unavailable."""
        mock_wiim_device.async_pause.side_effect = WiimDeviceException("timeout")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        with pytest.raises(PlayerCommandFailed):
            await player.pause()
        assert player._attr_available is True
        player.update_state.assert_called()

    def test_stops_on_pause_while_loading(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device loading our stream should stop on pause, any other state should pause."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        owner = _attach(player)
        player._attr_active_source = owner.player_id
        mock_wiim_device.playing_status = PlayingStatus.LOADING
        loading_ours = player.stops_on_pause
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        playing_ours = player.stops_on_pause
        player._attr_active_source = "spotify"
        mock_wiim_device.playing_status = PlayingStatus.LOADING
        loading_other = player.stops_on_pause
        assert (loading_ours, playing_ours, loading_other) == (True, False, False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "device_command"),
        [("next_track", "async_next"), ("previous_track", "async_previous")],
    )
    async def test_skip_error_refreshes_state(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        command: str,
        device_command: str,
    ) -> None:
        """Skip command error should refresh state without marking unavailable."""
        getattr(mock_wiim_device, device_command).side_effect = WiimDeviceException("timeout")
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        await getattr(player, command)()
        assert player._attr_available is True
        player.update_state.assert_called()


class _FakeClock:
    """A monotonic clock that only moves when told to; wall time stays real."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return time.time()

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """Give the player module a monotonic clock the test moves forward."""
    fake = _FakeClock()
    monkeypatch.setattr(wiim_player, "time", fake)
    return fake


class TestStalePositionOnNewStream:
    """A new stream handed to the device must not inherit the previous position."""

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        # the FLAC streams of these tests are never answered as a file
        provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=False)
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        return player

    @pytest.mark.asyncio
    async def test_play_media_resets_elapsed_time(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """play_media() must clear the stale elapsed_time anchor from prior content."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_elapsed_time = 273
        player._attr_elapsed_time_last_updated = 1000.0

        await player.play_media(PlayerMedia(uri="library://track/1", title="Some Track"))

        assert player._attr_elapsed_time == 0
        assert player._attr_elapsed_time_last_updated is not None
        assert player._attr_elapsed_time_last_updated > 1000.0

    @pytest.mark.asyncio
    async def test_play_media_then_sync_position_end_to_end(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """
        The device still reports the previous AirPlay content after play_media.

        Its metadata makes MA rebuild _attr_current_media from the device's own
        uri, so the position guard must not key off _attr_current_media.
        """
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)

        device_media = MagicMock()
        device_media.uri = "wiimu_airplay"
        device_media.title = "Previous Song"
        device_media.artist = "Previous Artist"
        device_media.album = "Previous Album"
        device_media.position = 273
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = device_media
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_elapsed_time = 273

        await player.play_media(PlayerMedia(uri="library://track/1", title="New Track"))
        assert player._attr_elapsed_time == 0

        await player._sync_position()

        assert player._attr_elapsed_time == 0

    @pytest.mark.asyncio
    async def test_failed_play_media_releases_the_guard(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device that never took our stream must not stay guarded against its own position."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        mock_wiim_device.async_play = AsyncMock(side_effect=WiimDeviceException("boom"))
        player = self._make_player(mock_provider, mock_wiim_device)

        await player.play_media(PlayerMedia(uri="library://track/1", title="New Track"))

        device_media = MagicMock()
        device_media.uri = "wiimu_airplay"
        device_media.position = 42
        mock_wiim_device.current_media = device_media

        await player._sync_position()

        assert player._attr_elapsed_time == 42

    @pytest.mark.asyncio
    async def test_sync_position_ignores_position_reported_without_uri(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The device clears its uri mid-handover while still reporting the old position."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)

        device_media = MagicMock()
        device_media.uri = None
        device_media.title = None
        device_media.artist = None
        device_media.album = None
        device_media.position = 273
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = device_media

        player = self._make_player(mock_provider, mock_wiim_device)

        await player.play_media(PlayerMedia(uri="library://track/1", title="New Track"))
        await player._sync_position()

        assert player._attr_elapsed_time == 0

    @pytest.mark.asyncio
    async def test_sync_position_ignores_foreign_uri(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The device's position is rejected while it hasn't loaded MA's stream uri."""
        stream_uri = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        player = self._make_player(mock_provider, mock_wiim_device)
        player._ma_stream_uri = stream_uri
        player._attr_elapsed_time = 0
        player._attr_elapsed_time_last_updated = 1000.0

        device_media = MagicMock()
        device_media.uri = "wiimu_airplay"
        device_media.position = 273
        mock_wiim_device.current_media = device_media

        await player._sync_position()

        assert player._attr_elapsed_time == 0
        assert player._attr_elapsed_time_last_updated == 1000.0

    @pytest.mark.asyncio
    async def test_sync_position_accepts_matching_uri_and_clears_guard(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """Once the device reports MA's own uri, its position is trusted and the guard lifts."""
        stream_uri = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_uri)
        player = self._make_player(mock_provider, mock_wiim_device)

        device_media = MagicMock()
        device_media.uri = stream_uri
        device_media.position = 12
        mock_wiim_device.current_media = device_media

        await player.play_media(PlayerMedia(uri="library://track/1", title="New Track"))
        clock.advance(12)
        player._attr_elapsed_time_last_updated = 1000.0

        await player._sync_position()

        assert player._attr_elapsed_time == 12
        assert player._attr_elapsed_time_last_updated > 1000.0
        assert player._ma_stream_uri is None

        # A later switch to an external source must not be blocked by a stale guard.
        device_media.uri = "wiimu_airplay"
        device_media.position = 55
        await player._sync_position()

        assert player._attr_elapsed_time == 55

    @pytest.mark.asyncio
    async def test_sync_position_ignores_new_stream_reported_at_its_end(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """Right after a seek the device reports our new stream at its full length."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = self._make_player(mock_provider, mock_wiim_device)

        # a seek to 120 in a 1200 s item hands over a 1080 s stream
        await player.play_media(
            PlayerMedia(
                uri="library://audiobook/1",
                title="Book",
                duration=1200,
                stream_duration=1080,
                queue_item_id="book",
            )
        )
        device_media = MagicMock()
        device_media.uri = stream_url
        device_media.title = "Book"
        device_media.duration = 1080
        device_media.position = 1080
        mock_wiim_device.current_media = device_media
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        await player._sync_position()

        assert player._attr_elapsed_time == 0

        clock.advance(3)
        device_media.position = 3
        await player._sync_position()

        assert player._attr_elapsed_time == 3

    async def _seek_stream(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> tuple[WiimPlayer, MagicMock]:
        """Hand over the 200 s stream of a seek to 1000 s in a 1200 s item, still loading."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        player = self._make_player(mock_provider, mock_wiim_device)
        await player.play_media(
            PlayerMedia(
                uri="library://audiobook/1",
                title="Book",
                duration=1200,
                stream_duration=200,
                queue_item_id="book",
            )
        )
        device_media = MagicMock()
        device_media.uri = stream_url
        device_media.title = "Book"
        device_media.duration = 200
        mock_wiim_device.current_media = device_media
        mock_wiim_device.playing_status = PlayingStatus.LOADING
        return player, device_media

    @pytest.mark.asyncio
    async def test_sync_position_ignores_new_stream_reported_at_the_previous_position(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """While loading our new stream the device can report it at the previous stream's position."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)

        clock.advance(0.8)
        device_media.position = 7
        await player._sync_position()

        assert player._attr_elapsed_time == 0

        clock.advance(3.2)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        device_media.position = 3
        await player._sync_position()

        assert player._attr_elapsed_time == 3

    @pytest.mark.asyncio
    async def test_stopped_stream_still_loading_keeps_its_start_position(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A stream stopped while loading is not reported at the previous stream's position."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        await player.stop()

        clock.advance(0.5)
        mock_wiim_device.playing_status = PlayingStatus.LOADING
        device_media.position = 12
        await player._sync_position()

        assert player._attr_elapsed_time == 0

    @pytest.mark.asyncio
    async def test_device_seek_lets_the_position_run_ahead(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A seek on the device itself moves the stream further than the time it played."""
        mock_wiim_device.async_seek = AsyncMock()
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        await player.seek(150)
        device_media.position = 150
        await player._sync_position()

        assert player._attr_elapsed_time == 150

    @pytest.mark.asyncio
    async def test_playing_stream_may_run_ahead_of_the_handover_time(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """Once the device plays our stream, a seek from its app is not taken as stale."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        clock.advance(4)
        device_media.position = 3
        await player._sync_position()

        clock.advance(1)
        device_media.position = 150
        await player._sync_position()

        assert player._attr_elapsed_time == 150

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [PlayingStatus.LOADING, PlayingStatus.PLAYING])
    async def test_read_at_its_start_keeps_the_time_check(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        clock: _FakeClock,
        status: PlayingStatus,
    ) -> None:
        """A read at 0 s does not show the device plays our stream, so a stale read stays ignored."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        mock_wiim_device.playing_status = status

        clock.advance(0.4)
        device_media.position = 0
        await player._sync_position()

        clock.advance(0.4)
        device_media.position = 7
        await player._sync_position()

        assert player._attr_elapsed_time == 0

    @pytest.mark.asyncio
    async def test_app_seek_before_the_first_read_is_taken_once_the_time_check_ends(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """An app seek seen before any plausible read does not freeze the position for good."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        clock.advance(1)
        device_media.position = 150
        await player._sync_position()

        assert player._attr_elapsed_time == 0

        clock.advance(wiim_player.POSITION_CHECK_TIMEOUT)
        device_media.position = 160
        await player._sync_position()

        assert player._attr_elapsed_time == 160

    @pytest.mark.asyncio
    async def test_short_stream_reported_at_its_end_keeps_the_time_check(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A report at the end of a short stream does not end the check for a stale position."""
        player, device_media = await self._seek_stream(mock_provider, mock_wiim_device)
        # a seek to 1199 s in the 1200 s item leaves a 1 s stream
        device_media.duration = 1

        clock.advance(0.4)
        device_media.position = 1
        await player._sync_position()

        clock.advance(0.4)
        device_media.position = 7
        await player._sync_position()

        assert player._attr_elapsed_time == 0

    @pytest.mark.asyncio
    async def test_sync_position_accepts_device_when_ma_not_driving_playback(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """With no stream handed over by MA (external source), the device's position is authoritative."""
        player = self._make_player(mock_provider, mock_wiim_device)
        player._ma_stream_uri = None
        player._attr_elapsed_time = 0
        player._attr_elapsed_time_last_updated = 1000.0

        device_media = MagicMock()
        device_media.uri = "wiimu_airplay"
        device_media.position = 42
        mock_wiim_device.current_media = device_media

        await player._sync_position()

        assert player._attr_elapsed_time == 42
        assert player._attr_elapsed_time_last_updated > 1000.0


class TestPollRefreshesTransportState:
    """Polling must correct state the device stopped pushing events for."""

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        return player

    @pytest.mark.asyncio
    async def test_poll_fetches_device_status(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A poll must ask the device for its transport state, not just its position."""
        player = self._make_player(mock_provider, mock_wiim_device)

        await player.poll()

        mock_wiim_device.async_update_http_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_poll_applies_stop_reported_after_missed_events(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device that went to stop while events were lost must no longer read as paused."""
        player = self._make_player(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.PAUSED
        mock_wiim_device.play_mode = SOURCE_NETWORK

        async def _report_stopped() -> None:
            mock_wiim_device.playing_status = PlayingStatus.STOPPED

        mock_wiim_device.async_update_http_status = AsyncMock(side_effect=_report_stopped)

        await player.poll()

        assert player._attr_playback_state == PlaybackState.IDLE

    @pytest.mark.asyncio
    async def test_poll_survives_invalid_data_from_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A 'Failed' or unparsable status response must not escape the poll."""
        mock_wiim_device.async_update_http_status = AsyncMock(
            side_effect=WiimInvalidDataException("Command getStatusEx returned 'Failed'")
        )
        player = self._make_player(mock_provider, mock_wiim_device)

        await player.poll()

        mock_wiim_device.sync_device_duration_and_position.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_poll_skips_status_of_unavailable_device(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device the SDK already gave up on must not be queried again by the poll."""
        mock_wiim_device.available = False
        player = self._make_player(mock_provider, mock_wiim_device)

        await player.poll()

        mock_wiim_device.async_update_http_status.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_playback_started_while_idle_is_polled_at_playing_rate(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Playback that starts between idle polls must not wait out the idle poll interval."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        player = self._make_player(mock_provider, mock_wiim_device)
        await player.poll()
        assert player.poll_interval == 30
        mock_wiim_device.play_mode = SOURCE_NETWORK

        async def _report_playing(**_: Any) -> None:
            mock_wiim_device.current_media = MagicMock(uri=stream_url)
            mock_wiim_device.playing_status = PlayingStatus.PLAYING

        mock_wiim_device.async_play = AsyncMock(side_effect=_report_playing)

        await player.play_media(PlayerMedia(uri="library://track/1", title="Short Track"))

        assert player.poll_interval == 5


class TestPauseOfAnAppSession:
    """A pause an event reports for a session an app runs is checked with a poll at once."""

    def _make_player(
        self,
        provider: MagicMock,
        device: MagicMock,
        state: PlaybackState,
        polled_status: PlayingStatus,
    ) -> WiimPlayer:
        """
        Return a player whose device reports an app session as paused in an event.

        :param provider: The mocked WiiM provider.
        :param device: The mocked SDK device.
        :param state: The playback state of the player before the event.
        :param polled_status: The playing status the device answers a poll with.
        """
        device.play_mode = SOURCE_NETWORK
        device.current_media = None
        device.playing_status = PlayingStatus.PAUSED
        device.event_data = {"TransportState": "PAUSED_PLAYBACK"}
        device._player_properties = {"mode": "5", "vendor": "CAST"}

        async def _report_polled_status() -> None:
            device.playing_status = polled_status

        device.async_update_http_status = AsyncMock(side_effect=_report_polled_status)
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        _attach(player)
        player._attr_playback_state = state

        def _schedule(coro: Any, **_kwargs: Any) -> Any:
            # only the status poll runs for real, the position sync needs a live device
            if coro.__name__ == "_refresh_device_status":
                return asyncio.get_running_loop().create_task(coro)
            coro.close()
            return MagicMock()

        provider.mass.create_task = _schedule
        return player

    @pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.IDLE])
    async def test_a_stopped_session_goes_idle_at_once(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, state: PlaybackState
    ) -> None:
        """A Cast session reported as paused after its stop goes idle: the poll says stopped."""
        player = self._make_player(mock_provider, mock_wiim_device, state, PlayingStatus.STOPPED)

        player._handle_sdk_av_transport_event(MagicMock(), [])
        await asyncio.sleep(0)

        assert player._attr_playback_state == PlaybackState.IDLE
        mock_wiim_device.async_update_http_status.assert_awaited_once()

    async def test_a_pause_the_poll_confirms_stays(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A session its app holds paused stays paused when the poll says so too."""
        player = self._make_player(
            mock_provider, mock_wiim_device, PlaybackState.PLAYING, PlayingStatus.PAUSED
        )

        player._handle_sdk_av_transport_event(MagicMock(), [])
        await asyncio.sleep(0)

        assert player._attr_playback_state == PlaybackState.PAUSED
        assert player._attr_active_source == SOURCE_EXTERNAL

    async def test_a_pause_of_a_loaded_stream_needs_no_poll(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device that pauses the stream it loaded reports that pause truthfully."""
        player = self._make_player(
            mock_provider, mock_wiim_device, PlaybackState.PLAYING, PlayingStatus.STOPPED
        )
        mock_wiim_device.current_media = MagicMock(uri="http://192.168.1.80:8097/single/x.flac")

        player._handle_sdk_av_transport_event(MagicMock(), [])
        await asyncio.sleep(0)

        assert player._attr_playback_state == PlaybackState.PAUSED
        mock_wiim_device.async_update_http_status.assert_not_awaited()

    async def test_a_repeated_pause_report_needs_no_poll(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A paused player is not polled again for every event that repeats the pause."""
        player = self._make_player(
            mock_provider, mock_wiim_device, PlaybackState.PAUSED, PlayingStatus.STOPPED
        )

        player._handle_sdk_av_transport_event(MagicMock(), [])
        await asyncio.sleep(0)

        mock_wiim_device.async_update_http_status.assert_not_awaited()


class TestSetMembersDelegation:
    """The official player delegates grouping to the shared coordinator."""

    async def test_set_members_delegates_to_coordinator(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """set_members forwards the add/remove batch to the coordinator unchanged."""
        leader = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )

        await leader.set_members(
            player_ids_to_add=["wiim_uuid:add"], player_ids_to_remove=["wiim_uuid:remove"]
        )

        mock_provider.native_groups.set_members.assert_awaited_once_with(
            leader, ["wiim_uuid:add"], ["wiim_uuid:remove"]
        )


class TestFirstFollowerJoinRestart:
    """A firmware stream restart on the first follower join resumes at the pre-join position."""

    STREAM_URI = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"

    def _make_playing_leader(
        self, provider: MagicMock, device: MagicMock, play_index: AsyncMock | None = None
    ) -> WiimPlayer:
        device_media = MagicMock()
        device_media.uri = self.STREAM_URI
        device.current_media = device_media
        device.play_mode = SOURCE_NETWORK
        device.playing_status = PlayingStatus.PLAYING
        device.event_data = {}
        player = _wiim_player(
            provider=provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{device.udn}",
            device=device,
        )
        owner = _attach(player)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        player._attr_playback_state = PlaybackState.PLAYING
        player._attr_active_source = owner.player_id
        queue = MagicMock()
        queue.active = True
        queue.current_item = MagicMock(duration=240, queue_item_id="item1")
        queue.elapsed_time = 100.0
        queue.elapsed_time_last_updated = time.time()
        queue.playback_speed = 1.0
        queue.queue_id = owner.player_id
        owner._state.active_source = owner.player_id
        provider.mass.players.get_active_queue = MagicMock(return_value=queue)

        def _schedule(coro: Any, **_kwargs: Any) -> Any:
            # only the resume seek runs for real, the position sync needs a live device
            if coro.__name__ == "_seek_after_join_restart":
                return asyncio.get_running_loop().create_task(coro)
            coro.close()
            return MagicMock()

        provider.mass.create_task = _schedule
        provider.mass.player_queues.get = MagicMock(return_value=queue)
        provider.mass.player_queues.play_index = play_index or AsyncMock()
        return player

    async def _join(self, player: WiimPlayer, player_ids: list[str]) -> None:
        await player.set_members(player_ids_to_add=player_ids)
        # the resume seek runs as a task once the join returned
        await asyncio.sleep(0)

    def _restart_on_join(self, player: WiimPlayer, device: MagicMock) -> None:
        async def _join(*_args: Any) -> None:
            device.event_data = {"TransportState": "TRANSITIONING"}
            player._handle_sdk_av_transport_event(MagicMock(), [])

        cast("AsyncMock", player._native_groups.set_members).side_effect = _join

    async def test_restart_on_first_join_seeks_to_pre_join_position(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A TRANSITIONING report on the same uri during the join seeks to the anchor."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        self._restart_on_join(player, mock_wiim_device)
        queue = mock_provider.mass.players.get_active_queue.return_value
        # the stream restarts 7.5 s after the queue reported its position of 100 s
        restarted_at = queue.elapsed_time_last_updated + 7.5
        monkeypatch.setattr(time, "time", lambda: restarted_at)

        await self._join(player, ["wiim_uuid:follower"])

        assert player.player is not None
        mock_provider.mass.player_queues.play_index.assert_awaited_once_with(
            player.player.player_id, "item1", seek_position=107
        )
        assert player._join_restart_watch is None

    async def test_join_without_restart_does_not_seek(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Without a restart report the join completes after the wait and leaves playback be."""
        monkeypatch.setattr(wiim_player, "JOIN_RESTART_TIMEOUT", 0.05)
        player = self._make_playing_leader(mock_provider, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()
        assert player._join_restart_watch is None

    async def test_join_to_existing_group_is_not_watched(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A second follower never triggers the firmware restart, so nothing is watched."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        mock_provider.native_groups.members_of.return_value = [
            player.protocol_id,
            "wiim_uuid:existing",
        ]
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    async def test_restart_past_the_track_end_seeks_to_the_last_second(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A position beyond the duration is clamped so the queue completes the track itself."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        queue = mock_provider.mass.players.get_active_queue.return_value
        queue.elapsed_time = 239.0
        queue.elapsed_time_last_updated = time.time() - 3
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        assert player.player is not None
        mock_provider.mass.player_queues.play_index.assert_awaited_once_with(
            player.player.player_id, "item1", seek_position=239
        )

    async def test_restart_past_the_end_of_a_track_with_a_fraction_seeks_to_a_whole_second(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The position to resume at stays a whole second below the end of the track."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        queue = mock_provider.mass.players.get_active_queue.return_value
        queue.current_item.duration = 240.6
        queue.elapsed_time = 239.0
        queue.elapsed_time_last_updated = time.time() - 3
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        assert player.player is not None
        mock_provider.mass.player_queues.play_index.assert_awaited_once_with(
            player.player.player_id, "item1", seek_position=239
        )
        play_index = mock_provider.mass.player_queues.play_index
        assert type(play_index.await_args.kwargs["seek_position"]) is int

    async def test_restart_before_a_grouping_error_is_still_resumed(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A restart signalled before a later follower fails is resumed, the error still raised."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)

        async def _join(*_args: Any) -> None:
            mock_wiim_device.event_data = {"TransportState": "TRANSITIONING"}
            player._handle_sdk_av_transport_event(MagicMock(), [])
            raise PlayerCommandFailed("second follower refused")

        cast("AsyncMock", player._native_groups.set_members).side_effect = _join

        with pytest.raises(PlayerCommandFailed):
            await player.set_members(player_ids_to_add=["wiim_uuid:a", "wiim_uuid:b"])
        await asyncio.sleep(0)

        mock_provider.mass.player_queues.play_index.assert_awaited_once()

    async def test_syncgroup_leader_resumes_the_group_queue(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A leader rendering a syncgroup queue seeks that queue, not its own."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        assert player.player is not None
        player.player._state.active_source = "syncgroup_abc"
        mock_provider.mass.players.get_active_queue.return_value.queue_id = "syncgroup_abc"
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        play_index = mock_provider.mass.player_queues.play_index
        play_index.assert_awaited_once()
        assert play_index.await_args.args[0] == "syncgroup_abc"

    async def test_external_source_is_not_watched(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Playback from another source has no queue to resume."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        assert player.player is not None
        player.player._state.active_source = "spotify"
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    @pytest.mark.parametrize("command", ["pause", "stop"])
    async def test_command_queued_behind_the_join_is_not_undone(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, command: str
    ) -> None:
        """A pause or stop that took the lock before the deferred seek keeps playback."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        self._restart_on_join(player, mock_wiim_device)

        await player.set_members(player_ids_to_add=["wiim_uuid:follower"])
        await getattr(player, command)()
        await asyncio.sleep(0)

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    async def test_pause_during_the_join_is_not_undone(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A pause that lands after the restart report but before the join returns wins."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)

        async def _join(*_args: Any) -> None:
            mock_wiim_device.event_data = {"TransportState": "TRANSITIONING"}
            player._handle_sdk_av_transport_event(MagicMock(), [])
            await player.pause()

        cast("AsyncMock", player._native_groups.set_members).side_effect = _join

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    async def test_join_on_item_without_duration_is_not_watched(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A live stream cannot be seeked, so the restart is left alone."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        mock_provider.mass.players.get_active_queue.return_value.current_item.duration = None
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    async def test_join_while_paused_is_not_watched(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A paused leader has no running stream to restart."""
        player = self._make_playing_leader(mock_provider, mock_wiim_device)
        player._attr_playback_state = PlaybackState.PAUSED
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        mock_provider.mass.player_queues.play_index.assert_not_awaited()

    async def test_failed_resume_does_not_fail_the_join(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A seek error after the restart is logged, the join itself still succeeds."""
        play_index = AsyncMock(side_effect=InvalidCommand("boom"))
        player = self._make_playing_leader(mock_provider, mock_wiim_device, play_index=play_index)
        self._restart_on_join(player, mock_wiim_device)

        await self._join(player, ["wiim_uuid:follower"])

        play_index.assert_awaited_once()


class TestAvailabilityRepublish:
    """A native-availability flip re-publishes peers so their candidate sets don't go stale."""

    def test_availability_flip_republishes_peers(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """When the device becomes unavailable, every native peer is re-published."""
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        player._attr_available = True
        mock_wiim_device.available = False

        player._update_ma_state_from_sdk_cache()

        mock_provider.native_groups.schedule_republish.assert_called()


class TestTopologyRefreshDebounce:
    """A RenderingControl Slave event burst is coalesced into one forced topology refresh."""

    def test_schedule_topology_refresh_dedups_via_task_id(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The refresh is a leading-edge throttle: a shared task_id, without cancelling a run."""
        player = _wiim_player(
            provider=mock_provider,
            protocol_id=f"{PLAYER_ID_PREFIX}{mock_wiim_device.udn}",
            device=mock_wiim_device,
        )

        player._schedule_topology_refresh()

        mock_provider.mass.create_task.assert_called_once()
        kwargs = mock_provider.mass.create_task.call_args.kwargs
        assert kwargs["task_id"] == f"wiim_topology_{player.protocol_id}"
        assert kwargs.get("abort_existing", False) is False
        # the coroutine is built at the call site, so the forced read is already recorded
        mock_provider.native_groups.refresh_leader.assert_called_once_with(player, force=True)
        mock_provider.mass.create_task.call_args.args[0].close()


class TestTrackFetchedAsFile:
    """A track the device fetches as a file, in which it resumes and seeks by itself."""

    STREAM_URL = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.wav"

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        provider.mass.streams.resolve_stream_url = AsyncMock(return_value=self.STREAM_URL)
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        return player

    def _use_real_timers(self, mass: MagicMock) -> None:
        """
        Give a mocked mass the real timers, so a delayed call runs and can be called off.

        :param mass: The mocked MusicAssistant instance.
        """
        mass.loop = asyncio.get_running_loop()
        mass._tracked_timers = {}
        mass.call_later = MethodType(MusicAssistant.call_later, mass)
        mass.cancel_timer = MethodType(MusicAssistant.cancel_timer, mass)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("served_as_file", "flag"), [(True, "01"), (False, "00")])
    async def test_the_metadata_of_a_track_tells_whether_its_stream_answers_parts(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        served_as_file: bool,
        flag: str,
    ) -> None:
        """The device gets the byte seek flag for a track it can fetch as a file, and only then."""
        serves_as_file = MagicMock(return_value=served_as_file)
        mock_provider.mass.streams.stream_url_serves_as_file = serves_as_file
        mock_wiim_device._invoke_upnp_action = AsyncMock()
        player = self._make_player(mock_provider, mock_wiim_device)
        media = PlayerMedia(
            uri="library://track/1", title="Buena", duration=198, queue_item_id="item"
        )

        await player.play_media(media)
        await player.enqueue_next_media(media)

        played = mock_wiim_device.async_play.await_args.kwargs
        enqueued = mock_wiim_device._invoke_upnp_action.await_args.kwargs
        assert played["uri"] == enqueued["NextURI"] == self.STREAM_URL
        for didl in (played["metadata"], enqueued["NextURIMetaData"]):
            assert f"DLNA.ORG_OP={flag};" in didl
        serves_as_file.assert_called_with(self.STREAM_URL)

    async def _hand_over(
        self, provider: MagicMock, device: MagicMock, served_as_file: bool = True
    ) -> tuple[WiimPlayer, MagicMock]:
        """
        Hand the device a track of 198 s, which it reports as loading.

        :param provider: The mocked WiiM provider.
        :param device: The mocked SDK device.
        :param served_as_file: Whether the stream of the track is answered as a file.
        """
        provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=served_as_file)
        device.play_mode = SOURCE_NETWORK
        player = self._make_player(provider, device)
        await player.play_media(
            PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="item")
        )
        device_media = MagicMock(uri=self.STREAM_URL, title="Buena", duration=198)
        device.current_media = device_media
        device.playing_status = PlayingStatus.LOADING
        return player, device_media

    @pytest.mark.asyncio
    async def test_a_file_the_device_loads_further_in_is_handed_over_again_once(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A device that loads a new file where an earlier seek on it went gets the file again."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)
        handed_over = mock_wiim_device.async_play.await_args

        clock.advance(0.4)
        device_media.position = 10
        await player._sync_position()

        assert mock_wiim_device.async_play.await_args_list == [handed_over, handed_over]

        # the device reports the old position until it has loaded the file again
        clock.advance(0.5)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 2
        assert player.elapsed_time == 0

        clock.advance(2.5)
        device_media.position = 1
        await player._sync_position()

        assert player.elapsed_time == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("position", [1, 250])
    async def test_a_file_is_handed_over_again_wherever_the_device_loads_it(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        clock: _FakeClock,
        position: int,
    ) -> None:
        """A start a second into the file counts, and so does one past its end."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)

        clock.advance(0.4)
        device_media.position = position
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 2
        assert player.elapsed_time == 0

    @pytest.mark.asyncio
    async def test_the_start_of_a_file_is_checked_until_the_device_plays_it(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A report at 0 s while the device loads the file does not end the check of its start."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)

        clock.advance(0.3)
        device_media.position = 0
        await player._sync_position()
        clock.advance(0.1)
        device_media.position = 10
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 2

    @pytest.mark.asyncio
    async def test_the_time_since_the_handover_counts_from_the_second_one(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A position that runs ahead is weighed against the handover the device plays from."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)
        clock.advance(1)
        device_media.position = 10
        await player._sync_position()
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        clock.advance(wiim_player.POSITION_CHECK_TIMEOUT - 0.5)
        device_media.position = 30
        await player._sync_position()

        assert player.elapsed_time == 0

    @pytest.mark.asyncio
    async def test_a_file_reported_at_its_end_is_not_handed_over_again(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """The report of a file at its end, which the device gives before it loads it, is no start."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING

        clock.advance(0.1)
        device_media.position = 198
        await player._sync_position()
        assert mock_wiim_device.async_play.await_count == 1

        clock.advance(0.3)
        device_media.position = 10
        await player._sync_position()
        assert mock_wiim_device.async_play.await_count == 2

    @pytest.mark.asyncio
    async def test_a_file_that_was_stopped_is_not_handed_over_again(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A file Music Assistant stopped before the device played it stays stopped."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)

        await player.stop()
        mock_wiim_device.playing_status = PlayingStatus.STOPPED
        clock.advance(0.4)
        device_media.position = 10
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 1

    @pytest.mark.asyncio
    async def test_a_seek_on_the_device_in_a_file_that_plays_is_not_undone(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A file that plays from its start is left alone, also when the device seeks in it."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)

        clock.advance(0.4)
        device_media.position = 0
        await player._sync_position()
        clock.advance(0.2)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        await player._sync_position()
        clock.advance(3.4)
        device_media.position = 40
        await player._sync_position()
        clock.advance(wiim_player.POSITION_CHECK_TIMEOUT)
        device_media.position = 50
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 1
        assert player.elapsed_time == 50

    @pytest.mark.asyncio
    async def test_a_stream_that_is_no_file_is_not_handed_over_again(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A stream without parts can not be played from anywhere but its start."""
        player, device_media = await self._hand_over(
            mock_provider, mock_wiim_device, served_as_file=False
        )

        clock.advance(0.4)
        device_media.position = 10
        await player._sync_position()

        assert mock_wiim_device.async_play.await_count == 1

    @pytest.mark.asyncio
    async def test_a_failed_second_handover_of_a_file_is_survived(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock, clock: _FakeClock
    ) -> None:
        """A device that refuses the file the second time does not break the read of its position."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)
        mock_wiim_device.async_play = AsyncMock(side_effect=WiimDeviceException("boom"))

        clock.advance(0.4)
        device_media.position = 10
        await player._sync_position()

        mock_wiim_device.async_play.assert_awaited_once()
        assert player.elapsed_time == 0

    @pytest.mark.asyncio
    async def test_a_seek_on_the_device_reads_the_new_position_back(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device that asks for its file again after a seek of its own reports where it is."""
        player = self._make_player(mock_provider, mock_wiim_device)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        device_media = MagicMock(uri=self.STREAM_URL, duration=198, position=26)
        mock_wiim_device.current_media = device_media
        await player._sync_position()
        assert player.elapsed_time == 26
        scheduled: list[tuple[float, Any]] = []
        mock_provider.mass.call_later = lambda delay, target, **_kwargs: scheduled.append(
            (delay, target)
        )

        player.on_file_requested_again()
        device_media.position = 60
        assert len(scheduled) == 1
        delay, target = scheduled[0]
        assert delay < player.poll_interval
        await target()

        assert player.elapsed_time == 60

    @pytest.mark.asyncio
    async def test_the_requests_of_one_seek_read_the_position_back_once(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The requests a device sends for one seek give one read of its position."""
        player = self._make_player(mock_provider, mock_wiim_device)
        self._use_real_timers(mock_provider.mass)

        with patch.object(wiim_player, "FILE_REQUEST_SYNC_DELAY", 0.01):
            for _ in range(3):
                player.on_file_requested_again()
            await asyncio.sleep(0.05)

        mock_provider.mass.create_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_detached_player_is_not_asked_for_its_position(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A read of the position that is still due when the player detaches is called off."""
        player = self._make_player(mock_provider, mock_wiim_device)
        self._use_real_timers(mock_provider.mass)
        mock_provider.wiim_controller.remove_device = AsyncMock()

        with patch.object(wiim_player, "FILE_REQUEST_SYNC_DELAY", 0.01):
            player.on_file_requested_again()
            await player.on_detach()
            await asyncio.sleep(0.05)

        mock_provider.mass.create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_native_queue_prevents_file_handover(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        clock: _FakeClock,
    ) -> None:
        """File recovery must not replace an active native playlist."""
        player, device_media = await self._hand_over(mock_provider, mock_wiim_device)

        with patch.object(type(player._native_queue), "active", True):
            clock.advance(0.4)
            device_media.position = 10
            await player._sync_position()

        mock_wiim_device.async_play.assert_awaited_once()
        assert player._unchecked_file_metadata is None


class TestCommandSourceOverride:
    """A command knows what it just started; the device state can still report the old source."""

    @staticmethod
    def _queue_with_item(provider: MagicMock) -> None:
        """Let the player have a queue that holds an item."""
        provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )

    @pytest.mark.asyncio
    async def test_play_media_reports_the_queue_despite_a_stale_input(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Switching from HDMI back to the MA queue must not keep reporting hdmi."""
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
        self._queue_with_item(mock_provider)
        # the device has not caught up yet: it still reports the input it played
        mock_wiim_device.play_mode = "TV"
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        owner = _attach(player)

        await player.play_media(PlayerMedia(uri="library://track/1", title="New Track"))

        assert player._attr_active_source == owner.player_id

    @pytest.mark.asyncio
    async def test_select_source_reports_the_picked_input(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Picking an input reports that input, not the queue the device still reports."""
        self._queue_with_item(mock_provider)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="http://192.168.1.80:8097/single/x.flac")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        _attach(player)

        await player.select_source("optical")

        assert player._attr_active_source == "optical"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("play_mode", "source", "starts_it"),
        [
            ("Line In", "line_in", True),
            (SOURCE_NETWORK, "line_in", False),
            ("Optical In", "line_in", False),
            ("Bluetooth", "bluetooth", False),
        ],
    )
    async def test_select_source_starts_an_input_the_device_stopped_on(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        play_mode: str,
        source: str,
        starts_it: bool,
    ) -> None:
        """Picking the input a stopped device is still on starts that input again."""
        mock_wiim_device.play_mode = play_mode
        mock_wiim_device.playing_status = PlayingStatus.STOPPED

        async def _switch(mode: str) -> None:
            mock_wiim_device.play_mode = mode

        mock_wiim_device.async_set_play_mode.side_effect = _switch
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        _attach(player)

        await player.select_source(source)

        mock_wiim_device.async_set_play_mode.assert_awaited_once()
        assert mock_wiim_device.async_play.await_count == int(starts_it)


class TestExternalSessionFromThePolledStatus:
    """A session another app started is named from the player status the SDK already polls."""

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        _attach(player)
        return player

    @pytest.mark.asyncio
    async def test_a_session_without_a_uri_reports_the_service_of_its_vendor(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Tidal Connect leaves no URI on the device; its vendor is the only thing that names it."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player = self._make_player(mock_provider, mock_wiim_device)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == "tidal"

    @pytest.mark.asyncio
    async def test_our_own_stream_stays_the_queue_despite_the_vendor(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Music Assistant playing Tidal reports vendor Tidal too, but our stream is still ours."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_provider.mass.streams.publish_ip = "192.168.1.80"
        stream_url = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri=stream_url)
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player = self._make_player(mock_provider, mock_wiim_device)
        owner = _attach(player)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id

    @pytest.mark.asyncio
    async def test_a_device_without_a_polled_status_keeps_the_queue(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A device that never reported a status (no HTTP API) must not read as an external session."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device.supports_http_api = False
        player = self._make_player(mock_provider, mock_wiim_device)
        owner = _attach(player)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id

    @pytest.mark.asyncio
    async def test_the_unknown_uri_placeholder_is_no_external_stream(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The device reports URI "unknown" as a stream starts on its Squeezelite client."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="unknown")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "34", "vendor": ""}
        player = self._make_player(mock_provider, mock_wiim_device)
        owner = _attach(player)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id

    @pytest.mark.asyncio
    async def test_a_handover_in_flight_keeps_the_queue_despite_the_leftover_vendor(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A vendor left from a Tidal Connect session must not claim the queue we just started."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player = self._make_player(mock_provider, mock_wiim_device)
        owner = _attach(player)
        # the stream was handed over and the device has not reported it yet
        player._ma_stream_uri = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id

    @pytest.mark.asyncio
    async def test_an_unrecognised_vendor_reports_the_external_source(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """An app the provider does not map still plays on its own, not on our queue."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Amazon Music"}
        player = self._make_player(mock_provider, mock_wiim_device)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == SOURCE_EXTERNAL

    @pytest.mark.asyncio
    async def test_a_session_named_by_its_vendor_is_not_a_false_play_ack(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A Tidal Connect session plays in network mode without a URI, so it must pass the guard."""
        mock_provider.mass.player_queues.get = MagicMock(return_value=None)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player = self._make_player(mock_provider, mock_wiim_device)

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.PLAYING

    @pytest.mark.asyncio
    async def test_the_false_play_ack_guard_still_holds_while_a_stream_loads(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Right after a handover the vendor is stale, so a PLAYING report without a URI is an ack."""
        mock_provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player = self._make_player(mock_provider, mock_wiim_device)
        player._ma_stream_uri = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.flac"

        player._update_ma_state_from_sdk_cache()

        assert player._attr_playback_state == PlaybackState.IDLE

    def _play_our_later_track(
        self, provider: MagicMock, device: MagicMock, vendor: str
    ) -> tuple[WiimPlayer, Player]:
        """Return a player that plays a later track of its queue, past the handover."""
        provider.mass.player_queues.get = MagicMock(
            return_value=MagicMock(current_item=MagicMock())
        )
        provider.mass.streams.publish_ip = "192.168.1.80"
        device.play_mode = SOURCE_NETWORK
        device.current_media = MagicMock(
            uri="http://192.168.1.80:8097/single/abc/queue/item/uuid:track2.flac"
        )
        device.playing_status = PlayingStatus.PLAYING
        device._player_properties = {"mode": "10", "vendor": vendor}
        player = self._make_player(provider, device)
        owner = _attach(player)
        player._update_ma_state_from_sdk_cache()
        assert player._attr_active_source == owner.player_id
        assert player._attr_playback_state == PlaybackState.PLAYING
        return player, owner

    @pytest.mark.asyncio
    async def test_a_play_report_without_a_uri_during_our_playback_is_no_takeover(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """The vendor the device names for our own stream does not turn a lost URI into Tidal."""
        player, owner = self._play_our_later_track(mock_provider, mock_wiim_device, "Tidal")

        mock_wiim_device.current_media = MagicMock(uri="")
        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == owner.player_id
        assert player._attr_playback_state == PlaybackState.PLAYING

    @pytest.mark.asyncio
    async def test_a_new_vendor_during_our_playback_is_a_takeover(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Tidal Connect started in the app on a device that plays our queue is reported."""
        player, _ = self._play_our_later_track(mock_provider, mock_wiim_device, "")

        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device._player_properties = {"mode": "10", "vendor": "Tidal"}
        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == "tidal"
        assert player._attr_playback_state == PlaybackState.PLAYING

    @pytest.mark.asyncio
    async def test_a_session_after_ours_stopped_is_a_takeover(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Once our session stopped, the same vendor names the session that follows it."""
        player, _ = self._play_our_later_track(mock_provider, mock_wiim_device, "Tidal")

        mock_wiim_device.playing_status = PlayingStatus.STOPPED
        player._update_ma_state_from_sdk_cache()
        mock_wiim_device.current_media = MagicMock(uri="")
        mock_wiim_device.playing_status = PlayingStatus.PLAYING
        player._update_ma_state_from_sdk_cache()

        assert player._attr_active_source == "tidal"
        assert player._attr_playback_state == PlaybackState.PLAYING

    @pytest.mark.asyncio
    async def test_the_missing_player_status_is_logged_once(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """A library bump that drops the polled status must not degrade this quietly."""
        mock_provider.mass.player_queues.get = MagicMock(return_value=None)
        mock_wiim_device.play_mode = SOURCE_NETWORK
        mock_wiim_device.current_media = None
        mock_wiim_device.playing_status = PlayingStatus.PAUSED
        del mock_wiim_device._player_properties
        player = self._make_player(mock_provider, mock_wiim_device)
        _attach(player)
        logger = MagicMock()
        player.logger = logger

        player._update_ma_state_from_sdk_cache()
        player._update_ma_state_from_sdk_cache()

        assert player._polled_player_status() == {}
        assert logger.info.call_count == 1


def test_the_wiim_library_keeps_the_polled_player_status() -> None:
    """The provider reads the status the SDK caches, so pin that the library keeps holding it."""
    assert "_player_properties" in WiimDevice.__annotations__


class TestNativePlayQueue:
    """Test integration of native PlayQueue with the WiiM player."""

    STREAM_URL = "http://192.168.1.80:8097/single/abc/queue/item/uuid:test.wav"

    @pytest.mark.asyncio
    async def test_native_queue_is_opt_in(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Native PlayQueue must be disabled by default."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )

        entries = await player.get_config_entries()
        entry = next(entry for entry in entries if entry.key == CONF_NATIVE_PLAYQUEUE)

        assert entry.default_value is False
        assert entry.advanced is True
        assert entry.requires_reload is True
        assert player._native_queue_enabled() is False

    @pytest.mark.parametrize(
        ("enabled", "role", "members", "expected"),
        [
            (False, NativeGroupRole.STANDALONE, [], False),
            (True, NativeGroupRole.STANDALONE, [], True),
            (True, NativeGroupRole.STANDALONE, ["uuid:test"], True),
            (True, NativeGroupRole.LEADER, ["uuid:test", "uuid:follower"], False),
            (True, NativeGroupRole.FOLLOWER, [], False),
        ],
    )
    def test_native_queue_eligibility(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        enabled: bool,
        role: NativeGroupRole,
        members: list[str],
        expected: bool,
    ) -> None:
        """Only opted-in standalone players may use native PlayQueue."""
        mock_provider.native_groups.role_of.return_value = role
        mock_provider.native_groups.members_of.return_value = members
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )

        with patch.object(player, "get_config_value", return_value=enabled):
            assert player._native_queue_enabled() is expected

    def test_native_queue_requires_device_ip(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Native PlayQueue cannot operate without a device IP."""
        player = _wiim_player(
            provider=mock_provider, protocol_id="uuid:test", device=mock_wiim_device
        )
        mock_wiim_device.ip_address = None

        with patch.object(player, "get_config_value", return_value=True):
            assert player._native_queue_enabled() is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handled", [True, False])
    async def test_play_media_delegates_to_native_queue(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        handled: bool,
    ) -> None:
        """Native playback suppresses DLNA only when the manager handles it."""
        player = self._make_player(mock_provider, mock_wiim_device)
        media = PlayerMedia(
            uri="library://track/1",
            title="Track",
            duration=198,
            queue_item_id="item1",
        )

        with patch.object(player._native_queue, "start", AsyncMock(return_value=handled)) as start:
            await player.play_media(media)

        start.assert_awaited_once()
        assert start.await_args is not None
        passed_media, url, metadata = start.await_args.args
        assert passed_media == media
        assert url == self.STREAM_URL
        assert metadata

        if handled:
            mock_wiim_device.async_play.assert_not_awaited()
            assert player._unchecked_file_metadata is None
        else:
            mock_wiim_device.async_play.assert_awaited_once_with(uri=url, metadata=metadata)
            assert player._unchecked_file_metadata == metadata

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handled", [True, False])
    async def test_enqueue_delegates_to_native_queue(
        self,
        mock_provider: MagicMock,
        mock_wiim_device: MagicMock,
        handled: bool,
    ) -> None:
        """Native enqueue suppresses SetNextAVTransportURI when successful."""
        player = self._make_player(mock_provider, mock_wiim_device)
        media = PlayerMedia(
            uri="library://track/2",
            title="Next Track",
            queue_item_id="item2",
        )

        with patch.object(
            player._native_queue, "enqueue", AsyncMock(return_value=handled)
        ) as enqueue:
            await player.enqueue_next_media(media)

        enqueue.assert_awaited_once()
        assert enqueue.await_args is not None
        passed_media, url, metadata = enqueue.await_args.args
        assert passed_media == media
        assert url == self.STREAM_URL

        if handled:
            mock_wiim_device._invoke_upnp_action.assert_not_awaited()
        else:
            mock_wiim_device._invoke_upnp_action.assert_awaited_once_with(
                "AVTransport",
                "SetNextAVTransportURI",
                NextURI=url,
                NextURIMetaData=metadata,
            )

    @pytest.mark.asyncio
    async def test_stop_resets_native_queue(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Stopping playback also resets the native queue session."""
        player = self._make_player(mock_provider, mock_wiim_device)

        with patch.object(player._native_queue, "reset", AsyncMock()) as reset:
            await player.stop()

        reset.assert_awaited_once()
        mock_wiim_device.async_stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_poll_synchronizes_native_queue(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Polling synchronizes native playback when SDK events are missed."""
        player = self._make_player(mock_provider, mock_wiim_device)

        with patch.object(player._native_queue, "sync_position", AsyncMock()) as sync_position:
            await player.poll()

        sync_position.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_detach_cleans_up_native_queue(
        self, mock_provider: MagicMock, mock_wiim_device: MagicMock
    ) -> None:
        """Detaching the player releases native queue resources."""
        player = self._make_player(mock_provider, mock_wiim_device)
        mock_provider.wiim_controller.remove_device = AsyncMock()

        with patch.object(player._native_queue, "detach", AsyncMock()) as detach:
            await player.on_detach()

        detach.assert_awaited_once()

    def _make_player(self, provider: MagicMock, device: MagicMock) -> WiimPlayer:
        """Create a player with a resolved file-based stream."""
        provider.mass.streams.resolve_stream_url = AsyncMock(return_value=self.STREAM_URL)
        provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=True)
        device._invoke_upnp_action = AsyncMock()
        player = _wiim_player(provider=provider, protocol_id="uuid:test", device=device)
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        return player
