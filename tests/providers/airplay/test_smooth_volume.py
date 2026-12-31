"""
Tests for smooth volume transitions of AirPlay players, on a running server.

The players play real stream sessions, whose cliairplay processes are replaced by ones that note
each volume command they read from their command pipe, and when.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import IdentifierType, PlaybackState
from pyatv.const import DeviceState, FeatureName
from pyatv.interface import Playing

from music_assistant.constants import (
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    CONF_SMOOTH_VOLUME,
    CONF_VOLUME_CONTROL,
    OUTPUT_PROTOCOL_NATIVE,
    PLAYER_CONTROL_PROTOCOL,
)
from music_assistant.controllers.players.volume_glide import glide_steps
from music_assistant.helpers.announcements import (
    apply_announcement_volume,
    restore_announcement_volume,
)
from music_assistant.helpers.named_pipe import AsyncNamedPipeWriter
from music_assistant.providers.airplay.constants import (
    CONF_AIRPLAY_CREDENTIALS,
    CONF_STORED_VOLUME,
    FALLBACK_VOLUME,
)
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.stream import AirPlayStream
from tests.providers.airplay.test_group_leader_loss import (
    _cli,
    _write_command,
    cliairplay,  # noqa: F401
)
from tests.providers.airplay.test_lifecycle import (
    APPLE_TV_ID,
    APPLE_TV_PROTOCOL_ID,
    DEVICE_ID,
    FIRST_HOMEPOD_ID,
    FIRST_HOMEPOD_PROTOCOL_ID,
    HOMEPOD_PROTOCOL_ID,
    MEMBER_MAC,
    PROTOCOL_ID,
    SECOND_PAIR_HOMEPOD_ID,
    SECOND_PAIR_HOMEPOD_PROTOCOL_ID,
    _announce,
    _apple_tv,
    _homepod,
    _pair_homepod,
    _player_of,
    _service,
    _set_device,
    apple_controls,  # noqa: F401
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant.providers.airplay.player import AirPlayPlayer
    from music_assistant.providers.airplay.provider import AirPlayProvider
    from tests.scenarios.harness import Scenario

    # each level a receiver was sent, with the moment it was sent, by its protocol id
    type Sent = dict[str, list[tuple[float, int]]]

pytestmark = pytest.mark.usefixtures("apple_controls")

GLIDE_TO_60 = [(round(offset, 3), level) for offset, level in glide_steps(FALLBACK_VOLUME, 60)]
# past the repeat of the start volume of a session
AFTER_START = 5
# an Apple TV without HomePods as its speakers
PLAIN_APPLE_TV = _set_device(
    "Apple TV", APPLE_TV_ID, "192.168.1.60", None, model="AppleTV14,1", flags="0x644"
)

_write_cli_command = AirPlayStream._write_cli_command


@pytest.fixture(autouse=True)
def sent(cliairplay: None) -> Iterator[Sent]:  # noqa: ARG001, F811
    """Let each process read the command pipe of its stream, and return the levels it reads."""
    streams: dict[str, AirPlayStream] = {}
    levels: Sent = defaultdict(list)

    async def _build_cli_args(stream: AirPlayStream, *_args: Any) -> list[str]:
        streams[stream.commands_pipe.path] = stream
        return []

    async def _write(pipe: AsyncNamedPipeWriter, data: bytes) -> bool:
        stream, command = streams[pipe.path], data.decode().strip()
        if command.startswith("VOLUME="):
            level = int(command.removeprefix("VOLUME="))
            levels[stream.player.protocol_id].append((asyncio.get_running_loop().time(), level))
        return await _write_command(stream, command)

    with (
        patch.object(AirPlayStream, "_build_cli_args", _build_cli_args),
        patch.object(AirPlayStream, "_write_cli_command", _write_cli_command),
        patch.object(AsyncNamedPipeWriter, "write", _write),
    ):
        yield levels


async def _attach(
    scenario: Scenario, provider: AirPlayProvider, *records: AsyncServiceInfo, smooth: bool = True
) -> AirPlayPlayer:
    """
    Attach a device, and return the protocol of its player.

    :param records: The record of the device, or those of the devices of its set.
    :param smooth: Whether its player has smooth volume transitions on.
    """
    for record in records:
        await _announce(scenario, provider, record)
    protocol = provider.get_players()[-1]
    if protocol.needs_setup:
        # an Apple TV is paired first
        protocol._update_setup_data(CONF_AIRPLAY_CREDENTIALS, "a" * 192)
        protocol.update_state()
    await scenario.idle()
    await scenario.configure_player(_player_of(protocol).player_id, **{CONF_SMOOTH_VOLUME: smooth})
    return protocol


async def _play(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent, *records: AsyncServiceInfo
) -> AirPlayPlayer:
    """
    Play on a device with smooth volume transitions on, and return the protocol of its player.

    :param sent: The levels its receivers are sent, which this forgets.
    :param records: The record of the device, or those of the devices of its set.
    """
    protocol = await _attach(scenario, provider, *records)
    await scenario.play(_player_of(protocol).player_id)
    await scenario.advance(AFTER_START)
    sent.clear()
    return protocol


async def _over[T](scenario: Scenario, seconds: float, read: Callable[[], T]) -> set[T]:
    """Return every value something has over the given time."""
    values = set()
    for _ in range(round(seconds / 0.01)):
        values.add(read())
        await scenario.advance(0.01)
    return values


def _since(sent: Sent, started: float) -> Sent:
    """Return the levels the receivers were sent, with the seconds since a moment."""
    return {
        protocol_id: [(round(at - started, 3), level) for at, level in levels]
        for protocol_id, levels in sent.items()
    }


@pytest.mark.parametrize(
    ("records", "heard_on"),
    [
        pytest.param([_service()], [PROTOCOL_ID], id="a receiver"),
        pytest.param([_homepod(None)], [HOMEPOD_PROTOCOL_ID], id="a HomePod"),
        pytest.param([PLAIN_APPLE_TV], [APPLE_TV_PROTOCOL_ID], id="an Apple TV"),
        pytest.param(
            [_pair_homepod(FIRST_HOMEPOD_ID, 0), _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1)],
            [FIRST_HOMEPOD_PROTOCOL_ID, SECOND_PAIR_HOMEPOD_PROTOCOL_ID],
            id="a stereo pair",
        ),
        pytest.param([_homepod(), _apple_tv()], [HOMEPOD_PROTOCOL_ID], id="a home theater set"),
    ],
)
async def test_the_volume_glides_on_every_speaker_that_is_heard(
    scenario: Scenario,
    provider: AirPlayProvider,
    sent: Sent,
    records: list[AsyncServiceInfo],
    heard_on: list[str],
) -> None:
    """Each speaker gets every step on its moment, while the player shows the target all along."""
    protocol = await _play(scenario, provider, sent, *records)
    player = _player_of(protocol)

    started = scenario.mass.loop.time()
    await scenario.command(scenario.mass.players.cmd_volume_set(player.player_id, 60))
    shown = await _over(scenario, 3, lambda: (player.volume_level, player.state.volume_level))

    assert _since(sent, started) == dict.fromkeys(heard_on, GLIDE_TO_60)
    assert shown == {(60, 60)}
    assert scenario.mass.config.get_protocol_value(protocol.protocol_id, CONF_STORED_VOLUME) == 60


@pytest.mark.parametrize(
    ("record", "report"),
    [
        pytest.param(
            _service(),
            lambda protocol, level: protocol.update_volume_from_device(level),
            id="a receiver, over DACP",
        ),
        pytest.param(
            _homepod(None),
            lambda protocol, level: protocol._handle_volume_update("mrp", level),
            id="a HomePod, over its control connection",
        ),
    ],
)
async def test_a_level_the_device_reports_back_is_no_change_of_its_own(
    scenario: Scenario,
    provider: AirPlayProvider,
    sent: Sent,
    record: AsyncServiceInfo,
    report: Callable[[AirPlayPlayer, int], None],
) -> None:
    """The levels of a glide that come back late do not show, and are not sent once more."""
    protocol = await _play(scenario, provider, sent, record)
    player = _player_of(protocol)
    for offset, level in GLIDE_TO_60:
        # the last one comes back 1.9 seconds after the glide
        scenario.mass.loop.call_later(0.3 + offset * 4.55, report, protocol, level)

    started = scenario.mass.loop.time()
    await scenario.command(scenario.mass.players.cmd_volume_set(player.player_id, 60))
    shown = await _over(scenario, 6, lambda: (player.volume_level, player.state.volume_level))

    assert _since(sent, started) == {protocol.protocol_id: GLIDE_TO_60}
    assert shown == {(60, 60)}
    assert protocol.volume_level == 60
    assert scenario.mass.config.get_protocol_value(protocol.protocol_id, CONF_STORED_VOLUME) == 60


async def test_a_homepod_that_plays_without_us_gets_its_level_at_once(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent
) -> None:
    """The HomePod itself is told the level once, also when the queue it played ran out before."""
    homepod = await _play(scenario, provider, sent, _homepod(None))
    assert isinstance(homepod, AirPlayControlPlayer)
    player = _player_of(homepod)
    _cli(homepod).end("eof")
    await scenario.advance(60)
    device = MagicMock(audio=MagicMock(set_volume=AsyncMock()))
    device.features.in_state.side_effect = lambda _, feature: feature == FeatureName.SetVolume
    homepod._mrp_device = device
    homepod._handle_playing_update(Playing(device_state=DeviceState.Playing, title="Elsewhere"))
    await scenario.settle()
    assert player.playback_state == PlaybackState.PLAYING
    # which says nothing about who plays on it now
    assert player.active_output_protocol == OUTPUT_PROTOCOL_NATIVE

    await scenario.command(scenario.mass.players.cmd_volume_set(player.player_id, 60))
    shown = await _over(scenario, 3, lambda: player.state.volume_level)

    device.audio.set_volume.assert_awaited_once_with(60)
    assert sent == {}
    assert shown == {60}


@pytest.mark.parametrize(
    "record",
    [pytest.param(_service(), id="a receiver"), pytest.param(_homepod(None), id="a HomePod")],
)
async def test_the_setting_is_offered_whether_the_player_plays_or_not(
    scenario: Scenario, provider: AirPlayProvider, record: AsyncServiceInfo
) -> None:
    """The setting does not come and go with the stream of a session."""
    protocol = await _attach(scenario, provider, record)
    player_id = _player_of(protocol).player_id
    offered = []

    for command in (None, scenario.play(player_id), scenario.mass.players.cmd_stop(player_id)):
        if command is not None:
            await command
            await scenario.idle()
        entries = await scenario.mass.config.get_player_config_entries(player_id)
        offered.append([entry.key for entry in entries].count(CONF_SMOOTH_VOLUME))

    assert offered == [1, 1, 1]


async def test_the_start_volume_of_a_session_lands_at_once(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent
) -> None:
    """A session starts at its level, and the repeat of that level takes no glide back."""
    protocol = await _attach(scenario, provider, _service())
    player_id = _player_of(protocol).player_id

    await scenario.play(player_id)
    started = scenario.mass.loop.time()
    assert _since(sent, started) == {PROTOCOL_ID: [(0, FALLBACK_VOLUME)]}
    # the repeat comes 2 seconds after the first one
    await scenario.advance(1.77)
    await scenario.command(scenario.mass.players.cmd_volume_set(player_id, 60))
    await scenario.advance(1)

    glide = [(round(1.77 + offset, 3), level) for offset, level in GLIDE_TO_60]
    levels = _since(sent, started)[PROTOCOL_ID]
    assert levels == [(0, FALLBACK_VOLUME), *glide[:5], (2, glide[4][1]), *glide[5:]]


@pytest.mark.parametrize(
    "record",
    [pytest.param(_service(), id="a receiver"), pytest.param(_homepod(None), id="a HomePod")],
)
async def test_a_mute_and_an_unmute_land_at_once(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent, record: AsyncServiceInfo
) -> None:
    """A mute silences a volume that glides, whose level the unmute goes to."""
    protocol = await _play(scenario, provider, sent, record)
    players, player_id = scenario.mass.players, _player_of(protocol).player_id

    started = scenario.mass.loop.time()
    await scenario.command(players.cmd_volume_set(player_id, 60))
    await scenario.advance(0.12)
    await scenario.command(players.cmd_volume_mute(player_id, True))
    await scenario.advance(1)
    await scenario.command(players.cmd_volume_mute(player_id, False))
    await scenario.advance(1)

    levels = _since(sent, started)[protocol.protocol_id]
    assert levels == [*GLIDE_TO_60[:3], (0.12, 0), (1.12, 60)]


async def test_an_announcement_changes_the_volume_at_once(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent
) -> None:
    """The announcement volume ends a running glide, and the level after it lands at once too."""
    player = _player_of(await _play(scenario, provider, sent, _service()))
    volumes_before: dict[str, int] = {}

    started = scenario.mass.loop.time()
    await scenario.command(scenario.mass.players.cmd_volume_set(player.player_id, 60))
    await scenario.advance(0.12)
    await apply_announcement_volume(scenario.mass, [player], 80, volumes_before)
    await scenario.advance(1)
    await restore_announcement_volume(scenario.mass, volumes_before, logging.getLogger(__name__))
    await scenario.advance(1)

    assert _since(sent, started) == {PROTOCOL_ID: [*GLIDE_TO_60[:3], (0.12, 80), (1.12, 60)]}


async def test_a_group_glides_by_the_setting_of_each_player(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent
) -> None:
    """A member with the setting off jumps, while the leader glides."""
    leader = await _attach(scenario, provider, _service())
    member = await _attach(
        scenario, provider, _service("Speaker M", MEMBER_MAC, "192.168.1.51"), smooth=False
    )
    leader_player, member_player = _player_of(leader), _player_of(member)
    await scenario.mass.players.cmd_set_members(
        leader_player.player_id, player_ids_to_add=[member_player.player_id]
    )
    await scenario.play(leader_player.player_id)
    await scenario.advance(AFTER_START)
    sent.clear()

    started = scenario.mass.loop.time()
    await scenario.command(scenario.mass.players.cmd_group_volume(leader_player.player_id, 60))
    shown = await _over(
        scenario,
        3,
        lambda: (
            leader_player.state.group_volume,
            leader_player.state.volume_level,
            member_player.state.volume_level,
        ),
    )

    assert _since(sent, started) == {
        leader.protocol_id: GLIDE_TO_60,
        member.protocol_id: [(0, 60)],
    }
    assert shown == {(60, 60, 60)}


@pytest.mark.parametrize("follows_protocol", [False, True])
async def test_a_device_with_a_volume_of_its_own_only_glides_over_airplay(
    scenario: Scenario, provider: AirPlayProvider, sent: Sent, follows_protocol: bool
) -> None:
    """The own protocol of a device gets one level, unless its volume follows the AirPlay output."""
    own = (await scenario.add_provider("sonos")).protocol(
        "RINCON_A", "Speaker A", identifiers={IdentifierType.MAC_ADDRESS: DEVICE_ID}
    )
    await scenario.register(own)
    airplay = await _attach(scenario, provider, _service())
    player = _player_of(airplay)
    assert player.own_protocol is own
    settings = {CONF_PREFERRED_OUTPUT_PROTOCOL: airplay.protocol_id}
    if follows_protocol:
        settings[CONF_VOLUME_CONTROL] = PLAYER_CONTROL_PROTOCOL
    await scenario.configure_player(player.player_id, **settings)
    await scenario.play(player.player_id)
    await scenario.advance(AFTER_START)
    assert player.active_output_protocol == airplay.protocol_id
    sent.clear()
    own.commands.clear()

    started = scenario.mass.loop.time()
    await scenario.command(scenario.mass.players.cmd_volume_set(player.player_id, 60))
    await scenario.advance(3)

    assert _since(sent, started) == ({PROTOCOL_ID: GLIDE_TO_60} if follows_protocol else {})
    assert own.commands == ([] if follows_protocol else [("volume_set", 60)])
    assert player.state.volume_level == 60
