"""What a player is worth while its device is unreachable: availability, power on, commands."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from music_assistant_models.enums import IdentifierType, MediaType, PlaybackState
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import DEFAULT_POWER_ON_STARTUP_TIME
from music_assistant.controllers.players.power import EXTERNAL_POWER_OFF_STOP_DELAY
from music_assistant.controllers.streams.announcements import AnnouncementRender

from .harness import (
    MUSIC_PROVIDER,
    TEST_TRACK_URI,
    FakePowerControl,
    FakeProtocol,
    Scenario,
    VisiblePlayer,
)
from .test_group_power_on import _rendered_clip

DEN = {IdentifierType.MAC_ADDRESS: "00:11:22:33:44:55", IdentifierType.IP_ADDRESS: "192.168.1.30"}
BATHROOM = {
    IdentifierType.MAC_ADDRESS: "B8:27:EB:AA:BB:CC",
    IdentifierType.IP_ADDRESS: "192.168.1.31",
}

MEDIA = PlayerMedia(uri="http://ma.local/stream/track.flac")


async def test_player_stays_available_on_its_audio_protocols(scenario: Scenario) -> None:
    """
    A player whose native protocol goes unavailable stays available on its audio protocols.

    It plays through one of them.
    """
    snapcast = await scenario.add_provider("snapcast")
    airplay = await scenario.add_provider("airplay")
    chromecast = await scenario.add_provider("chromecast")
    snapclient = snapcast.protocol("ma_den", "Den", identifiers=DEN)
    den_airplay = airplay.protocol("airplay_den", "Den", role="audio", identifiers=DEN)
    den_cast = chromecast.protocol("cast_den", "Den", role="audio", identifiers=DEN)
    for protocol in (snapclient, den_airplay, den_cast):
        await scenario.register(protocol)
    player_id = scenario.single_player(snapclient, den_airplay, den_cast).player_id

    await scenario.report(snapclient, available=False)
    await scenario.idle()

    assert scenario.players_carrying(snapclient) == [
        VisiblePlayer(
            player_id=player_id,
            name="Den",
            available=True,
            powered=None,
            provider="snapcast",
            outputs=(("airplay", True), ("chromecast", True), ("snapcast", False)),
        )
    ]
    await scenario.mass.players.play_media(player_id, MEDIA)
    await scenario.idle()
    assert ("play_media", MEDIA) in den_airplay.commands + den_cast.commands
    assert snapclient.commands == []


@pytest.mark.parametrize(
    "unusable",
    [{"available": False}, {"needs_setup": True}],
    ids=["unreachable", "needs_setup"],
)
async def test_bridge_alone_does_not_make_its_player_available(
    scenario: Scenario, unusable: dict[str, Any]
) -> None:
    """
    A bridge counts only while the protocol it rides on can play.

    The player of an AirPlay receiver that is unreachable or not yet paired is unavailable,
    and its bridge is no output then, however available the bridge itself reports. Once the
    receiver can play, the player is available and plays through its bridge when preferred.
    """
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    receiver = airplay.protocol("ap_den", "Den", identifiers=DEN, **unusable)
    bridge = sendspin.protocol(
        "sendspin_bridge_den", "Den", role="audio", underlying_protocol_id="ap_den"
    )
    for protocol in (receiver, bridge):
        await scenario.register(protocol)
    await scenario.idle()
    player_id = scenario.single_player(receiver, bridge).player_id

    assert scenario.players_carrying(receiver)[0].available is False
    assert scenario.players_carrying(receiver)[0].outputs == (
        ("airplay", False),
        ("sendspin", False),
    )
    with pytest.raises(PlayerUnavailableError):
        await scenario.mass.players.play_media(player_id, MEDIA)

    await scenario.report(receiver, available=True, needs_setup=False)
    await scenario.idle()

    assert scenario.players_carrying(receiver)[0].available is True
    assert scenario.players_carrying(receiver)[0].outputs == (
        ("airplay", True),
        ("sendspin", True),
    )
    await scenario.configure_player(player_id, preferred_output_protocol="sendspin_bridge_den")
    await scenario.mass.players.play_media(player_id, MEDIA)
    await scenario.idle()
    assert ("play_media", MEDIA) in bridge.commands
    assert ("play_media", MEDIA) not in receiver.commands


async def _switched_off_player(scenario: Scenario) -> tuple[FakeProtocol, FakePowerControl, str]:
    """
    Return a native player's protocol, its power control and its id, with the device gone.

    The power control cuts the power of the player. The user switched it off by hand, after
    which the device dropped off the network. The player is expected to show available and
    powered off.
    """
    squeezelite = await scenario.add_provider("squeezelite")
    pi = squeezelite.protocol("b8:27:eb:aa:bb:cc", "Bathroom", identifiers=BATHROOM)
    await scenario.register(pi)
    player_id = scenario.single_player(pi).player_id
    plug = await scenario.add_power_control("switch.bathroom_plug", "Bathroom plug", powered=True)
    await scenario.configure_player(player_id, power_control=plug.control_id)
    await scenario.configure_player(player_id, power_control_cuts_power=True)
    await scenario.switch(plug, False)
    await scenario.unregister(pi)
    await scenario.advance(EXTERNAL_POWER_OFF_STOP_DELAY)
    await scenario.idle()
    return pi, plug, player_id


async def test_offline_device_is_powered_on_through_its_power_control(scenario: Scenario) -> None:
    """
    A player whose power is cut at its power control is powered on through that control.

    While the control is off the player shows available and powered off; power on switches
    the control and returns once the start-up time of the player is over, and the player
    plays.
    """
    pi, plug, player_id = await _switched_off_player(scenario)

    assert [(p.player_id, p.available, p.powered) for p in scenario.visible_players()] == [
        (player_id, True, False)
    ]

    power_on = await scenario.command(scenario.mass.players.cmd_power(player_id, True))

    assert plug.commands == [True]
    await scenario.register(pi)
    await scenario.advance(DEFAULT_POWER_ON_STARTUP_TIME - 1)
    assert not power_on.done()
    await scenario.advance(2)
    await power_on
    await scenario.mass.players.play_media(player_id, MEDIA)
    await scenario.settle()

    player = scenario.player(player_id)
    assert player is not None
    assert player.powered is True
    assert ("play_media", MEDIA) in pi.commands


async def test_play_on_a_switched_off_player_powers_it_on(scenario: Scenario) -> None:
    """
    Play on a player whose power is cut at its power control is accepted: it powers on.

    The play command switches the control, waits for the start-up time of the player and
    plays, instead of being refused as unavailable.
    """
    pi, plug, player_id = await _switched_off_player(scenario)

    assert [(p.player_id, p.available, p.powered) for p in scenario.visible_players()] == [
        (player_id, True, False)
    ]

    play = await scenario.command(scenario.mass.players.play_media(player_id, MEDIA))

    assert plug.commands == [True]
    await scenario.register(pi)
    await scenario.advance(DEFAULT_POWER_ON_STARTUP_TIME - 1)
    assert not play.done()
    assert pi.commands == []
    await scenario.advance(2)
    await play

    assert ("play_media", MEDIA) in pi.commands


@pytest.mark.parametrize("comes_back", [True, False], ids=["device back", "device stays away"])
async def test_a_live_announcement_switches_a_switched_off_player_on_first(
    scenario: Scenario, comes_back: bool
) -> None:
    """
    A live announcement to a player whose power is cut at its power control powers it on first.

    The spoken clip is announced on the player as a live announcement does. That switches the
    control on and waits for the start-up time of the player, with nothing sent to the device
    meanwhile; then the player plays the clip. A device that is not back by then fails the
    announcement as unreachable.

    :param comes_back: Whether the device is back on the network within its start-up time.
    """
    pi, plug, player_id = await _switched_off_player(scenario)
    if not comes_back:
        scenario.expect_log("could not be reached")

    with patch.object(AnnouncementRender, "_render", new=_rendered_clip):
        clip = await scenario.command(
            scenario.mass.players.play_announcement(
                player_id, url="http://clip.invalid/announcement.wav", pre_announce=False
            )
        )
        assert plug.commands == [True]
        if comes_back:
            await scenario.register(pi)
        await scenario.advance(DEFAULT_POWER_ON_STARTUP_TIME - 1)
        assert not clip.done()
        assert pi.commands == []
        await scenario.advance(2)
        if not comes_back:
            with pytest.raises(PlayerUnavailableError, match="could not be reached"):
                await clip
            return
        assert [command[1].media_type for command in pi.commands if command[0] == "play_media"] == [
            MediaType.ANNOUNCEMENT
        ]
        await scenario.report(pi, playback_state=PlaybackState.IDLE, current_media=None)
        await scenario.advance(5)
        await clip


async def test_a_stop_of_a_queue_whose_player_waits_for_its_device_goes_to_no_device(
    scenario: Scenario,
) -> None:
    """
    A stop of the queue of a player that is being powered on calls the power on off, no more.

    The play that switched the control on waits for the player to start up. The stop of its
    queue ends that wait and does not go on to the player, whose device is not there to take
    a stop.
    """
    _pi, plug, player_id = await _switched_off_player(scenario)
    await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
    await scenario.settle()
    play = await scenario.command(scenario.mass.player_queues.play_media(player_id, TEST_TRACK_URI))
    assert plug.commands == [True]
    assert not play.done()
    players = scenario.mass.players

    with patch.object(players, "_handle_cmd_stop", wraps=players._handle_cmd_stop) as stop_player:
        await scenario.mass.player_queues.stop(player_id)
        await scenario.settle()

    stop_player.assert_not_awaited()
    with pytest.raises(
        PlayerUnavailableError, match="power on of player Bathroom was called off"
    ) as error:
        await play
    # its plug is on: it was stopped, not switched off
    assert error.value.translation_key == "player_stopped_during_startup"
    assert error.value.translation_args == ["Bathroom"]
    assert plug.commands == [True]


async def _detached_player(scenario: Scenario) -> str:
    """Return the id of a native player whose device has gone away, without a power control."""
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol("RINCON_DEN", "Den", identifiers=DEN)
    await scenario.register(speaker)
    player_id = scenario.single_player(speaker).player_id
    await scenario.unregister(speaker)
    await scenario.idle()
    return player_id


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("cmd_play", ()),
        ("cmd_pause", ()),
        ("cmd_stop", ()),
        ("cmd_volume_set", (40,)),
        ("cmd_volume_mute", (True,)),
        ("play_media", (MEDIA,)),
    ],
    ids=["play", "pause", "stop", "volume_set", "volume_mute", "play_media"],
)
async def test_command_to_an_unavailable_player_raises(
    scenario: Scenario, command: str, args: tuple[Any, ...]
) -> None:
    """A command to a listed player whose device is gone fails as unavailable, not silently."""
    player_id = await _detached_player(scenario)

    assert [(p.player_id, p.available) for p in scenario.visible_players()] == [(player_id, False)]
    with pytest.raises(PlayerUnavailableError) as error:
        await getattr(scenario.mass.players, command)(player_id, *args)
    assert error.value.translation_key == "player_not_available"
    assert error.value.translation_args == ["Den"]


async def test_power_on_of_an_unavailable_player_is_accepted(scenario: Scenario) -> None:
    """
    Power on is the one command an unavailable player takes.

    Acceptance (no error) is the rule: without a power control nothing else is observable,
    with one the control brings the device back.
    """
    player_id = await _detached_player(scenario)

    assert [(p.player_id, p.available) for p in scenario.visible_players()] == [(player_id, False)]
    power_on = await scenario.command(scenario.mass.players.cmd_power(player_id, True))
    assert power_on.done()
    assert power_on.exception() is None
