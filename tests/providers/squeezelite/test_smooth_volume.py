"""
Tests for smooth volume transitions of squeezelite speakers, on a running server.

The speakers connect to the real provider and get their real Sendspin bridge. The clock moves
only while the server waits, so each step of a glide lands on the exact moment it is planned for.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioslimproto.models import PlayerState as SlimPlayerState
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import PlaybackState, PlayerFeature

from music_assistant.constants import (
    CONF_PROVIDERS,
    CONF_SMOOTH_VOLUME,
    CONF_VOLUME_CONTROL,
    PLAYER_CONTROL_PROTOCOL,
)
from music_assistant.controllers.players.state_updates import GROUPING_UPDATE_DELAY
from music_assistant.controllers.players.volume_glide import glide_steps
from music_assistant.helpers.announcements import (
    apply_announcement_volume,
    restore_announcement_volume,
)
from music_assistant.providers.sendspin.constants import BRIDGE_PREFIX
from music_assistant.providers.squeezelite import SUPPORTED_FEATURES
from music_assistant.providers.squeezelite.constants import DEFAULT_PLAYER_VOLUME
from music_assistant.providers.squeezelite.provider import SqueezelitePlayerProvider
from tests.common import virtual_loop_clock

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.providers.squeezelite.player import SqueezelitePlayer

KITCHEN = "b8:27:eb:11:22:33"
OFFICE = "b8:27:eb:44:55:66"

GLIDE_TO_60 = [
    (round(offset, 3), level) for offset, level in glide_steps(DEFAULT_PLAYER_VOLUME, 60)
]


@dataclass
class _Speaker:
    """A connected squeezelite speaker."""

    player: Player
    protocol: SqueezelitePlayer
    # its Sendspin output, which plays through its bridge
    bridge_output: PlayerProtocol
    # each level it was sent, with the moment it was sent
    sent: list[tuple[float, int]] = field(default_factory=list)

    def sent_since(self, started: float) -> list[tuple[float, int]]:
        """Return each level it was sent since a moment, with the seconds since that moment."""
        return [(round(at - started, 3), level) for at, level in self.sent if at >= started]


@pytest.fixture(autouse=True)
async def clock() -> AsyncIterator[None]:
    """Run the test, and the server it boots, on a clock that moves only while the loop waits."""
    with virtual_loop_clock():
        yield


@pytest.fixture
async def squeezelite(mass: MusicAssistant) -> SqueezelitePlayerProvider:
    """Return the squeezelite provider of a running server, which listens on no port."""
    record = {"type": "player", "domain": "squeezelite", "instance_id": "squeezelite"}
    mass.config.set(f"{CONF_PROVIDERS}/squeezelite", record)
    provider = SqueezelitePlayerProvider(
        mass,
        mass.get_provider_manifest("squeezelite"),
        ProviderConfig.from_dict({**record, "values": {}}),
        SUPPORTED_FEATURES,
    )
    with (
        patch("music_assistant.providers.squeezelite.provider.logging"),
        patch.object(provider, "_validate_all_ports", AsyncMock()),
    ):
        await provider.handle_async_init()
    assert provider.slimproto is not None
    provider.slimproto.subscribe(provider._handle_slimproto_event)
    provider.available = True
    mass._providers[provider.instance_id] = provider
    return provider


async def _connect(
    provider: SqueezelitePlayerProvider, mac_address: str, model: str = "SqueezeLite"
) -> _Speaker:
    """
    Let a speaker connect, and return it once its player and its Sendspin bridge are there.

    :param provider: The squeezelite provider.
    :param mac_address: The MAC address of the speaker.
    :param model: The device model it reports.
    """
    assert provider.slimproto is not None
    reader, writer = asyncio.StreamReader(), MagicMock(drain=AsyncMock())
    writer.is_closing.return_value = False
    # without an IP address, the server looks up no MAC address on the network
    writer.get_extra_info.return_value = None
    await provider.slimproto._create_client(reader, writer)
    mac = bytes.fromhex(mac_address.replace(":", ""))
    # the hello of squeezelite: its device type, revision and MAC address, then what it can do
    capabilities = f"ModelName={model},MaxSampleRate=192000,flc,pcm,mp3".encode()
    hello = struct.pack("BB6s", 12, 0, mac).ljust(36, b"\0") + capabilities
    reader.feed_data(b"HELO" + struct.pack("!I", len(hello)) + hello)
    await asyncio.sleep(1)

    protocol = cast("SqueezelitePlayer", provider.get_protocol(mac_address))
    bridge_output = provider.mass.players.get_protocol(BRIDGE_PREFIX + mac.hex())
    assert bridge_output is not None
    assert bridge_output.player is not None
    assert bridge_output.player is protocol.player
    speaker = _Speaker(bridge_output.player, protocol, bridge_output)

    def _write(packet: bytes) -> None:
        if packet[2:6] == b"audg":
            now = asyncio.get_running_loop().time()
            speaker.sent.append((now, protocol.client.volume_level))

    writer.write.side_effect = _write
    return speaker


def _play(
    speaker: _Speaker,
    *,
    bridged: bool,
    volume_control: str = PLAYER_CONTROL_NATIVE,
    smooth: bool = True,
) -> None:
    """
    Let a speaker play.

    :param speaker: The speaker.
    :param bridged: Whether it plays the stream of its Sendspin bridge, or one of its own.
    :param volume_control: The volume control its player is set to.
    :param smooth: Whether its player has smooth volume transitions on.
    """
    player, output = speaker.player, speaker.bridge_output if bridged else speaker.protocol
    config = speaker.protocol.mass.config
    config.set_player_value(player.player_id, CONF_VOLUME_CONTROL, volume_control)
    config.set_player_value(player.player_id, CONF_SMOOTH_VOLUME, smooth)
    player.set_active_output_protocol(output.protocol_id)
    if bridged:
        output._attr_playback_state = PlaybackState.PLAYING
    else:
        speaker.protocol.client._state = SlimPlayerState.PLAYING
        speaker.protocol.update_attributes()
    player.update_state(force_update=True)

    follows = volume_control == PLAYER_CONTROL_PROTOCOL
    assert player.volume_control == (output.protocol_id if follows else PLAYER_CONTROL_NATIVE)
    assert player.playback_state == PlaybackState.PLAYING


async def _over_a_second[T](read: Callable[[], T]) -> set[T]:
    """Return every value something has over the next second."""
    values = set()
    for _ in range(100):
        values.add(read())
        await asyncio.sleep(0.01)
    return values


@pytest.mark.parametrize(
    ("bridged", "volume_control"),
    [
        pytest.param(False, PLAYER_CONTROL_NATIVE, id="its own stream"),
        pytest.param(True, PLAYER_CONTROL_NATIVE, id="the stream of its bridge"),
        pytest.param(True, PLAYER_CONTROL_PROTOCOL, id="the stream and volume of its bridge"),
    ],
)
async def test_the_volume_glides_whichever_output_plays(
    mass: MusicAssistant,
    squeezelite: SqueezelitePlayerProvider,
    bridged: bool,
    volume_control: str,
) -> None:
    """The speaker gets each step on its moment, while its player shows the target all along."""
    speaker = await _connect(squeezelite, KITCHEN)
    player = speaker.player
    _play(speaker, bridged=bridged, volume_control=volume_control)

    started = asyncio.get_running_loop().time()
    await mass.players.cmd_volume_set(player.player_id, 60)
    shown = await _over_a_second(lambda: (player.volume_level, player.state.volume_level))

    assert speaker.sent_since(started) == GLIDE_TO_60
    assert shown == {(60, 60)}
    # the bridge took over what the speaker ended on
    assert (speaker.protocol.volume_level, speaker.bridge_output.volume_level) == (60, 60)


@pytest.mark.parametrize(
    "volume_control",
    [
        pytest.param(PLAYER_CONTROL_NATIVE, id="their own volume"),
        pytest.param(PLAYER_CONTROL_PROTOCOL, id="the volume of their bridge"),
    ],
)
async def test_a_group_glides_by_the_setting_of_each_speaker(
    mass: MusicAssistant, squeezelite: SqueezelitePlayerProvider, volume_control: str
) -> None:
    """A speaker with the setting off jumps, and the group shows the target all along."""
    kitchen = await _connect(squeezelite, KITCHEN)
    office = await _connect(squeezelite, OFFICE)
    leader, member = kitchen.player, office.player
    # by then the first player heard of the second one
    await asyncio.sleep(GROUPING_UPDATE_DELAY)
    await mass.players.cmd_set_members(leader.player_id, player_ids_to_add=[member.player_id])
    # the group plays over Sendspin
    assert leader.active_output_protocol == kitchen.bridge_output.protocol_id
    assert member.active_output_protocol == office.bridge_output.protocol_id
    _play(kitchen, bridged=True, volume_control=volume_control)
    _play(office, bridged=True, volume_control=volume_control, smooth=False)

    started = asyncio.get_running_loop().time()
    await mass.players.cmd_group_volume(leader.player_id, 60)
    shown = await _over_a_second(
        lambda: (
            leader.state.group_volume,
            leader.state.volume_level,
            member.state.volume_level,
        )
    )

    assert kitchen.sent_since(started) == GLIDE_TO_60
    assert office.sent_since(started) == [(0.0, 60)]
    assert shown == {(60, 60, 60)}


async def test_an_announcement_changes_the_volume_at_once_through_the_bridge(
    mass: MusicAssistant, squeezelite: SqueezelitePlayerProvider
) -> None:
    """The announcement volume ends a running glide, and the level after it lands at once too."""
    speaker = await _connect(squeezelite, KITCHEN)
    _play(speaker, bridged=True, volume_control=PLAYER_CONTROL_PROTOCOL)
    volumes_before: dict[str, int] = {}

    started = asyncio.get_running_loop().time()
    await mass.players.cmd_volume_set(speaker.player.player_id, 60)
    await asyncio.sleep(0.12)
    await apply_announcement_volume(mass, [speaker.player], 80, volumes_before)
    await asyncio.sleep(1)
    await restore_announcement_volume(mass, volumes_before, logging.getLogger(__name__))
    await asyncio.sleep(1)

    assert speaker.sent_since(started) == [*GLIDE_TO_60[:3], (0.12, 80), (1.12, 60)]


async def test_a_level_from_an_lms_app_lands_at_once(
    mass: MusicAssistant, squeezelite: SqueezelitePlayerProvider
) -> None:
    """A level set outside of Music Assistant does not glide, shows right away and stays."""
    speaker = await _connect(squeezelite, KITCHEN)
    player = speaker.player
    _play(speaker, bridged=True, volume_control=PLAYER_CONTROL_PROTOCOL)
    await mass.players.cmd_volume_set(player.player_id, 60)
    await asyncio.sleep(0.5)
    assert squeezelite.slimproto is not None

    started = asyncio.get_running_loop().time()
    await squeezelite.slimproto.cli._handle_command((KITCHEN, ["mixer", "volume", 45]))
    await asyncio.sleep(0)
    shown = await _over_a_second(lambda: (player.volume_level, player.state.volume_level))

    assert speaker.sent_since(started) == [(0.0, 45)]
    assert shown == {(45, 45)}


@pytest.mark.parametrize(
    ("model", "offered"),
    [
        pytest.param("SqueezeLite", 1, id="a squeezelite speaker"),
        pytest.param("WiiM Player", 0, id="a WiiM"),
    ],
)
async def test_the_setting_is_offered_once(
    mass: MusicAssistant, squeezelite: SqueezelitePlayerProvider, model: str, offered: int
) -> None:
    """A speaker has one setting for all its outputs, and none when they do not glide."""
    speaker = await _connect(squeezelite, KITCHEN, model)

    for output in (speaker.protocol, speaker.bridge_output):
        assert output.supports_feature(PlayerFeature.SMOOTH_VOLUME) is bool(offered)
    entries = await mass.config.get_player_config_entries(speaker.player.player_id)
    assert [entry.key for entry in entries].count(CONF_SMOOTH_VOLUME) == offered
