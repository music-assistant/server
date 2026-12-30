"""
A player that plays through another player, such as a room behind the player of an amplifier.

The room passes its commands on to the amplifier with the public functions of the player
controller, as a provider does.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature
from music_assistant_models.errors import ResourceBusyError

from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.models.player_protocol import AnnouncementFeature

from .harness import FakeProtocol, Scenario
from .test_commands import _names
from .test_group_power_on import _clips_play_out
from .test_grouping import (
    GROUPING,
    _group,
    _player_id,
    _speakers,
    _state,
    _stop,
    _switch_off,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from music_assistant_models.player import PlayerMedia


class Room:
    """The player Patio, which plays through the player of an amplifier."""

    def __init__(self, scenario: Scenario, protocol: FakeProtocol, amplifier_id: str) -> None:
        """
        Let a protocol pass its playback commands on to the amplifier.

        :param scenario: The scenario the room is in.
        :param protocol: The protocol of the room.
        :param amplifier_id: The id of the player of the amplifier.
        """
        self.scenario = scenario
        self.protocol = protocol
        self.player_id = _player_id(scenario, protocol)
        self.amplifier_id = amplifier_id

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media of the room on the amplifier."""
        await self._pass_on(
            "play_media", self.scenario.mass.players.play_media(self.amplifier_id, media)
        )

    async def play(self) -> None:
        """Let the amplifier play on."""
        await self._pass_on("play", self.scenario.mass.players.cmd_play(self.amplifier_id))

    async def pause(self) -> None:
        """Pause the amplifier."""
        await self._pass_on("pause", self.scenario.mass.players.pause_media(self.amplifier_id))

    async def stop(self) -> None:
        """Stop the amplifier."""
        await self._pass_on("stop", self.scenario.mass.players.stop_media(self.amplifier_id))

    async def _pass_on(self, name: str, command: Coroutine[None, None, None]) -> None:
        """Run a command on the amplifier, and report what the amplifier plays of the room."""
        # the user of the room may have no access to the amplifier
        with system_auth_context():
            await command
        amplifier = _state(self.scenario, self.amplifier_id)
        plays_the_room = amplifier.active_source == self.scenario.mass.player_queues.queue_id_for(
            self.player_id
        )
        self.protocol._apply(
            name,
            playback_state=amplifier.playback_state if plays_the_room else PlaybackState.IDLE,
        )


async def _playing_room(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, *, can_pause: bool = True
) -> tuple[Room, FakeProtocol, FakeProtocol]:
    """
    Play a track in the room, and return the room, its amplifier and the Living speaker.

    :param can_pause: Whether the amplifier can pause.
    """
    _, (amplifier, living) = await _speakers(scenario, "Amplifier", "Living")
    if not can_pause:
        await scenario.report(amplifier, supported_features=set(GROUPING - {PlayerFeature.PAUSE}))
    bluesound = await scenario.add_provider("bluesound")
    protocol = bluesound.protocol("bluesound_patio", "Patio")
    await scenario.register(protocol)
    await scenario.idle()
    room = Room(scenario, protocol, _player_id(scenario, amplifier))
    for command in ("play_media", "play", "pause", "stop"):
        monkeypatch.setattr(protocol, command, getattr(room, command))
    await scenario.play(room.player_id)
    await scenario.idle()
    assert _names(amplifier) == ["play_media"]
    assert _states(room) == (PlaybackState.PLAYING, PlaybackState.PLAYING)
    return room, amplifier, living


async def _announce_to(scenario: Scenario, player_id: str) -> asyncio.Task[None]:
    """Start an announcement to a player."""
    return await scenario.command(
        scenario.mass.players.play_announcement(
            player_id, url="http://clip.invalid/announcement.wav", pre_announce=False
        )
    )


def _announce_in_place(monkeypatch: pytest.MonkeyPatch, speaker: FakeProtocol) -> None:
    """Let a speaker play an announcement of a second over what it plays."""
    features = {AnnouncementFeature.COORDINATES_START, AnnouncementFeature.SUPPORTS_VOLUME}

    async def play_announcement(_announcement: PlayerMedia, _volume: int | None = None) -> None:
        await asyncio.sleep(1)

    monkeypatch.setattr(type(speaker), "announcement_features", features)
    monkeypatch.setattr(speaker, "play_announcement", play_announcement)


def _played(speaker: FakeProtocol) -> list[MediaType]:
    """Return what a speaker was told to play, by type."""
    return [command[1].media_type for command in speaker.commands if command[0] == "play_media"]


def _states(room: Room) -> tuple[PlaybackState, PlaybackState]:
    """Return the playback state of the room and that of its amplifier."""
    return (
        _state(room.scenario, room.player_id).playback_state,
        _state(room.scenario, room.amplifier_id).playback_state,
    )


async def test_a_room_pauses_and_stops_the_amplifier_it_plays_through(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause, a play and a stop of the room each reach the amplifier once."""
    room, amplifier, _ = await _playing_room(scenario, monkeypatch)
    players = scenario.mass.players

    await players.cmd_pause(room.player_id)
    await scenario.advance(2)
    assert _names(amplifier) == ["play_media", "pause"]
    assert _states(room) == (PlaybackState.PAUSED, PlaybackState.PAUSED)

    await players.cmd_play(room.player_id)
    await scenario.advance(2)
    assert _names(amplifier) == ["play_media", "pause", "play"]
    assert _states(room) == (PlaybackState.PLAYING, PlaybackState.PLAYING)

    await players.cmd_stop(room.player_id)
    await scenario.advance(2)
    assert _names(amplifier) == ["play_media", "pause", "play", "stop"]
    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)


async def test_a_pause_of_a_room_stops_an_amplifier_that_can_not_pause(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The amplifier is stopped once, and a play of the room starts its track there again."""
    room, amplifier, _ = await _playing_room(scenario, monkeypatch, can_pause=False)

    await scenario.mass.players.cmd_pause(room.player_id)
    await scenario.advance(2)
    assert _names(amplifier) == ["play_media", "stop"]
    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)

    await scenario.mass.players.cmd_play(room.player_id)
    await scenario.advance(2)
    assert _names(amplifier) == ["play_media", "stop", "play_media"]
    assert _states(room) == (PlaybackState.PLAYING, PlaybackState.PLAYING)


@pytest.mark.parametrize("command", ["pause", "stop"])
async def test_a_room_whose_amplifier_is_switched_off_has_nothing_to_stop(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """A pause or a stop that a provider passes on to a switched-off amplifier is no error."""
    room, amplifier, _ = await _playing_room(scenario, monkeypatch)
    await _stop(scenario, room.player_id)
    plug = await _switch_off(scenario, amplifier)
    amplifier.commands.clear()

    await getattr(room, command)()

    assert (_names(amplifier), plug.commands) == ([], [])


@pytest.mark.parametrize("in_place", [False, True])
async def test_a_pause_of_a_room_is_refused_while_its_amplifier_makes_an_announcement(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, in_place: bool
) -> None:
    """
    The track of the room plays on after the announcement, and its queue is not left paused.

    :param in_place: The amplifier plays the clip over the track; else the track stops for it.
    """
    room, amplifier, _ = await _playing_room(scenario, monkeypatch)
    amplifier.commands.clear()
    if in_place:
        _announce_in_place(monkeypatch, amplifier)
        await scenario.report(
            amplifier, supported_features={*GROUPING, PlayerFeature.PLAY_ANNOUNCEMENT}
        )

    with _clips_play_out(scenario, None, [amplifier]):
        clip = await _announce_to(scenario, room.amplifier_id)
        await scenario.advance(0.5)
        assert not clip.done()
        with pytest.raises(ResourceBusyError, match="makes an announcement"):
            await scenario.mass.players.cmd_pause(room.player_id)
        await scenario.advance(20)
        assert clip.done()
        await clip

    assert _names(amplifier) == ([] if in_place else ["stop", "play_media", "stop", "play_media"])
    assert _states(room) == (PlaybackState.PLAYING, PlaybackState.PLAYING)
    queues = scenario.mass.player_queues
    assert not queues.queue_data(queues.queue_id_for(room.player_id)).halted_by_command
    await _stop(scenario, room.player_id)


@pytest.mark.parametrize("stopped", ["player_id", "amplifier_id"])
@pytest.mark.parametrize("announced", ["player_id", "amplifier_id"])
async def test_a_stop_of_a_room_or_its_amplifier_comes_after_an_announcement_on_either(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, announced: str, stopped: str
) -> None:
    """
    The clip plays to its end, and the track of the room does not play on after the stop.

    :param announced: Which of the two the announcement is for.
    :param stopped: Which of the two is stopped during it.
    """
    room, amplifier, _ = await _playing_room(scenario, monkeypatch)

    with _clips_play_out(scenario, None, [amplifier]):
        clip = await _announce_to(scenario, getattr(room, announced))
        await scenario.advance(0.5)
        stop = await scenario.command(scenario.mass.players.cmd_stop(getattr(room, stopped)))
        await scenario.advance(20)
        assert (clip.done(), stop.done()) == (True, True)
        await asyncio.gather(clip, stop)

    assert _names(amplifier) == ["play_media", "stop", "play_media", "stop", "play_media", "stop"]
    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_stop_of_a_room_comes_after_an_announcement_to_a_group_with_its_amplifier(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, group_type: str
) -> None:
    """The group takes the amplifier for its clip, which the track of the room does not survive."""
    room, amplifier, living = await _playing_room(scenario, monkeypatch)
    group_id = await _group(scenario, group_type, room.amplifier_id, _player_id(scenario, living))

    with _clips_play_out(scenario, group_id, [amplifier, living]):
        clip = await _announce_to(scenario, group_id)
        await scenario.advance(3)
        assert not clip.done()
        stop = await scenario.command(scenario.mass.players.cmd_stop(room.player_id))
        await scenario.advance(30)
        assert (clip.done(), stop.done()) == (True, True)
        await asyncio.gather(clip, stop)

    # the track, the clip and the track again
    assert (len(_played(amplifier)), _names(amplifier)[-1]) == (3, "stop")
    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_stop_of_an_amplifier_comes_after_an_announcement_to_its_group(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, group_type: str
) -> None:
    """
    The announcement and the stop do not wait for each other, and the track does not play on.

    The stop comes while the other member of the group still stops its own track for the clip.
    """
    room, amplifier, living = await _playing_room(scenario, monkeypatch)
    living_id = _player_id(scenario, living)
    await scenario.play(living_id)
    group_id = await _group(scenario, group_type, living_id, room.amplifier_id)
    stopping, stop_living = asyncio.Event(), living.stop

    async def takes_a_second() -> None:
        stopping.set()
        await asyncio.sleep(1)
        await stop_living()

    monkeypatch.setattr(living, "stop", takes_a_second)
    with _clips_play_out(scenario, group_id, [amplifier, living]):
        clip = await _announce_to(scenario, group_id)
        await scenario.advance(0.5)
        assert stopping.is_set()
        stop = await scenario.command(scenario.mass.players.cmd_stop(room.amplifier_id))
        await scenario.advance(30)
        assert (clip.done(), stop.done()) == (True, True)
        await asyncio.gather(clip, stop)

    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)
    assert _state(scenario, living_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, living_id)


async def test_announcements_to_a_room_and_its_amplifier_play_after_each_other(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clip for every player at once plays twice, and the track of the room plays on after it."""
    room, amplifier, _ = await _playing_room(scenario, monkeypatch)
    amplifier.commands.clear()

    with _clips_play_out(scenario, None, [amplifier]):
        clips = [await _announce_to(scenario, x) for x in (room.amplifier_id, room.player_id)]
        await scenario.advance(40)
        assert all(clip.done() for clip in clips)
        await asyncio.gather(*clips)

    assert _played(amplifier) == [
        MediaType.ANNOUNCEMENT,
        MediaType.TRACK,
        MediaType.ANNOUNCEMENT,
        MediaType.TRACK,
    ]
    assert _states(room) == (PlaybackState.PLAYING, PlaybackState.PLAYING)
    await _stop(scenario, room.player_id)


async def test_a_room_and_its_amplifier_can_be_stopped_at_the_same_time(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop of the amplifier, which is one of the room, does not hold up that of the room."""
    room, _, _ = await _playing_room(scenario, monkeypatch)

    async def switch_off_and_stop() -> None:
        # the provider first switches the speakers of the room off
        await asyncio.sleep(0.5)
        await room.stop()

    monkeypatch.setattr(room.protocol, "stop", switch_off_and_stop)
    stops = [
        await scenario.command(scenario.mass.players.cmd_stop(player_id))
        for player_id in (room.player_id, room.amplifier_id)
    ]
    await scenario.advance(2)

    assert all(stop.done() for stop in stops)
    await asyncio.gather(*stops)
    assert _states(room) == (PlaybackState.IDLE, PlaybackState.IDLE)


@pytest.mark.parametrize("group_type", [None, "sync_group", "universal_group"])
@pytest.mark.parametrize("command", ["pause", "stop"])
async def test_a_room_leaves_an_amplifier_that_joined_a_group_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str, group_type: str | None
) -> None:
    """
    A pause or a stop of the room does not reach the group its amplifier plays along with.

    :param group_type: The kind of group player the amplifier joined, None when it follows the
        Living speaker.
    """
    room, amplifier, living = await _playing_room(scenario, monkeypatch)
    living_id = _player_id(scenario, living)
    if group_type is None:
        owner_id = living_id
        await scenario.play(living_id)
        await scenario.mass.players.cmd_set_members(
            living_id, player_ids_to_add=[room.amplifier_id]
        )
    else:
        # the amplifier leads the sync group
        owner_id = await _group(scenario, group_type, room.amplifier_id, living_id)
        await scenario.play(owner_id)
    await scenario.idle()
    amplifier_player = scenario.mass.players.get_player(room.amplifier_id)
    assert amplifier_player is not None
    assert scenario.mass.players.get_playback_owner(amplifier_player).player_id == owner_id
    amplifier.commands.clear()
    living.commands.clear()

    await getattr(scenario.mass.players, f"cmd_{command}")(room.player_id)
    await scenario.advance(2)

    assert _names(room.protocol)[-1] == command
    assert (_names(amplifier), _names(living)) == ([], [])
    assert _state(scenario, owner_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, room.player_id).playback_state == PlaybackState.IDLE
    await _stop(scenario, owner_id)
