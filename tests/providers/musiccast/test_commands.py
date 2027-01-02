"""Tests for the translation of player commands into MusicCast and UPnP requests."""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiomusiccast.features import DeviceFeature
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.musiccast.constants import (
    CONF_PLAYER_HANDLE_SOURCE_DISABLED,
    CONF_PLAYER_TURN_OFF_ON_LEAVE,
)
from music_assistant.providers.musiccast.player import UpnpUpdateHelper

from .conftest import FakeAVTransport, MusicCastNetwork, add_capabilities


@pytest.mark.parametrize(
    ("command", "source", "expected_upnp", "expected_device"),
    [
        pytest.param("play", "music_assistant", ["play"], [], id="play-ma"),
        pytest.param("pause", "music_assistant", ["stop"], [], id="pause-ma-stops"),
        pytest.param("stop", "music_assistant", ["stop"], [], id="stop-ma"),
        pytest.param("next_track", "music_assistant", ["next"], [], id="next-ma"),
        pytest.param("previous_track", "music_assistant", ["previous"], [], id="previous-ma"),
        pytest.param("play", "spotify", [], ["netusb_play"], id="play-net"),
        pytest.param("pause", "spotify", [], ["netusb_pause"], id="pause-net"),
        pytest.param("stop", "spotify", [], ["netusb_stop"], id="stop-net"),
        pytest.param("next_track", "spotify", [], ["netusb_next_track"], id="next-net"),
        pytest.param("previous_track", "spotify", [], ["netusb_previous_track"], id="previous-net"),
        pytest.param("next_track", "tuner", [], ["tuner_next_station"], id="next-tuner"),
        pytest.param(
            "previous_track", "tuner", [], ["tuner_previous_station"], id="previous-tuner"
        ),
        pytest.param("pause", "tuner", [], [], id="pause-tuner"),
        pytest.param("play", "cd", [], ["cd_play"], id="play-cd"),
        pytest.param("pause", "cd", [], ["cd_pause"], id="pause-cd"),
        pytest.param("stop", "cd", [], ["cd_stop"], id="stop-cd"),
        pytest.param("next_track", "cd", [], ["cd_next_track"], id="next-cd"),
        pytest.param("previous_track", "cd", [], ["cd_previous_track"], id="previous-cd"),
        pytest.param("play", "audio1", [], [], id="play-input"),
        pytest.param("next_track", "audio1", [], [], id="next-input"),
    ],
)
async def test_transport_command_goes_to_what_plays(
    network: MusicCastNetwork,
    avt: FakeAVTransport,
    command: str,
    source: str,
    expected_upnp: list[str],
    expected_device: list[str],
) -> None:
    """A stream of MA is controlled over UPnP, a net source, tuner or CD over the device API."""
    player = network.player("A___main")
    data = player.physical_device.device.data
    data.netusb_input = "spotify"
    data.zones["main"].input = "server" if source == "music_assistant" else source
    player.upnp_update_helper = UpnpUpdateHelper(
        last_poll=time.time(),
        controlled_by_mass=source == "music_assistant",
        current_uri="http://ma:8097/single/session/pl_living/item/A___main.flac",
    )

    await getattr(player, command)()

    assert avt.requests == expected_upnp
    assert player.physical_device.device.commands == expected_device


@pytest.mark.parametrize(
    ("zone_input", "netusb_seekable", "expected_seekable_sources"),
    [
        pytest.param("spotify", True, {"spotify"}, id="net-track-allows-seeking"),
        pytest.param("spotify", False, set(), id="net-track-without-seeking"),
        pytest.param("audio1", True, set(), id="input"),
    ],
)
async def test_only_a_net_track_that_allows_seeking_is_seekable(
    network: MusicCastNetwork,
    monkeypatch: pytest.MonkeyPatch,
    zone_input: str,
    netusb_seekable: bool,
    expected_seekable_sources: set[str],
) -> None:
    """The zone offers seeking only on a net source whose track allows it."""
    player = network.player("A___zone2")
    device = player.physical_device.device
    device.data.netusb_input = "spotify"
    device.data.zones["zone2"].input = zone_input
    device.netusb_seekable = netusb_seekable
    player.upnp_update_helper = UpnpUpdateHelper(
        last_poll=time.time(), controlled_by_mass=False, current_uri=None
    )
    monkeypatch.setattr(player, "update_state", MagicMock())
    await player.set_static_attributes()

    await player.set_dynamic_attributes()

    assert {x.id for x in player._attr_source_list if x.can_seek} == expected_seekable_sources


async def test_a_seek_moves_the_net_track(network: MusicCastNetwork) -> None:
    """A seek moves the position in the track of the net source."""
    player = network.player("A___main")
    device = player.physical_device.device
    device.data.netusb_input = "spotify"
    device.data.zones["main"].input = "spotify"
    device.netusb_seekable = True

    await player.seek(30)

    assert player.zone_device.media_position == 30


@pytest.mark.parametrize(
    ("zone2_power", "zone2_settings", "zone2_disabled", "expected_zone2"),
    [
        pytest.param("on", {}, False, ("audio1", "on"), id="powered-zone-hands-over-net"),
        pytest.param("standby", {}, False, ("server", "standby"), id="zone-in-standby-left-alone"),
        pytest.param(
            "on",
            {CONF_PLAYER_HANDLE_SOURCE_DISABLED: True},
            False,
            ("server", "on"),
            id="zone-handling-disabled",
        ),
        pytest.param("on", {}, True, ("server", "on"), id="zone-player-disabled"),
        pytest.param(
            "on",
            {CONF_PLAYER_TURN_OFF_ON_LEAVE: True},
            False,
            ("audio1", "standby"),
            id="zone-turned-off-on-leave",
        ),
    ],
)
async def test_play_media_takes_net_from_other_zone(
    network: MusicCastNetwork,
    avt: FakeAVTransport,
    monkeypatch: pytest.MonkeyPatch,
    zone2_power: str,
    zone2_settings: dict[str, bool],
    zone2_disabled: bool,
    expected_zone2: tuple[str, str],
) -> None:
    """Playing on a zone moves a powered other zone off the net input, as its settings say."""
    monkeypatch.setattr("music_assistant.providers.musiccast.player.asyncio.sleep", AsyncMock())
    network.config_values.update(zone2_settings)
    if zone2_disabled:
        network.disabled.add("A___zone2")
    url = "http://ma:8097/single/session/pl_living/item/A___main.flac"
    network.mass.streams.resolve_stream_url = AsyncMock(return_value=url)
    player = network.player("A___main")
    zones = player.physical_device.device.data.zones
    zones["zone2"].input = "server"
    zones["zone2"].power = zone2_power

    await player.play_media(PlayerMedia(uri="pl_living_item_1"))

    assert (zones["zone2"].input, zones["zone2"].power) == expected_zone2
    assert zones["main"].input == "server"
    # a stop first, so a play right after another does not wedge the renderer
    assert avt.requests == ["stop", f"set_url {url}", "play"]
    assert player.upnp_update_helper is not None
    assert player.upnp_update_helper.controlled_by_mass


@pytest.mark.parametrize(
    ("option_key", "option_value", "expected_value"),
    [
        pytest.param("zone_ENHANCER", False, False, id="switch"),
        pytest.param("zone_TONE_CONTROL_bass", 4, 4, id="number"),
        pytest.param("zone_TONE_CONTROL_bass", 8, 0, id="number-out-of-range"),
        pytest.param("zone_SLEEP", "30", 30, id="option-with-number-key"),
        pytest.param("zone_SLEEP", "45", 0, id="unknown-option"),
        pytest.param("zone_PARTY_MODE", True, False, id="read-only"),
    ],
)
async def test_set_option_checks_the_value(
    network: MusicCastNetwork,
    option_key: str,
    option_value: bool | int | str,
    expected_value: bool | int,
) -> None:
    """A valid value reaches the receiver, an invalid one or a read-only option changes nothing."""
    player = network.player("A___main")
    values = add_capabilities(player.zone_device.zone_data)

    await player.set_option(option_key, option_value)

    assert values[option_key] == expected_value


@pytest.mark.parametrize(
    ("zone", "features", "expected_actions"),
    [
        pytest.param(
            "main",
            DeviceFeature.SYSTEM_REBOOT | DeviceFeature.NETWORK_REBOOT,
            ["reboot", "reboot_network_module"],
            id="main-zone",
        ),
        pytest.param(
            "main", DeviceFeature.NETWORK_REBOOT, ["reboot_network_module"], id="network-only"
        ),
        pytest.param("main", DeviceFeature.NONE, [], id="not-supported"),
        pytest.param(
            "zone2", DeviceFeature.SYSTEM_REBOOT | DeviceFeature.NETWORK_REBOOT, [], id="zone2"
        ),
    ],
)
async def test_main_zone_offers_the_restarts_of_the_device(
    network: MusicCastNetwork, zone: str, features: DeviceFeature, expected_actions: list[str]
) -> None:
    """The main zone has a button for each restart the device supports, the other zones none."""
    player = network.player(f"A___{zone}")
    device = player.physical_device.device
    device.features = features

    actions = [x.key for x in await player.get_config_entries() if x.type == ConfigEntryType.ACTION]
    for action in actions:
        await player.handle_config_action(action)

    assert actions == expected_actions
    assert device.commands == expected_actions


@pytest.mark.parametrize("action", ["reboot", "reboot_network_module"])
async def test_a_restart_the_device_does_not_answer_is_reported(
    network: MusicCastNetwork, action: str
) -> None:
    """A device that does not answer the restart gives an error the user can read."""
    player = network.player("A___main")
    player.physical_device.device.fail_restart = True

    with pytest.raises(PlayerCommandFailed) as err:
        await player.handle_config_action(action)

    assert err.value.translation_key == "restart_not_confirmed"
