"""
Tests for smooth volume transitions of AirPlay players that play through their Sendspin bridge.

The devices get their real bridge on a running server. The clock moves only while the server
waits, so each step of a glide lands on the exact moment it is planned for.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import PlaybackState, PlayerFeature
from pyatv.const import FeatureName
from zeroconf import ServiceStateChange

from music_assistant.constants import (
    CONF_PROVIDERS,
    CONF_SMOOTH_VOLUME,
    CONF_VOLUME_CONTROL,
    PLAYER_CONTROL_PROTOCOL,
)
from music_assistant.controllers.players.volume_glide import glide_steps
from music_assistant.providers.airplay.constants import FALLBACK_VOLUME
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.helpers import ReceiverInfo
from music_assistant.providers.airplay.provider import AirPlayProvider
from music_assistant.providers.sendspin.constants import BRIDGE_PREFIX
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.common import virtual_loop_clock
from tests.providers.airplay.test_lifecycle import (
    _homepod,
    _service,
    apple_controls,  # noqa: F401
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.airplay.player import AirPlayPlayer

pytestmark = pytest.mark.usefixtures("apple_controls")

AIRPLAY = "music_assistant.providers.airplay"
GLIDE_TO_60 = [
    (round(offset, 3), f"VOLUME={level}") for offset, level in glide_steps(FALLBACK_VOLUME, 60)
]


@pytest.fixture(autouse=True)
async def clock() -> AsyncIterator[None]:
    """Run the test, and the server it boots, on a clock that moves only while the loop waits."""
    with virtual_loop_clock():
        yield


@pytest.fixture(autouse=True)
def off_the_network() -> Iterator[None]:
    """Keep the server from asking the network about the devices."""
    with (
        patch(f"{AIRPLAY}.player.probe_receiver_info", AsyncMock(return_value=ReceiverInfo())),
        patch("music_assistant.helpers.util.get_mac_address", AsyncMock(return_value=None)),
    ):
        yield


@pytest.fixture
async def provider(mass: MusicAssistant) -> AirPlayProvider:
    """Return the AirPlay provider of a running server, without its network services."""
    record = {"type": "player", "domain": "airplay", "instance_id": "airplay"}
    mass.config.set(f"{CONF_PROVIDERS}/airplay", record)
    provider = AirPlayProvider(
        mass,
        mass.get_provider_manifest("airplay"),
        ProviderConfig.from_dict({**record, "values": {}}),
    )
    ptp_daemon = MagicMock(acquire=AsyncMock(), release=AsyncMock())
    with (
        patch(f"{AIRPLAY}.provider.select_free_port", AsyncMock(return_value=39831)),
        patch(f"{AIRPLAY}.provider.asyncio.start_server", AsyncMock(return_value=MagicMock())),
        patch(f"{AIRPLAY}.provider.PtpDaemon.get", return_value=ptp_daemon),
    ):
        await provider.handle_async_init()
    provider.available = True
    mass._providers[provider.instance_id] = provider
    return provider


@pytest.mark.parametrize(
    ("record", "settings", "in_control"),
    [
        pytest.param(_service(), {}, "bridge", id="a receiver"),
        pytest.param(_homepod(None), {}, "airplay", id="a HomePod"),
        pytest.param(
            _homepod(None),
            {CONF_VOLUME_CONTROL: PLAYER_CONTROL_PROTOCOL},
            "bridge",
            id="a HomePod whose volume follows its output",
        ),
    ],
)
async def test_the_volume_glides_through_the_bridge(
    mass: MusicAssistant,
    provider: AirPlayProvider,
    record: AsyncServiceInfo,
    settings: dict[str, str],
    in_control: str,
) -> None:
    """
    The device gets each step on its moment, while its player shows the target all along.

    :param record: The record of the device.
    :param settings: Settings of its player.
    :param in_control: Which of its protocols controls the volume of the player.
    """
    airplay, bridge = await _attach(mass, provider, record, settings)
    sent: list[tuple[float, str]] = []

    async def _note(command: str) -> bool:
        sent.append((asyncio.get_running_loop().time(), command))
        return True

    # the stream the bridge feeds the device, which is in no session
    airplay.stream = MagicMock(running=True, session=None, send_cli_command=_note, stop=AsyncMock())
    player = _play_over(bridge)
    controls = {"bridge": bridge.protocol_id, "airplay": PLAYER_CONTROL_NATIVE}
    assert player.volume_control == controls[in_control]

    started = asyncio.get_running_loop().time()
    await mass.players.cmd_volume_set(player.player_id, 60)
    shown = set()
    for _ in range(300):
        shown.add((player.volume_level, player.state.volume_level))
        await asyncio.sleep(0.01)

    assert [(round(at - started, 3), command) for at, command in sent] == GLIDE_TO_60
    assert shown == {(60, 60)}
    assert (airplay.volume_level, bridge.volume_level) == (60, 60)


async def test_the_volume_jumps_while_the_device_still_connects(
    mass: MusicAssistant, provider: AirPlayProvider
) -> None:
    """Without a stream a HomePod is told the level itself, once, also when the bridge plays."""
    follows_output = {CONF_VOLUME_CONTROL: PLAYER_CONTROL_PROTOCOL}
    homepod, bridge = await _attach(mass, provider, _homepod(None), follows_output)
    assert isinstance(homepod, AirPlayControlPlayer)
    assert homepod.stream is None
    device = MagicMock(audio=MagicMock(set_volume=AsyncMock()))
    device.features.in_state.side_effect = lambda _, feature: feature == FeatureName.SetVolume
    homepod._mrp_device = device
    player = _play_over(bridge)
    assert player.volume_control == bridge.protocol_id

    await mass.players.cmd_volume_set(player.player_id, 60)
    await asyncio.sleep(3)

    device.audio.set_volume.assert_awaited_once_with(60)
    assert player.state.volume_level == 60


async def _attach(
    mass: MusicAssistant,
    provider: AirPlayProvider,
    record: AsyncServiceInfo,
    settings: dict[str, str],
) -> tuple[AirPlayPlayer, SendspinPlayer]:
    """
    Attach a device with smooth volume transitions on, and return its protocol and its bridge.

    :param mass: The running server.
    :param provider: The AirPlay provider.
    :param record: The record of the device.
    :param settings: Other settings of its player.
    """
    await provider.on_mdns_service_state_change(record.name, ServiceStateChange.Added, record)
    await asyncio.sleep(1)
    (airplay,) = provider.get_players()
    bridge = mass.players.get_protocol(BRIDGE_PREFIX + airplay.protocol_id.removeprefix("ap"))
    assert isinstance(bridge, SendspinPlayer)
    assert bridge.player is not None
    assert bridge.player is airplay.player
    assert bridge.supports_feature(PlayerFeature.SMOOTH_VOLUME)
    player_id = bridge.player.player_id
    entries = await mass.config.get_player_config_entries(player_id)
    assert [entry.key for entry in entries].count(CONF_SMOOTH_VOLUME) == 1
    mass.config.set_player_value(player_id, CONF_SMOOTH_VOLUME, True)
    for key, value in settings.items():
        mass.config.set_player_value(player_id, key, value)
    return airplay, bridge


def _play_over(bridge: SendspinPlayer) -> Player:
    """Let the player of a bridge play over it, and return the player."""
    player = bridge.player
    assert player is not None
    bridge._attr_playback_state = PlaybackState.PLAYING
    player.set_active_output_protocol(bridge.protocol_id)
    player.update_state(force_update=True)
    assert player.playback_state == PlaybackState.PLAYING
    return player
