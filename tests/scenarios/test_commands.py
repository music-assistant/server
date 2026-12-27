"""Commands that meet on one player: each waits for its turn, or fails when it does not come."""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import (
    EventType,
    IdentifierType,
    PlaybackState,
    PlayerFeature,
    QueueOption,
)
from music_assistant_models.errors import (
    InvalidCommand,
    MediaNotFoundError,
    PlayerCommandFailed,
    RateLimited,
    ResourceBusyError,
)
from music_assistant_models.media_items import Playlist
from music_assistant_models.player import PlayerMedia, PlayerSource
from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS, DEFAULT_POWER_ON_STARTUP_TIME
from music_assistant.controllers.players.power import EXTERNAL_POWER_OFF_STOP_DELAY
from music_assistant.models.music_provider import MusicProvider
from tests.common import record_lock_waits

from .harness import DEFAULT_FEATURES, MUSIC_PROVIDER, TEST_TRACK_URI, FakeProtocol, Scenario
from .test_grouping import _player_id, _speakers

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent

DEN = {IdentifierType.MAC_ADDRESS: "00:11:22:33:44:55", IdentifierType.IP_ADDRESS: "192.168.1.30"}
KITCHEN = {
    IdentifierType.MAC_ADDRESS: "00:11:22:33:44:66",
    IdentifierType.IP_ADDRESS: "192.168.1.31",
}
BATHROOM = {IdentifierType.MAC_ADDRESS: "B8:27:EB:AA:BB:CC"}
# other tracks of the server's test music provider than the one play() plays
OTHER_TRACK_URI = "test://track/1_1_1"
THIRD_TRACK_URI = "test://track/2_2_2"
FOURTH_TRACK_URI = "test://track/3_3_3"

MEDIA = PlayerMedia(uri="http://ma.local/stream/track.flac")


async def _speaker_with_an_input(scenario: Scenario) -> tuple[FakeProtocol, str]:
    """Return a native speaker with an HDMI input, and the id of its player."""
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol("RINCON_DEN", "Den", identifiers=DEN)
    await scenario.register(speaker)
    await scenario.report(
        speaker,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.SELECT_SOURCE},
        source_list=[PlayerSource(id="hdmi", name="HDMI")],
    )
    await scenario.idle()
    return speaker, scenario.single_player(speaker).player_id


async def _two_speakers(scenario: Scenario) -> tuple[FakeProtocol, str, FakeProtocol, str]:
    """Return the Den and the Kitchen speaker, each with the id of its player."""
    sonos = await scenario.add_provider("sonos")
    den = sonos.protocol("RINCON_DEN", "Den", identifiers=DEN)
    kitchen = sonos.protocol("RINCON_KITCHEN", "Kitchen", identifiers=KITCHEN)
    await scenario.register(den)
    await scenario.register(kitchen)
    await scenario.idle()
    return (
        den,
        scenario.single_player(den).player_id,
        kitchen,
        scenario.single_player(kitchen).player_id,
    )


def _slow(speaker: FakeProtocol, command: str, seconds: float, *, once: bool = False) -> None:
    """
    Let a command of the device take the given time before it does what it does.

    :param once: Only the first time the device gets the command.
    """
    handle = getattr(FakeProtocol, command)
    slowed = False

    async def _slow_command(*args: object, **kwargs: object) -> None:
        nonlocal slowed
        if not (once and slowed):
            slowed = True
            await asyncio.sleep(seconds)
        await handle(speaker, *args, **kwargs)

    setattr(speaker, command, _slow_command)


def _slow_lookups(scenario: Scenario, monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Let the music service take the given time to say how a track of it is streamed."""
    provider = scenario.mass.get_provider(MUSIC_PROVIDER)
    assert isinstance(provider, MusicProvider)
    get_stream_details = provider.get_stream_details

    async def _look_up_slowly(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(seconds)
        return await get_stream_details(*args, **kwargs)

    monkeypatch.setattr(provider, "get_stream_details", _look_up_slowly)


def _plays(scenario: Scenario, player_id: str) -> tuple[PlaybackState, list[str | None]]:
    """Return the playback state of a player and the uris of what its queue holds."""
    state = scenario.player(player_id)
    queue = scenario.queue(player_id)
    assert state is not None
    assert queue is not None
    items = scenario.mass.player_queues.items(player_id)
    return state.playback_state, [
        item.media_item.uri if item.media_item else None for item in items
    ]


def _names(speaker: FakeProtocol) -> list[str]:
    """Return the names of the commands the device received, in order."""
    return [command[0] for command in speaker.commands]


async def test_a_command_waits_for_the_command_that_holds_the_player(
    scenario: Scenario,
) -> None:
    """
    A command sent while another one still works on the player reaches the device after it.

    The play takes 40 s at the device; the input switch sent right behind it must not reach
    the device while the play is still under way, where the play would switch it back.
    """
    speaker, player_id = await _speaker_with_an_input(scenario)

    async def _slow_play_media(media: PlayerMedia) -> None:
        await asyncio.sleep(40)
        await FakeProtocol.play_media(speaker, media)

    speaker.play_media = _slow_play_media  # type: ignore[method-assign]
    play = await scenario.command(scenario.mass.players.play_media(player_id, MEDIA))
    switch = await scenario.command(scenario.mass.players.select_source(player_id, "hdmi"))

    await scenario.advance(39)
    assert "select_source" not in _names(speaker)
    assert not switch.done()

    await scenario.advance(1)
    await play
    await switch

    commands = _names(speaker)
    assert commands.index("play_media") < commands.index("select_source")


async def test_a_command_behind_a_command_that_never_returns_fails_as_busy(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A command that waits 120 s for a player that stays busy fails, and is not sent.

    The error tells the user the player is still busy, the log names what the command that
    holds the player waits for, and the player takes commands again once that one returns.
    """
    speaker, player_id = await _speaker_with_an_input(scenario)
    answered = asyncio.Event()

    async def _play_media_that_never_returns(media: PlayerMedia) -> None:
        await answered.wait()
        await FakeProtocol.play_media(speaker, media)

    speaker.play_media = _play_media_that_never_returns  # type: ignore[method-assign]
    scenario.expect_log("Gave up waiting 120s for the playback lock of player Den")
    play = await scenario.command(scenario.mass.players.play_media(player_id, MEDIA))
    switch = await scenario.command(scenario.mass.players.select_source(player_id, "hdmi"))

    with caplog.at_level(logging.WARNING, logger="music_assistant"):
        await scenario.advance(119)
        assert not switch.done()
        await scenario.advance(1)
        with pytest.raises(ResourceBusyError) as busy:
            await switch

    assert busy.value.translation_key == "player_busy"
    assert busy.value.translation_owner == "core.players"
    assert busy.value.translation_args == ["Den"]
    assert "select_source" not in _names(speaker)
    assert "_play_media_that_never_returns" in caplog.text

    answered.set()
    await scenario.settle()
    await play
    await scenario.mass.players.select_source(player_id, "hdmi")
    await scenario.settle()

    assert _names(speaker)[-1] == "select_source"


async def test_a_stop_sent_to_the_target_of_a_transfer_stops_what_the_transfer_started(
    scenario: Scenario,
) -> None:
    """
    A stop on the player a queue is moving to waits for the move, and then stops the player.

    The source takes 40 s to stop. A stop sent to the target meanwhile must not return before
    the move is done, after which the move would start the target anyway.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    _slow(den, "stop", 40)
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id)
    )

    await scenario.advance(10)
    stop = await scenario.command(scenario.mass.player_queues.stop(kitchen_id))
    assert not stop.done()

    await scenario.advance(30)
    await transfer
    await stop
    await scenario.idle()

    assert _names(kitchen)[-1] == "stop"
    assert _plays(scenario, kitchen_id)[0] == PlaybackState.IDLE
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])


async def test_a_resume_that_is_still_starting_is_done_before_a_transfer_moves_its_queue(
    scenario: Scenario,
) -> None:
    """
    A transfer of a queue that is still starting moves it once it plays: one player plays.

    The resume of Den takes 40 s at the device. A transfer to Kitchen sent meanwhile waits for
    it, then stops Den and starts Kitchen; it must not leave Den playing an empty queue.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    await scenario.mass.player_queues.stop(den_id)
    await scenario.idle()
    _slow(den, "play_media", 40)
    resume = await scenario.command(scenario.mass.player_queues.resume(den_id))
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id, auto_play=True)
    )

    await scenario.advance(10)
    assert not transfer.done()
    assert "play_media" not in _names(kitchen)
    assert _plays(scenario, den_id)[1] == [TEST_TRACK_URI]
    await scenario.advance(30)
    await resume
    await transfer
    await scenario.idle()

    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert _names(den)[-1] == "stop"


async def test_a_play_on_the_target_that_is_still_starting_is_done_before_a_transfer_replaces_it(
    scenario: Scenario,
) -> None:
    """
    A transfer to a player that is still starting a play waits for it before it moves the queue.

    The play takes 40 s at Kitchen. The queue of Den, moved there meanwhile, must not replace the
    queue the play is still starting.
    """
    _den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    _slow(kitchen, "play_media", 40)
    play = await scenario.command(
        scenario.mass.player_queues.play_media(kitchen_id, OTHER_TRACK_URI)
    )
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id)
    )

    await scenario.advance(10)
    assert _plays(scenario, kitchen_id)[1] == [OTHER_TRACK_URI]
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])

    await scenario.advance(30)
    await play
    await scenario.advance(40)
    await transfer
    await scenario.idle()

    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])


async def test_a_play_on_the_source_waits_until_the_target_of_a_transfer_plays(
    scenario: Scenario,
) -> None:
    """
    A play on the player a queue moves away from waits until the player it moves to plays.

    Kitchen takes 40 s to start the moved queue. A play on Den sent meanwhile, after Den has
    stopped and its queue is empty, still waits for the move to end, and then plays on Den.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    _slow(_kitchen, "play_media", 40)
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id)
    )

    await scenario.advance(10)
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    play = await scenario.command(scenario.mass.player_queues.play_media(den_id, OTHER_TRACK_URI))
    assert not play.done()

    await scenario.advance(30)
    await transfer
    await play
    await scenario.idle()

    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [OTHER_TRACK_URI])


async def test_a_transfer_to_a_player_that_stays_busy_fails_and_leaves_both_as_they_were(
    scenario: Scenario,
) -> None:
    """
    A transfer to a player busy with a play that never returns fails as busy after 120 s.

    Nothing has moved by then: the source still plays its queue, the target still holds the
    queue of its play.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    answered = asyncio.Event()

    async def _play_media_that_never_returns(media: PlayerMedia) -> None:
        await answered.wait()
        await FakeProtocol.play_media(kitchen, media)

    kitchen.play_media = _play_media_that_never_returns  # type: ignore[method-assign]
    scenario.expect_log("Gave up waiting 120s for the playback lock of player Kitchen")
    play = await scenario.command(
        scenario.mass.player_queues.play_media(kitchen_id, OTHER_TRACK_URI)
    )
    den_commands = len(den.commands)
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id)
    )

    await scenario.advance(120)
    with pytest.raises(ResourceBusyError) as busy:
        await transfer

    assert busy.value.translation_args == ["Kitchen"]
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert len(den.commands) == den_commands
    assert _plays(scenario, kitchen_id)[1] == [OTHER_TRACK_URI]

    answered.set()
    await scenario.settle()
    await play


async def test_a_transfer_to_a_switched_off_player_holds_neither_player_while_it_powers_on(
    scenario: Scenario,
) -> None:
    """
    A queue moved to a player switched off at its plug switches the plug on first, holding nothing.

    The player takes its time to start up. A seek on the source meanwhile runs at once, and
    once the player has started up the queue moves there and plays.
    """
    _den, den_id, _kitchen, _kitchen_id = await _two_speakers(scenario)
    squeezelite = await scenario.add_provider("squeezelite")
    pi = squeezelite.protocol("b8:27:eb:aa:bb:cc", "Bathroom", identifiers=BATHROOM)
    await scenario.register(pi)
    bathroom_id = scenario.single_player(pi).player_id
    plug = await scenario.add_power_control("switch.bathroom_plug", "Bathroom plug", powered=True)
    await scenario.configure_player(bathroom_id, power_control=plug.control_id)
    await scenario.configure_player(bathroom_id, power_control_cuts_power=True)
    await scenario.switch(plug, False)
    await scenario.unregister(pi)
    await scenario.advance(EXTERNAL_POWER_OFF_STOP_DELAY)
    await scenario.idle()
    await scenario.play(den_id)
    transfer = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, bathroom_id)
    )
    assert plug.commands == [True]
    assert not transfer.done()
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])

    waits = record_lock_waits(scenario.mass.players)
    seek = await scenario.command(scenario.mass.player_queues.seek(den_id, 10))

    assert seek.done()
    await seek
    assert waits == []
    await scenario.register(pi)
    await scenario.advance(DEFAULT_POWER_ON_STARTUP_TIME - 1)
    assert not transfer.done()
    assert pi.commands == []
    await scenario.advance(2)
    await transfer
    await scenario.idle()

    assert _plays(scenario, bathroom_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])


# what a client sees of a player: its playback, the uris its queue holds, the uri of what it
# plays, the name of the player it is synced to and of the group holding it
type _Seen = tuple[PlaybackState, list[str | None], str | None, str | None, str | None]


def _seen(scenario: Scenario, names: dict[str, str]) -> dict[str, _Seen]:
    """
    Return what a client sees of each player, by name.

    :param names: The name of each player, by its id.
    """
    seen: dict[str, _Seen] = {}
    for player_id, name in names.items():
        state = scenario.player(player_id)
        assert state is not None
        media = state.current_media.uri if state.current_media else None
        synced_to = names.get(state.synced_to) if state.synced_to else None
        group = names.get(state.active_group) if state.active_group else None
        seen[name] = (state.playback_state, _plays(scenario, player_id)[1], media, synced_to, group)
    return seen


def _rendered(*speakers: FakeProtocol) -> dict[str, tuple[PlaybackState, str | None]]:
    """Return what each device renders, by its name."""
    return {
        speaker.name or speaker.protocol_id: (
            speaker.playback_state,
            speaker.current_media.uri if speaker.current_media else None,
        )
        for speaker in speakers
    }


IDLE: _Seen = (PlaybackState.IDLE, [], None, None, None)
PLAYS_MOVED: _Seen = (PlaybackState.PLAYING, [TEST_TRACK_URI], TEST_TRACK_URI, None, None)


@pytest.mark.parametrize("operation", ["transfer", "hand-over"])
async def test_a_transfer_whose_target_joins_another_group_meanwhile_still_completes(
    scenario: Scenario, operation: str
) -> None:
    """
    A player a queue moves to that joins another group meanwhile plays the queue once moved.

    Den takes 40 s to stop. Kitchen, the player the queue of Den moves to (by a transfer, or as
    Den's group member when Den leaves its group), joins Office's group meanwhile. Both commands
    succeed: Kitchen leaves Office's group again and plays the moved queue, Den is idle with an
    empty queue, and Office is idle.
    """
    _sonos, (den, kitchen, office) = await _speakers(scenario, "Den", "Kitchen", "Office")
    den_id, kitchen_id, office_id = (_player_id(scenario, p) for p in (den, kitchen, office))
    players = scenario.mass.players
    if operation == "hand-over":
        await players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
        await scenario.idle()
    await scenario.play(den_id)
    _slow(den, "stop", 40)
    move = await scenario.command(
        scenario.mass.player_queues.transfer_queue(den_id, kitchen_id)
        if operation == "transfer"
        else players.cmd_ungroup(den_id)
    )

    await scenario.advance(10)
    join = await scenario.command(
        players.cmd_set_members(office_id, player_ids_to_add=[kitchen_id])
    )
    await scenario.advance(50)
    await move
    await join
    await scenario.idle()

    names = {den_id: "Den", kitchen_id: "Kitchen", office_id: "Office"}
    assert _seen(scenario, names) == {"Den": IDLE, "Kitchen": PLAYS_MOVED, "Office": IDLE}
    assert _rendered(den, kitchen, office) == {
        "Den": (PlaybackState.IDLE, None),
        "Kitchen": (PlaybackState.PLAYING, TEST_TRACK_URI),
        "Office": (PlaybackState.IDLE, None),
    }


_GROUP_PLAYS_OTHER: dict[str, _Seen] = {
    "Office": (PlaybackState.PLAYING, [], OTHER_TRACK_URI, None, "Downstairs"),
    "Downstairs": (PlaybackState.PLAYING, [OTHER_TRACK_URI], OTHER_TRACK_URI, None, None),
}
_SYNC_GROUP_RENDERS: dict[str, tuple[PlaybackState, str | None]] = {
    "Den": (PlaybackState.IDLE, None),
    "Kitchen": (PlaybackState.PLAYING, TEST_TRACK_URI),
    "Office": (PlaybackState.PLAYING, OTHER_TRACK_URI),
}
_ONLY_KITCHEN_RENDERS: dict[str, tuple[PlaybackState, str | None]] = {
    "Den": (PlaybackState.IDLE, None),
    "Kitchen": (PlaybackState.PLAYING, TEST_TRACK_URI),
    "Office": (PlaybackState.IDLE, None),
}
_UNIVERSAL_GROUP_END: tuple[dict[str, _Seen], dict[str, tuple[PlaybackState, str | None]]] = (
    {"Den": IDLE, "Kitchen": PLAYS_MOVED, "Office": IDLE, "Downstairs": IDLE},
    _ONLY_KITCHEN_RENDERS,
)
# what the players show and the devices render at the end, by group type and order
CAPTURED_END = {
    ("sync_group", "transfer first"): (
        {"Den": IDLE, "Kitchen": PLAYS_MOVED, **_GROUP_PLAYS_OTHER},
        _SYNC_GROUP_RENDERS,
    ),
    ("sync_group", "capture first"): (
        {
            "Den": IDLE,
            "Kitchen": (
                PlaybackState.PLAYING,
                [TEST_TRACK_URI],
                OTHER_TRACK_URI,
                "Office",
                "Downstairs",
            ),
            **_GROUP_PLAYS_OTHER,
        },
        _SYNC_GROUP_RENDERS,
    ),
    ("universal_group", "transfer first"): _UNIVERSAL_GROUP_END,
    ("universal_group", "capture first"): _UNIVERSAL_GROUP_END,
}


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
@pytest.mark.parametrize("order", ["transfer first", "capture first"])
async def test_a_transfer_whose_target_a_group_takes_meanwhile_still_completes(
    scenario: Scenario, group_type: str, order: str
) -> None:
    """
    A player a queue moves to that a group takes meanwhile plays the moved queue.

    The queue of Den moves to Kitchen while Downstairs, a group of Office and Kitchen, takes
    Kitchen: a sync group that starts to play another track, or a universal group that powers
    on. Either comes while Den takes 40 s to stop, or first, with Office taking 40 s to do its
    part. Both commands succeed, Den is idle with an empty queue and Kitchen holds the moved
    queue and plays it:
    - the sync group plays the other track on Office; Kitchen has left it when the queue moved
      first, and is still listed in it, at the other track, when the group came first;
    - the universal group, which plays nothing, is idle with Office.
    """
    _sonos, (den, kitchen, office) = await _speakers(scenario, "Den", "Kitchen", "Office")
    den_id, kitchen_id, office_id = (_player_id(scenario, p) for p in (den, kitchen, office))
    players = scenario.mass.players
    queues = scenario.mass.player_queues
    if group_type == "universal_group":
        await scenario.mass.config._create_provider_instance(group_type, {})
    group = await players.create_group_player(
        group_type, "Downstairs", [office_id, kitchen_id], dynamic=True
    )
    group_id = group.player_id
    await scenario.idle()
    await scenario.play(den_id)
    if group_type == "universal_group":
        await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
        if order == "capture first":
            await scenario.report(office, powered=False)

    async def _capture() -> None:
        if group_type == "sync_group":
            await queues.play_media(group_id, OTHER_TRACK_URI)
        else:
            await players.cmd_power(group_id, True)

    if order == "transfer first":
        _slow(den, "stop", 40, once=True)
        transfer = await scenario.command(queues.transfer_queue(den_id, kitchen_id))
        await scenario.advance(10)
        capture = await scenario.command(_capture())
    else:
        _slow(office, "set_members" if group_type == "sync_group" else "power", 40, once=True)
        capture = await scenario.command(_capture())
        await scenario.advance(10)
        transfer = await scenario.command(queues.transfer_queue(den_id, kitchen_id))
    await scenario.advance(100)
    await transfer
    await capture
    await scenario.idle()

    names = {den_id: "Den", kitchen_id: "Kitchen", office_id: "Office", group_id: "Downstairs"}
    seen, rendered = CAPTURED_END[group_type, order]
    assert _seen(scenario, names) == seen
    assert _rendered(den, kitchen, office) == rendered
    stop = await scenario.command(players.cmd_stop(group_id))
    await scenario.advance(20)
    await stop
    await scenario.idle()


@pytest.mark.parametrize("step", ["regroup", "resume"])
async def test_a_hand_over_whose_new_leader_joins_another_group_meanwhile_completes(
    scenario: Scenario, step: str
) -> None:
    """
    A new leader that joins another group while the hand-over regroups or resumes it.

    Den leads Kitchen and Office and plays its own queue. Den leaves its group: its queue moves
    to Kitchen, the new leader, which takes 40 s to regroup Office, or to start the queue.
    Meanwhile Kitchen joins Patio's group. Both commands succeed and Den is idle with an empty
    queue:
    - during the regroup, Kitchen leaves Patio's group again, leads Office and plays the moved
      queue, and Patio is idle;
    - during the start, Kitchen's device plays the moved queue while Kitchen is listed in
      Patio's group, idle, with Office still following Kitchen.
    """
    _sonos, (den, kitchen, office, patio) = await _speakers(
        scenario, "Den", "Kitchen", "Office", "Patio"
    )
    ids = [_player_id(scenario, p) for p in (den, kitchen, office, patio)]
    den_id, kitchen_id, office_id, patio_id = ids
    players = scenario.mass.players
    await players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id, office_id])
    await scenario.idle()
    await scenario.play(den_id)
    _slow(kitchen, "set_members" if step == "regroup" else "play_media", 40, once=True)
    hand_over = await scenario.command(players.cmd_ungroup(den_id))

    await scenario.advance(10)
    assert not hand_over.done()
    await players.cmd_set_members(patio_id, player_ids_to_add=[kitchen_id])
    await scenario.report(kitchen)
    await scenario.advance(200)
    await hand_over
    await scenario.idle()

    names = dict(zip(ids, ("Den", "Kitchen", "Office", "Patio"), strict=True))
    if step == "regroup":
        assert _seen(scenario, names) == {
            "Den": IDLE,
            "Kitchen": PLAYS_MOVED,
            "Office": (PlaybackState.PLAYING, [], TEST_TRACK_URI, "Kitchen", None),
            "Patio": IDLE,
        }
    else:
        assert _seen(scenario, names) == {
            "Den": IDLE,
            "Kitchen": (PlaybackState.IDLE, [TEST_TRACK_URI], None, "Patio", None),
            "Office": (PlaybackState.IDLE, [], None, "Kitchen", None),
            "Patio": IDLE,
        }
    assert _rendered(den, kitchen, office, patio) == {
        "Den": (PlaybackState.IDLE, None),
        "Kitchen": (PlaybackState.PLAYING, TEST_TRACK_URI),
        "Office": (PlaybackState.IDLE, None),
        "Patio": (PlaybackState.IDLE, None),
    }


def _never_resolving(scenario: Scenario, uri: str) -> None:
    """
    Let the lookup of what a play request plays never return for one track.

    :param uri: The uri of the track whose lookup hangs.
    """
    resolver = scenario.mass.player_queues._media_resolver
    resolve = resolver._resolve_media_items

    async def _resolve(media_item: Any, *args: Any, **kwargs: Any) -> Any:
        if media_item.uri == uri:
            await asyncio.Event().wait()
        return await resolve(media_item, *args, **kwargs)

    resolver._resolve_media_items = _resolve  # type: ignore[method-assign]


async def test_a_play_request_that_is_given_up_frees_the_player_and_its_leader(
    scenario: Scenario,
) -> None:
    """
    A play request whose lookup takes longer than a minute fails, and changes nothing.

    Kitchen is grouped to Den, which plays. A play on Kitchen holds Kitchen and Den while it
    looks up what to play, so a stop of Den sent behind it waits. After 60 s the play fails:
    Kitchen is still in the group of Den with an empty queue, neither queue shows an action in
    progress, and the stop reaches Den at once.
    """
    _, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()
    await scenario.play(den_id)
    _never_resolving(scenario, OTHER_TRACK_URI)

    play = await scenario.command(
        scenario.mass.player_queues.play_media(kitchen_id, OTHER_TRACK_URI, QueueOption.REPLACE)
    )
    stop = await scenario.command(scenario.mass.player_queues.stop(den_id))
    await scenario.advance(59)
    assert not play.done()
    assert not stop.done()
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])

    await scenario.advance(1)
    assert play.done()
    with pytest.raises(PlayerCommandFailed) as given_up:
        await play
    assert stop.done()
    await stop
    await scenario.idle()

    assert given_up.value.translation_key == "play_request_timeout"
    assert given_up.value.translation_owner == "core.player_queues"
    kitchen_state = scenario.player(kitchen_id)
    assert kitchen_state is not None
    assert kitchen_state.synced_to == den_id
    assert _plays(scenario, kitchen_id) == (PlaybackState.IDLE, [])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [TEST_TRACK_URI])
    for player_id in (den_id, kitchen_id):
        queue = scenario.queue(player_id)
        assert queue is not None
        assert not queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS)


async def test_a_play_request_that_waits_longer_than_a_minute_for_its_turn_still_plays(
    scenario: Scenario,
) -> None:
    """
    The minute a play request has to look up what to play does not run while it waits.

    A play takes 90 s at the Den speaker. A play of another track sent right behind it waits
    for it all that time, then looks its track up and plays it.
    """
    den, den_id, _kitchen, _kitchen_id = await _two_speakers(scenario)
    await scenario.play(den_id)
    _slow(den, "play_media", 90, once=True)
    queues = scenario.mass.player_queues
    first = await scenario.command(queues.play_media(den_id, TEST_TRACK_URI, QueueOption.REPLACE))
    second = await scenario.command(queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.REPLACE))

    await scenario.advance(89)
    assert not first.done()
    assert not second.done()

    await scenario.advance(1)
    assert first.done()
    assert second.done()
    await first
    await second
    await scenario.idle()

    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [OTHER_TRACK_URI])


def _asked_to_wait(scenario: Scenario) -> list[str]:
    """
    Let the music service refuse to say how its tracks are streamed: it asked to wait an hour.

    Returns the list that collects the ids of the tracks it was asked about.
    """
    requested: list[str] = []

    async def _get_stream_details(item_id: str, *_args: Any, **_kwargs: Any) -> Any:
        requested.append(item_id)
        msg = "The music service asked to wait another 3600 seconds"
        raise RateLimited(msg, backoff_time=3600)

    provider = scenario.mass.get_provider(MUSIC_PROVIDER)
    assert isinstance(provider, MusicProvider)
    provider.get_stream_details = _get_stream_details  # type: ignore[method-assign]
    return requested


async def test_a_play_that_its_music_service_refuses_frees_the_player_and_its_leader(
    scenario: Scenario,
) -> None:
    """
    A play of a track whose music service asked to wait fails at once, and skips nothing.

    Kitchen is grouped to Den, which plays. A play of two tracks on Kitchen holds Kitchen and
    Den while it starts the first one, which the music service refuses. The play fails with
    that refusal and the second track is not tried. Commands sent right behind it wait for
    neither player: a second start of the first track is refused the same way, as the track
    stayed playable, and a stop reaches Den. Kitchen is still in the group of Den with both
    tracks in its queue, and neither queue shows an action in progress.
    """
    _, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()
    await scenario.play(den_id)
    requested = _asked_to_wait(scenario)
    scenario.expect_log("The music service asked to wait")
    queues = scenario.mass.player_queues

    play = await scenario.command(
        queues.play_media(kitchen_id, [OTHER_TRACK_URI, THIRD_TRACK_URI], QueueOption.REPLACE)
    )
    assert play.done()
    with pytest.raises(RateLimited):
        await play
    assert requested == ["1_1_1"]
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])

    waits = record_lock_waits(scenario.mass.players)
    again = await scenario.command(queues.play_index(kitchen_id, 0))
    assert again.done()
    with pytest.raises(RateLimited):
        await again
    stop = await scenario.command(queues.stop(den_id))
    assert stop.done()
    await stop
    await scenario.idle()

    assert waits == []
    assert requested == ["1_1_1", "1_1_1"]
    assert "play_media" not in _names(kitchen)
    kitchen_state = scenario.player(kitchen_id)
    assert kitchen_state is not None
    assert kitchen_state.synced_to == den_id
    assert _plays(scenario, kitchen_id) == (
        PlaybackState.IDLE,
        [OTHER_TRACK_URI, THIRD_TRACK_URI],
    )
    assert all(item.available for item in queues.items(kitchen_id))
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [TEST_TRACK_URI])
    for player_id in (den_id, kitchen_id):
        queue = scenario.queue(player_id)
        assert queue is not None
        assert not queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS)


@pytest.mark.parametrize(
    ("option", "enqueued"),
    [
        (QueueOption.ADD, "track"),
        (QueueOption.NEXT, "track"),
        (QueueOption.REPLACE_NEXT, "track"),
        (QueueOption.ADD, "mix"),
    ],
)
async def test_a_next_moves_on_when_media_is_enqueued_right_behind_it(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, option: QueueOption, enqueued: str
) -> None:
    """
    Two quick Nexts, each with media enqueued right behind it, move the queue two tracks on.

    The queue shows each next track at once and never the one that still plays, and the
    speaker ends up on the last one.

    :param option: How the media is enqueued.
    :param enqueued: What is enqueued: a track, or a mix, which makes the queue a dynamic one.
    """
    sonos = await scenario.add_provider("sonos")
    den = sonos.protocol(
        "RINCON_DEN",
        "Den",
        identifiers=DEN,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.ENQUEUE},
    )
    await scenario.register(den)
    await scenario.idle()
    den_id = scenario.single_player(den).player_id
    await scenario.play(den_id)
    queues = scenario.mass.player_queues
    await queues.play_media(den_id, [OTHER_TRACK_URI, THIRD_TRACK_URI], QueueOption.ADD)
    await scenario.idle()
    media: str | Playlist = FOURTH_TRACK_URI
    if enqueued == "mix":
        media = Playlist(
            item_id="mix", provider="test", name="Mix", is_dynamic=True, provider_mappings=set()
        )
        track = await scenario.mass.music.get_item_by_uri(FOURTH_TRACK_URI)
        monkeypatch.setattr(
            queues._media_resolver, "get_dynamic_source_tracks", AsyncMock(return_value=[track])
        )
    queue = scenario.queue(den_id)
    assert queue is not None
    den.commands.clear()
    shown: list[int] = []
    scenario.mass.subscribe(
        lambda event: shown.append(event.data.current_index),
        EventType.QUEUE_UPDATED,
        queue.queue_id,
    )

    for _ in range(2):
        await queues.next(den_id)
        await scenario.advance(0.3)
        await queues.play_media(den_id, media, option)
        await scenario.advance(0.3)
    await scenario.advance(2)

    assert [index for index, _ in itertools.groupby(shown)] == [1, 2]
    assert _names(den).count("play_media") == 2
    assert queue.state == PlaybackState.PLAYING
    assert queue.current_index == 2


async def _four_tracks(scenario: Scenario) -> tuple[FakeProtocol, str, list[int]]:
    """
    Play the first of four tracks on the Den speaker.

    :return: The speaker, the id of its player, and the index of each track its queue shows from
        here on, in order.
    """
    sonos = await scenario.add_provider("sonos")
    den = sonos.protocol("RINCON_DEN", "Den", identifiers=DEN)
    await scenario.register(den)
    await scenario.idle()
    den_id = scenario.single_player(den).player_id
    # the speakers of a scenario take no next track, which the queue logs when it hands one over
    scenario.expect_log("does not support enqueueing")
    await scenario.play(den_id)
    await scenario.mass.player_queues.play_media(
        den_id, [OTHER_TRACK_URI, THIRD_TRACK_URI, FOURTH_TRACK_URI], QueueOption.ADD
    )
    await scenario.idle()
    queue = scenario.queue(den_id)
    assert queue is not None
    shown: list[int] = []

    def _on_update(event: MassEvent) -> None:
        if [event.data.current_index] != shown[-1:]:
            shown.append(event.data.current_index)

    scenario.mass.subscribe(_on_update, EventType.QUEUE_UPDATED, queue.queue_id)
    den.commands.clear()
    return den, den_id, shown


def _started(scenario: Scenario, speaker: FakeProtocol, player_id: str) -> list[int | None]:
    """Return the index of each track of its queue the speaker started, in order."""
    queues = scenario.mass.player_queues
    return [
        queues.index_by_id(queues.queue_id_for(player_id), command[1].queue_item_id)
        for command in speaker.commands
        if command[0] == "play_media"
    ]


@pytest.mark.parametrize(("command", "index"), [("next", 2), ("previous", 1)])
async def test_a_next_or_a_previous_plays_its_track_at_once(
    scenario: Scenario, command: str, index: int
) -> None:
    """
    A Next plays its track without a wait, and so does a Next or a Previous 6 s after it.

    :param command: What the user presses after 6 s; a Previous starts the track over by then.
    :param index: The index of the track it plays.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players = scenario.mass.players

    await players.cmd_next_track(den_id)
    await scenario.settle()
    assert _started(scenario, den, den_id) == [1]

    await scenario.advance(6)
    await (players.cmd_next_track if command == "next" else players.cmd_previous_track)(den_id)
    await scenario.settle()
    assert _started(scenario, den, den_id) == [1, index]


@pytest.mark.parametrize("pause_between", [0.3, 4])
async def test_a_next_soon_after_another_one_waits_a_second_for_a_further_one(
    scenario: Scenario, pause_between: float
) -> None:
    """
    A Next that follows another one within 5 s shows its track at once and plays it a second later.

    :param pause_between: The seconds between the two.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players = scenario.mass.players
    await players.cmd_next_track(den_id)
    await scenario.advance(pause_between)

    await players.cmd_next_track(den_id)
    await scenario.advance(0.9)
    assert shown == [1, 2]
    assert _started(scenario, den, den_id) == [1]

    await scenario.advance(0.2)
    assert shown == [1, 2]
    assert _started(scenario, den, den_id) == [1, 2]


async def test_quick_nexts_break_off_a_start_that_takes_long(scenario: Scenario) -> None:
    """
    Quick Nexts do not wait for the track a speaker is still starting.

    Den takes 3 s to start a track. Each of three quick Nexts shows its track at once, and Den
    gives up the start of the first one: it starts the last one a second after the last press.
    """
    den, den_id, shown = await _four_tracks(scenario)
    _slow(den, "play_media", 3)

    for index in (1, 2, 3):
        press = await scenario.command(scenario.mass.players.cmd_next_track(den_id))
        assert press.done()
        assert shown == [1, 2, 3][:index]
        await scenario.advance(0.4)
    await scenario.advance(3.5)
    assert _started(scenario, den, den_id) == []
    await scenario.advance(0.2)

    assert _started(scenario, den, den_id) == [3]
    assert shown == [1, 2, 3]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


async def test_quick_nexts_on_a_speaker_that_fades_out_play_the_track_they_end_on(
    scenario: Scenario,
) -> None:
    """
    Quick Nexts on a speaker that fades the music out first play the track they end on.

    Den fades out for 0.3 s before it starts another track, and a Next that is broken off
    meanwhile still has its fade play to the end, as a Sendspin player does. The second of three
    quick Nexts breaks the first one off in its fade, and Den starts the last track once its own
    fade played, a second after the last press.
    """
    den, den_id, shown = await _four_tracks(scenario)
    play_media = FakeProtocol.play_media

    async def _fade_out_then_play(media: PlayerMedia) -> None:
        await asyncio.shield(asyncio.sleep(0.3))
        await play_media(den, media)

    den.play_media = _fade_out_then_play  # type: ignore[method-assign]

    for index in (1, 2, 3):
        press = await scenario.command(scenario.mass.players.cmd_next_track(den_id))
        assert press.done()
        assert shown == [1, 2, 3][:index]
        await scenario.advance(0.2)
    await scenario.advance(1.0)
    assert _started(scenario, den, den_id) == []
    await scenario.advance(0.2)

    assert _started(scenario, den, den_id) == [3]
    assert shown == [1, 2, 3]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


@pytest.mark.parametrize("halt", ["pause", "stop"])
@pytest.mark.parametrize("presses", [1, 2])
async def test_a_pause_or_a_stop_reaches_a_stopped_speaker_that_starts_a_next(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, presses: int, halt: str
) -> None:
    """
    A pause or a stop halts a speaker that got the track of a Next but does not report it yet.

    Den is stopped. It takes the track of a Next at once and reports that it plays 2 s later. The
    queue stays on the track of the last Next, also when Den got only the one before it.

    :param presses: How many times the user presses Next, in quick succession.
    :param halt: Whether Den is paused or stopped meanwhile.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players = scenario.mass.players
    await players.cmd_stop(den_id)
    den.commands.clear()

    async def _report_late(media: PlayerMedia) -> None:
        den.commands.append(("play_media", media))

    monkeypatch.setattr(den, "play_media", _report_late)
    for _ in range(presses):
        await players.cmd_next_track(den_id)
        await scenario.advance(0.5)
    halted = await scenario.command(
        players.cmd_pause(den_id) if halt == "pause" else players.cmd_stop(den_id)
    )
    await scenario.advance(2 - 0.5 * presses)
    await scenario.report(
        den, playback_state=PlaybackState.PLAYING, current_media=den.commands[0][1]
    )
    await scenario.advance(5)

    assert halted.done()
    assert _names(den) == ["play_media", "stop"]
    assert _plays(scenario, den_id)[0] == (
        PlaybackState.PAUSED if halt == "pause" else PlaybackState.IDLE
    )
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_index == presses


async def test_a_stop_reaches_a_speaker_that_goes_idle_before_it_plays_a_next(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A stop halts a speaker that plays nothing for a moment while it changes to the track of a Next.

    Den plays. It takes the track of a Next at once, reports to be idle, and plays it 3 s later.
    """
    den, den_id, _shown = await _four_tracks(scenario)

    async def _answer_once_it_plays(media: PlayerMedia) -> None:
        den.commands.append(("play_media", media))
        await asyncio.sleep(3)

    monkeypatch.setattr(den, "play_media", _answer_once_it_plays)
    await scenario.mass.players.cmd_next_track(den_id)
    await scenario.advance(0.5)
    await scenario.report(den, playback_state=PlaybackState.IDLE)
    await scenario.advance(0.5)
    stop = await scenario.command(scenario.mass.players.cmd_stop(den_id))
    await scenario.advance(2)
    await scenario.report(den, playback_state=PlaybackState.PLAYING)
    await scenario.idle()

    assert stop.done()
    assert _names(den) == ["play_media", "stop"]
    assert _plays(scenario, den_id)[0] == PlaybackState.IDLE


@pytest.mark.parametrize("reported", [None, PlaybackState.IDLE], ids=["nothing yet", "idle"])
@pytest.mark.parametrize("play", ["queue play", "play", "resume", "seek"])
@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "paused"])
async def test_a_play_while_a_speaker_starts_a_next_plays_that_track(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    den_plays: bool,
    play: str,
    reported: PlaybackState | None,
) -> None:
    """
    A play right after a Next plays the track of that Next from its beginning.

    Den plays the first track, or is paused on it, and takes 3 s to start another one. What the
    user sends while it starts the track of a Next never unpauses Den on the first track, and the
    time it takes to start does not count as played.

    :param den_plays: Whether Den plays before the Next, or is paused.
    :param play: What the user sends.
    :param reported: What Den reports as soon as it gets a track.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    if not den_plays:
        await players.cmd_pause(den_id)
        await scenario.idle()
    den.commands.clear()
    shown.clear()

    async def _start_slowly(media: PlayerMedia) -> None:
        if reported is not None:
            den._set_reported(playback_state=reported)
            den.update_state()
        await asyncio.sleep(3)
        await FakeProtocol.play_media(den, media)

    monkeypatch.setattr(den, "play_media", _start_slowly)
    await players.cmd_next_track(den_id)
    await scenario.advance(2)
    sent = await scenario.command(
        {
            "queue play": lambda: queues.play(den_id),
            "play": lambda: players.cmd_play(den_id),
            "resume": lambda: queues.resume(den_id),
            "seek": lambda: queues.seek(den_id, 20),
        }[play]()
    )
    await scenario.advance(8)
    await sent

    assert set(_started(scenario, den, den_id)) == {1}
    assert "play" not in _names(den)
    assert shown == [1]
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, 1)
    assert queue.current_item is not None
    assert queue.current_item.streamdetails is not None
    assert queue.current_item.streamdetails.seek_position == (20 if play == "seek" else 0)


@pytest.mark.parametrize("halt", ["pause", "stop"])
async def test_a_position_jump_in_the_track_before_a_next_does_not_move_its_track(
    scenario: Scenario, halt: str
) -> None:
    """
    A play after a Next and a pause or a stop starts at the beginning, whatever Den reported.

    Den takes 3 s to start another track. Before it is halted it still plays the one before it,
    and reports that it is suddenly further in that.

    :param halt: Whether Den is paused or stopped.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players = scenario.mass.players
    _slow(den, "play_media", 3)
    await players.cmd_next_track(den_id)
    await scenario.advance(0.5)
    await scenario.report(den, elapsed_time=90, elapsed_time_last_updated=scenario.wall_time())
    await (players.cmd_pause if halt == "pause" else players.cmd_stop)(den_id)
    await scenario.idle()

    play = await scenario.command(players.cmd_play(den_id))
    await scenario.advance(4)
    await play
    assert shown == [1]
    assert _started(scenario, den, den_id) == [1]
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_item is not None
    assert queue.current_item.streamdetails is not None
    assert queue.current_item.streamdetails.seek_position == 0


async def test_a_previous_goes_further_back_while_a_track_starts_slowly(scenario: Scenario) -> None:
    """The seconds Den takes to start a track do not make a Previous start that track over."""
    den, den_id, shown = await _four_tracks(scenario)
    await scenario.mass.player_queues.play_index(den_id, 3)
    await scenario.settle()
    den.commands.clear()
    _slow(den, "play_media", 7, once=True)

    await scenario.mass.players.cmd_previous_track(den_id)
    await scenario.advance(6)
    await scenario.mass.players.cmd_previous_track(den_id)
    await scenario.advance(2)

    assert shown == [0, 3, 2, 1]
    assert _started(scenario, den, den_id) == [1]


@pytest.mark.parametrize("halt", ["pause", "stop", None])
async def test_a_previous_on_a_finished_queue_stays_on_its_track(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str | None
) -> None:
    """
    A play after a Previous on a queue that played to its end does not start the queue over.

    The music service takes 3 s to look up the track before the last one. Den is halted
    meanwhile, or the user already presses play then. The play starts that track.

    :param halt: Whether Den is paused or stopped before the play, None for neither.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await players.cmd_stop(den_id)
    queues.mark_ended(queues.queue_id_for(den_id))
    await scenario.idle()
    _slow_lookups(scenario, monkeypatch, 3)
    await players.cmd_previous_track(den_id)
    await scenario.advance(0.5)
    if halt is not None:
        halted = await scenario.command(
            (players.cmd_pause if halt == "pause" else players.cmd_stop)(den_id)
        )
        await scenario.advance(6)
        await halted
    den.commands.clear()

    play = await scenario.command(queues.play(den_id))
    await scenario.advance(4)
    await play
    assert _started(scenario, den, den_id) == [2]
    assert shown[-1] == 2
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.state, queue.ended) == (PlaybackState.PLAYING, False)


async def test_nexts_past_the_last_track_play_the_last_track(scenario: Scenario) -> None:
    """Quick Nexts that go on after the queue shows its last track leave it there and play it."""
    den, den_id, shown = await _four_tracks(scenario)

    for _ in range(6):
        await scenario.mass.players.cmd_next_track(den_id)
        await scenario.advance(0.3)
    await scenario.advance(2)

    assert shown == [1, 2, 3]
    assert _started(scenario, den, den_id) == [1, 3]


@pytest.mark.parametrize("halt", ["pause", "stop", "queue stop"])
@pytest.mark.parametrize(
    ("steps", "index"),
    [(["next"], 1), (["next", "next"], 2), (["next", "previous"], 0)],
    ids=["next that starts", "next that waits", "previous that waits"],
)
async def test_a_pause_or_a_stop_right_after_a_next_stays_on_its_track(
    scenario: Scenario, steps: list[str], index: int, halt: str
) -> None:
    """
    A pause or a stop right after a Next or a Previous halts Den at once, on its track.

    Den plays, 37 s into its track, and takes 3 s to start another one. It is halted while it
    starts the track of one Next, or in the second that the track of a further press still
    waits: the one after it, or the one it came from. Nothing starts, and a play after that
    starts the track the queue shows from its beginning.

    :param steps: What the user presses before it, in quick succession.
    :param index: The index of the track the queue shows after that.
    :param halt: Whether Den is paused or stopped, or its queue is stopped.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players = scenario.mass.players
    halts = {
        "pause": players.cmd_pause,
        "stop": players.cmd_stop,
        "queue stop": scenario.mass.player_queues.stop,
    }
    await scenario.report(den, elapsed_time=37, elapsed_time_last_updated=scenario.wall_time())
    await scenario.idle()
    _slow(den, "play_media", 3)
    for step in steps:
        press = await scenario.command(
            players.cmd_next_track(den_id) if step == "next" else players.cmd_previous_track(den_id)
        )
        assert press.done()
        await scenario.advance(0.4)

    halted = await scenario.command(halts[halt](den_id))
    assert halted.done()
    assert _names(den) == ["stop"]
    await scenario.advance(6)
    assert _names(den) == ["stop"]
    assert _plays(scenario, den_id)[0] == (
        PlaybackState.PAUSED if halt == "pause" else PlaybackState.IDLE
    )

    play = await scenario.command(players.cmd_play(den_id))
    await scenario.advance(4)
    await play
    assert _started(scenario, den, den_id) == [index]
    assert shown[-1] == index
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_item is not None
    assert queue.current_item.streamdetails is not None
    assert queue.current_item.streamdetails.seek_position == 0


@pytest.mark.parametrize("halt", ["pause", "stop"])
@pytest.mark.parametrize("presses", [1, 2])
async def test_a_queue_stays_on_the_track_of_a_next_while_its_speaker_still_stops(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, presses: int, halt: str
) -> None:
    """
    A speaker that still plays for a moment does not take the queue back to the track before it.

    Den plays, 37 s into its track, and takes 3 s to start another one. It takes a pause or a stop at once, but
    reports a position in its first track after that, and that it stopped a second later.

    :param presses: How many times the user presses Next before it, in quick succession.
    :param halt: Whether Den is paused or stopped.
    """
    den, den_id, shown = await _four_tracks(scenario)
    players = scenario.mass.players
    await scenario.report(den, elapsed_time=37, elapsed_time_last_updated=scenario.wall_time())
    started_at = scenario.wall_time() - 37
    await scenario.idle()
    _slow(den, "play_media", 3)

    async def _report_late() -> None:
        den.commands.append(("stop",))

    monkeypatch.setattr(den, "stop", _report_late)
    for _ in range(presses):
        await players.cmd_next_track(den_id)
        await scenario.advance(0.4)
    halted = await scenario.command(
        players.cmd_pause(den_id) if halt == "pause" else players.cmd_stop(den_id)
    )
    now = scenario.wall_time()
    await scenario.report(den, elapsed_time=now - started_at, elapsed_time_last_updated=now)
    await scenario.advance(1)
    await scenario.report(den, playback_state=PlaybackState.IDLE)
    await scenario.idle()

    assert halted.done()
    assert _names(den) == ["stop"]
    assert shown == [1, 2][:presses]
    assert _plays(scenario, den_id)[0] == (
        PlaybackState.PAUSED if halt == "pause" else PlaybackState.IDLE
    )
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.state, queue.elapsed_time) == (_plays(scenario, den_id)[0], 0)


@pytest.mark.parametrize("halt", ["pause", "stop"])
async def test_a_pause_or_a_stop_that_waits_behind_a_next_keeps_the_start_of_its_track(
    scenario: Scenario, halt: str
) -> None:
    """
    A pause or a stop that waits for another command halts at the start of the track of a Next.

    The track of the second of two quick Nexts still waits when a track is added to the queue,
    which takes 3 s to look up. The time the pause or the stop waits for that is no time the
    track played.

    :param halt: Whether Den is paused or stopped.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    look_up = scenario.mass.music.get_item_by_uri

    async def _look_up_slowly(uri: str, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(3)
        return await look_up(uri, *args, **kwargs)

    await players.cmd_next_track(den_id)
    await scenario.advance(1.4)
    await players.cmd_next_track(den_id)
    scenario.mass.music.get_item_by_uri = _look_up_slowly  # type: ignore[method-assign]
    add = await scenario.command(queues.play_media(den_id, TEST_TRACK_URI, QueueOption.ADD))
    halted = await scenario.command(
        players.cmd_pause(den_id) if halt == "pause" else players.cmd_stop(den_id)
    )
    await scenario.advance(4)
    assert add.done()
    assert halted.done()
    assert _started(scenario, den, den_id) == [1]

    await players.cmd_play(den_id)
    await scenario.advance(1)
    assert _started(scenario, den, den_id) == [1, 2]
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_item is not None
    assert queue.current_item.streamdetails is not None
    assert queue.current_item.streamdetails.seek_position == 0


@pytest.mark.parametrize("presses", [1, 2], ids=["next that starts", "next that waits"])
async def test_a_queue_follows_its_speaker_again_after_a_refused_seek_behind_a_next(
    scenario: Scenario, presses: int
) -> None:
    """
    A command that takes the place of a Next but starts nothing leaves the queue with Den.

    Den plays and takes 3 s to start another track. A seek past the end of the track of a Next
    ends that Next and is refused, so Den plays its first track on, and a pause at Den itself
    shows on the queue.

    :param presses: How often the user presses Next before the seek.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    queue = scenario.queue(den_id)
    assert queue is not None
    _slow(den, "play_media", 3)
    for _ in range(presses):
        await players.cmd_next_track(den_id)
        await scenario.advance(0.4)
    assert queue.current_index == presses

    seek = await scenario.command(queues.seek(den_id, 100000))
    with pytest.raises(InvalidCommand):
        await seek
    await scenario.advance(5)
    assert _started(scenario, den, den_id) == []
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, 0)

    await scenario.report(den, playback_state=PlaybackState.PAUSED)
    await scenario.advance(1)
    assert (queue.state, queue.current_index) == (PlaybackState.PAUSED, 0)


@pytest.mark.parametrize("stops", [True, False], ids=["a stop behind it", "on its own"])
async def test_a_queue_follows_its_speaker_again_after_a_next_on_a_busy_speaker(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, stops: bool
) -> None:
    """
    A Next that a busy speaker never gets to play ends, and the queue plays on.

    Den plays the second of its tracks when Kitchen joins it, which takes more than two minutes.
    The track of a further Next waits for that and gives up, or a stop behind it does. A pause at
    Den itself shows on its queue after that.

    :param stops: Whether the user stops Den while the Next waits.
    """
    den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    await scenario.report(
        den,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.SET_MEMBERS},
        can_group_with={"RINCON_KITCHEN"},
    )
    players, queues = scenario.mass.players, scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.play(den_id)
    await queues.play_media(den_id, [OTHER_TRACK_URI, THIRD_TRACK_URI], QueueOption.ADD)
    await scenario.idle()
    answered = asyncio.Event()

    async def _never_join(*_args: object, **_kwargs: object) -> None:
        await answered.wait()

    monkeypatch.setattr(den, "set_members", _never_join)
    for _ in range(2):
        await players.cmd_next_track(den_id)
        await scenario.advance(0.5)
    join = await scenario.command(players.cmd_group(kitchen_id, den_id))
    scenario.expect_log("Gave up waiting 120s for the playback lock of player Den")
    if stops:
        stop = await scenario.command(players.cmd_stop(den_id))
        await scenario.advance(121)
        with pytest.raises(ResourceBusyError):
            await stop
    else:
        scenario.expect_log("Player Den is still busy")
        await scenario.advance(122)

    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, 1)
    await scenario.report(den, playback_state=PlaybackState.PAUSED)
    await scenario.advance(1)
    assert queue.state == PlaybackState.PAUSED
    answered.set()
    await join


async def test_an_input_selected_right_after_a_next_ends_that_next(scenario: Scenario) -> None:
    """
    An input that is selected while Den starts the track of a Next leaves its queue idle.

    Den takes 3 s to start a track. It plays its HDMI input instead, and its queue does not
    show as playing beside it.
    """
    den, den_id = await _speaker_with_an_input(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.play(den_id)
    await queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD)
    await scenario.idle()
    den.commands.clear()
    _slow(den, "play_media", 3)

    await players.cmd_next_track(den_id)
    await scenario.advance(0.5)
    select = await scenario.command(players.select_source(den_id, "hdmi"))
    await scenario.advance(5)
    await select
    await scenario.report(den, playback_state=PlaybackState.PLAYING)
    await scenario.advance(1)

    assert _names(den)[-1] == "select_source"
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.active, queue.state) == (False, PlaybackState.IDLE)


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
@pytest.mark.parametrize("command", ["next that starts", "next that waits", "play"])
async def test_a_clear_right_after_a_next_leaves_nothing_to_play(
    scenario: Scenario, command: str, den_plays: bool
) -> None:
    """
    A clear while Den starts a track, or a Next holds one back, ends with an empty queue.

    Den takes 3 s to start a track. Nothing plays once that time is over, the queue does not go
    back to a track it no longer holds, and tracks added after the clear do not start by
    themselves.

    :param command: What the user sends before the clear.
    :param den_plays: Whether Den plays its first track at that moment, or is stopped.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    queue = scenario.queue(den_id)
    assert queue is not None
    if not den_plays:
        await players.cmd_stop(den_id)
        await scenario.idle()
    _slow(den, "play_media", 3)
    sent = []
    for _ in range(2 if command == "next that waits" else 1):
        sent.append(
            await scenario.command(
                queues.play_index(den_id, 2) if command == "play" else queues.next(den_id)
            )
        )
        await scenario.advance(0.4)
    assert _names(den)[-1:] != ["play_media"]

    queues.clear(den_id)
    await scenario.advance(5)
    await asyncio.gather(*sent)
    assert (queue.items, queue.current_index, queue.current_item) == (0, None, None)
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])

    den.commands.clear()
    await queues.play_media(den_id, [THIRD_TRACK_URI, FOURTH_TRACK_URI], QueueOption.ADD)
    await scenario.advance(5)
    assert _names(den) == []
    assert _plays(scenario, den_id)[0] == PlaybackState.IDLE


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
async def test_a_clear_while_a_track_still_loads_starts_nothing(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, den_plays: bool
) -> None:
    """
    A clear while the music service still looks up the track of a play keeps it off the speaker.

    The play fails, as nothing is left to play, and the empty queue does not show the track.

    :param den_plays: Whether Den plays its first track at that moment, or is stopped.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    if not den_plays:
        await queues.stop(den_id)
        await scenario.idle()
    _slow_lookups(scenario, monkeypatch, 3)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 2))
    await scenario.advance(1)
    assert not play.done()

    queues.clear(den_id)
    scenario.expect_log("No playable item found")
    await scenario.advance(5)
    with pytest.raises(MediaNotFoundError):
        await play
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.items, queue.current_index, queue.current_item) == (0, None, None)
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert "play_media" not in _names(den)


@pytest.mark.parametrize(("command", "index"), [("next", 2), ("seek", 1)])
async def test_a_next_or_a_seek_on_a_flow_stream_knows_the_track_of_it_that_played(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str, index: int
) -> None:
    """
    When the queue has its speaker play another track, it still knows the track of the stream.

    Den plays the first of four tracks as one flow stream, which has moved on to the second track.
    The Next shows the third track at once, and the queue starts its stream anew for the Next and
    the seek, which takes 3 s for the music service; while it has Den play the new stream, it
    still has the old one in the second track.

    :param command: What the user does.
    :param index: The index of the track Den plays then.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    queue_data = queues.queue_data(queues.queue_id_for(den_id))
    first, second = (item.queue_item_id for item in queues.items(den_id)[:2])
    queue_data.queue.flow_mode = True
    queue_data.flow_mode_stream_log = [
        PlayLogEntry(first, seconds_streamed=20),
        PlayLogEntry(second),
    ]
    await scenario.report(den, elapsed_time=25, elapsed_time_last_updated=scenario.wall_time())
    await scenario.advance(1)
    assert queue_data.queue.current_index == 1
    played: list[str | None] = []
    play_media = FakeProtocol.play_media

    async def _play_media(media: PlayerMedia) -> None:
        entry = queue_data.flow_log_entry_playing
        played.append(entry.queue_item_id if entry is not None else None)
        await play_media(den, media)

    den.play_media = _play_media  # type: ignore[method-assign]
    _slow_lookups(scenario, monkeypatch, 3)
    players = scenario.mass.players
    await scenario.command(
        players.cmd_next_track(den_id) if command == "next" else players.cmd_seek(den_id, 10)
    )
    await scenario.advance(4)

    assert _started(scenario, den, den_id) == [index]
    assert played == [second]
