"""Commands that reach a player while a track a user picked still loads."""

from __future__ import annotations

import asyncio
import itertools
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import PlaybackState, PlayerFeature, QueueOption
from music_assistant_models.media_items import ProviderMapping, Radio, Track
from music_assistant_models.player import PlayerSource

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS
from music_assistant.controllers.player_queues import controller as queue_controller
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem

from .harness import DEFAULT_FEATURES, MUSIC_PROVIDER, TEST_TRACK_URI
from .test_commands import (
    FOURTH_TRACK_URI,
    OTHER_TRACK_URI,
    THIRD_TRACK_URI,
    _four_tracks,
    _names,
    _plays,
    _slow,
    _slow_lookups,
    _started,
    _two_speakers,
)
from .test_grouping import _player_id, _speakers
from .test_paused_live_source import SOURCE_URI, LiveSource

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from .harness import FakeProtocol, Scenario

# how long the music service takes to have a track ready
LOAD_TIME = 20

# with a track first, of a request that holds more than one type: what the request does by default
# is only known once its first item is looked up
ALBUM_URI = f"{MUSIC_PROVIDER}://album/3_3"


async def _loading(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, *, den_plays: bool = True
) -> tuple[FakeProtocol, str, PlayerQueue, asyncio.Task[None]]:
    """
    Pick the third of the four tracks on the Den speaker, which takes 20 s to load.

    :param den_plays: Whether Den plays its first track meanwhile, or is stopped.
    :return: The speaker, the id of its player, its queue and the command that plays the track,
        which has run for 2 s.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    if not den_plays:
        await queues.stop(den_id)
        await scenario.idle()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 2))
    await scenario.advance(2)
    assert not play.done()
    queue = scenario.queue(den_id)
    assert queue is not None
    return den, den_id, queue, play


def _played(speaker: FakeProtocol) -> list[str]:
    """Return the uri of each track a speaker was sent, in order."""
    return [
        command[1].custom_data["original_uri"]
        for command in speaker.commands
        if command[0] == "play_media"
    ]


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
@pytest.mark.parametrize("halt", ["stop", "queue stop", "pause", "queue pause"])
async def test_a_stop_or_a_pause_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str, den_plays: bool
) -> None:
    """
    A stop or a pause while a track loads halts Den at once, at the start of that track.

    The track never reaches the speaker, its play ends without an error, and a play after that
    starts it from its beginning.
    """
    den, den_id, queue, play = await _loading(scenario, monkeypatch, den_plays=den_plays)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    halted = await scenario.command(
        {
            "stop": players.cmd_stop,
            "queue stop": queues.stop,
            "pause": players.cmd_pause,
            "queue pause": queues.pause,
        }[halt](den_id)
    )
    assert halted.done()
    assert play.done()
    await play
    await scenario.advance(LOAD_TIME + 1)
    assert "play_media" not in _names(den)
    assert queue.state == (PlaybackState.PAUSED if "pause" in halt else PlaybackState.IDLE)
    assert (queue.current_index, queue.elapsed_time) == (2, 0)

    again = await scenario.command(players.cmd_play(den_id))
    await scenario.advance(LOAD_TIME + 1)
    await again
    assert _started(scenario, den, den_id) == [2]
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, 2)


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
@pytest.mark.parametrize(
    ("command", "index"), [("next", 3), ("previous", 1), ("play index", 1), ("play media", 0)]
)
async def test_another_track_takes_the_place_of_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str, index: int, den_plays: bool
) -> None:
    """A Next, a Previous or another pick while a track loads starts its own track right away."""
    den, den_id, queue, play = await _loading(scenario, monkeypatch, den_plays=den_plays)
    queues = scenario.mass.player_queues
    other = await scenario.command(
        {
            "next": lambda: queues.next(den_id),
            "previous": lambda: queues.previous(den_id),
            "play index": lambda: queues.play_index(den_id, 1),
            "play media": lambda: queues.play_media(den_id, TEST_TRACK_URI, QueueOption.REPLACE),
        }[command]()
    )
    assert play.done()
    await play
    await scenario.advance(LOAD_TIME + 1)
    await other
    assert _started(scenario, den, den_id) == [index]
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, index)


@pytest.mark.parametrize(
    ("command", "started"),
    [("play", [2]), ("resume", [2, 2]), ("seek", [2, 2]), ("add", [2]), ("server next", [2, 3])],
)
async def test_a_command_that_picks_nothing_else_leaves_a_track_that_loads_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str, started: list[int]
) -> None:
    """
    A play, a resume, a seek or added media while a track loads waits until that track plays.

    So does the next track that the server starts by itself.

    :param started: The index of each track Den starts: a resume and a seek start the track that
        plays by then at another position.
    """
    den, den_id, queue, play = await _loading(scenario, monkeypatch)
    players, queues = scenario.mass.players, scenario.mass.player_queues

    async def _server_next() -> None:
        with players.without_member_power_on():
            await queues.play_index(den_id, 3)

    sent = await scenario.command(
        {
            "play": lambda: players.cmd_play(den_id),
            "resume": lambda: queues.resume(den_id),
            "seek": lambda: queues.seek(den_id, 20),
            "add": lambda: queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD),
            "server next": _server_next,
        }[command]()
    )
    await scenario.advance(LOAD_TIME - 3)
    assert not play.done()
    await scenario.advance(2)
    assert play.done()
    await play
    await scenario.advance(2 * LOAD_TIME)
    await sent
    assert _started(scenario, den, den_id) == started
    assert (queue.state, queue.current_index) == (PlaybackState.PLAYING, started[-1])


def _slow_requests(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, step: str, seconds: float
) -> None:
    """Let the given step of the lookup of what a play request plays take the given time."""
    queues = scenario.mass.player_queues
    owner, name = {
        "source": (queue_controller, "_resolve_audio_source_request"),
        "item": (queues, "_resolve_play_media_entry"),
        "tracks": (queues._media_resolver, "_resolve_media_items"),
    }[step]
    look_up = getattr(owner, name)

    async def _look_up_slowly(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(seconds)
        return await look_up(*args, **kwargs)

    monkeypatch.setattr(owner, name, _look_up_slowly)


@pytest.mark.parametrize("waiting", ["play index", "play media", "resume", "play", "seek"])
@pytest.mark.parametrize("halt", ["stop", "pause"])
async def test_a_stop_or_a_pause_ends_a_start_that_waits_behind_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str, waiting: str
) -> None:
    """A second pick, a play or a seek that waits for its turn does not play after the halt."""
    # a play is for a speaker that does not play
    den, den_id, queue, play = await _loading(scenario, monkeypatch, den_plays=waiting != "play")
    players, queues = scenario.mass.players, scenario.mass.player_queues
    # the default of a request without an option is looked up before it has its turn
    _slow_requests(scenario, monkeypatch, "item", 6)
    starts: dict[str, Callable[[], Coroutine[Any, Any, None]]] = {
        "play index": lambda: queues.play_index(den_id, 1),
        "play media": lambda: queues.play_media(den_id, [THIRD_TRACK_URI, ALBUM_URI]),
        "resume": lambda: queues.resume(den_id),
        "play": lambda: players.cmd_play(den_id),
        "seek": lambda: queues.seek(den_id, 30),
    }

    async def _second_and_halt() -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(starts[waiting]())
            group.create_task(
                players.cmd_stop(den_id) if halt == "stop" else players.cmd_pause(den_id)
            )

    both = await scenario.command(_second_and_halt())
    await scenario.advance(7)
    assert queue.state == (PlaybackState.PAUSED if halt == "pause" else PlaybackState.IDLE)
    await scenario.advance(2 * LOAD_TIME)
    await play
    await both
    assert "play_media" not in _names(den)
    if waiting != "play index":
        # the track that loaded is ready at its start
        assert (queue.current_index, queue.resume_pos) == (2, 0)


@pytest.mark.parametrize("option", [None, QueueOption.PLAY], ids=["by default", "play"])
@pytest.mark.parametrize(
    ("first", "newer"),
    [
        *itertools.product(
            ["loads", "starts", "plays"], ["play index", "play media", "play media by default"]
        ),
        ("loads", "next"),
    ],
)
async def test_an_older_pick_does_not_take_the_place_of_a_newer_one(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    newer: str,
    option: QueueOption | None,
) -> None:
    """
    A pick whose lookup takes long ends quietly when another track was picked meanwhile.

    :param first: What the track that was picked before both does when the newer pick comes.
    :param option: The option of the older pick.
    """
    den, den_id, queue, play = await _loading(scenario, monkeypatch)
    queues = scenario.mass.player_queues
    if first == "starts":
        # the speaker takes its time to play what it was sent
        _slow(den, "play_media", 15, once=True)
        await scenario.advance(LOAD_TIME)
    with monkeypatch.context() as slowed:
        step, seconds = "item" if option is None else "source", 30 if first == "plays" else 8
        _slow_requests(scenario, slowed, step, seconds)
        older = await scenario.command(
            queues.play_media(den_id, [TEST_TRACK_URI, ALBUM_URI], option)
        )
    await scenario.advance(LOAD_TIME if first == "plays" else 2)
    assert (play.done(), older.done()) == (first == "plays", False)
    pick = await scenario.command(
        {
            "play index": lambda: queues.play_index(den_id, 1),
            "play media": lambda: queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.REPLACE),
            "play media by default": lambda: queues.play_media(den_id, OTHER_TRACK_URI),
            "next": lambda: queues.next(den_id),
        }[newer]()
    )
    await scenario.advance(6 * LOAD_TIME)
    await play
    await older
    await pick
    last = FOURTH_TRACK_URI if newer == "next" else OTHER_TRACK_URI
    assert _played(den) == ([last] if first == "loads" else [THIRD_TRACK_URI, last])
    assert queue.state == PlaybackState.PLAYING


async def test_a_pick_whose_lookup_takes_long_ends_the_track_that_loads_first(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pick by default takes the place of a track that is ready before the pick is looked up."""
    den, den_id, queue, play = await _loading(scenario, monkeypatch)
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME + 5)
    pick = await scenario.command(scenario.mass.player_queues.play_media(den_id, OTHER_TRACK_URI))
    await scenario.advance(3 * LOAD_TIME)
    await play
    await pick
    assert _played(den) == [OTHER_TRACK_URI]
    assert queue.state == PlaybackState.PLAYING


@pytest.mark.parametrize("plays_on", ["leader", "member"])
async def test_a_pick_on_a_group_member_ends_the_track_that_loads_first(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, plays_on: str
) -> None:
    """A pick by default on Kitchen, grouped with Den, ends what loads on the speaker it plays on."""
    _sonos, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    queues = scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.configure_player(kitchen_id, play_media_overrides_group=plays_on == "member")
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.play(den_id)
    await scenario.idle()
    speaker, speaker_id = (kitchen, kitchen_id) if plays_on == "member" else (den, den_id)
    speaker.commands.clear()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    play = await scenario.command(
        queues.play_media(speaker_id, THIRD_TRACK_URI, QueueOption.REPLACE)
    )
    await scenario.advance(2)
    assert not play.done()
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME + 5)
    pick = await scenario.command(queues.play_media(kitchen_id, OTHER_TRACK_URI))
    assert play.done()
    queue = scenario.queue(speaker_id)
    assert queue is not None
    # a queue that plays keeps its pause and stop usable during the lookup
    assert queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS) == (plays_on == "member")
    await scenario.advance(4 * LOAD_TIME)
    await play
    await pick
    assert _played(speaker) == [OTHER_TRACK_URI]


@pytest.mark.parametrize("request_adds", ["add", "by default", "once looked up"])
async def test_a_next_at_the_end_of_the_queue_goes_to_the_track_that_is_added(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, request_adds: str
) -> None:
    """A Next on the last track waits for the track that is added behind it, and plays it."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    await queues.play_index(den_id, 3)
    await scenario.idle()
    den.commands.clear()
    scenario.mass.config.set_raw_core_config_value(
        "player_queues", "default_enqueue_option_track", QueueOption.ADD.value
    )
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME / 2)
    media = [OTHER_TRACK_URI, ALBUM_URI] if request_adds == "once looked up" else [OTHER_TRACK_URI]
    option = QueueOption.ADD if request_adds == "add" else None
    add = await scenario.command(queues.play_media(den_id, [*media], option))
    await scenario.advance(2)
    assert not add.done()
    step = await scenario.command(queues.next(den_id))
    await scenario.advance(2 * LOAD_TIME)
    await add
    await step
    assert _started(scenario, den, den_id) == [4]


async def test_a_next_leaves_a_pick_alone_that_waits_for_tracks_that_are_added(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Next after a pick goes on from that pick while both wait for an add to the queue."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    with monkeypatch.context() as slowed:
        _slow_requests(scenario, slowed, "tracks", LOAD_TIME)
        add = await scenario.command(queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD))
    await scenario.advance(2)
    pick = await scenario.command(queues.play_index(den_id, 2))
    step = await scenario.command(queues.next(den_id))
    await scenario.advance(2 * LOAD_TIME)
    await add
    await pick
    await step
    assert _started(scenario, den, den_id) == [2, 3]


@pytest.mark.parametrize("step", ["next", "previous"])
@pytest.mark.parametrize("halt", ["stop", "pause", "play index"])
async def test_a_command_ends_a_step_that_waits_for_tracks_that_are_added(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str, step: str
) -> None:
    """A Next or a Previous that still waits for an add to the queue does not play after a halt."""
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await queues.play_index(den_id, 1)
    await scenario.idle()
    den.commands.clear()
    _slow_requests(scenario, monkeypatch, "tracks", LOAD_TIME)
    add = await scenario.command(queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD))
    await scenario.advance(2)
    waiting = await scenario.command(
        queues.next(den_id) if step == "next" else queues.previous(den_id)
    )
    last = await scenario.command(
        {
            "stop": lambda: players.cmd_stop(den_id),
            "pause": lambda: players.cmd_pause(den_id),
            "play index": lambda: queues.play_index(den_id, 3),
        }[halt]()
    )
    # a speaker that stays paused is stopped after a while
    await scenario.advance(LOAD_TIME + 1)
    await add
    await waiting
    await last
    state, index = {
        "stop": (PlaybackState.IDLE, 1),
        "pause": (PlaybackState.PAUSED, 1),
        "play index": (PlaybackState.PLAYING, 3),
    }[halt]
    assert _started(scenario, den, den_id) == ([3] if halt == "play index" else [])
    queue = scenario.queue(den_id)
    assert queue is not None
    assert (queue.state, queue.current_index) == (state, index)


async def test_a_next_at_the_end_of_the_queue_leaves_the_track_that_loads_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Next while the last track loads has no track to go to, and that track plays."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    den.commands.clear()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    play = await scenario.command(queues.play_index(den_id, 3))
    await scenario.advance(2)
    step = await scenario.command(queues.next(den_id))
    await scenario.advance(LOAD_TIME + 1)
    await play
    await step
    assert _started(scenario, den, den_id) == [3]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


@pytest.mark.parametrize("request_plays", ["replace", "by default", "once looked up"])
async def test_a_next_at_the_end_of_the_queue_skips_no_track_of_a_play_request(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, request_plays: str
) -> None:
    """A Next on the last track does nothing while the tracks of a play request are looked up."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    await queues.play_index(den_id, 3)
    await scenario.idle()
    den.commands.clear()
    unknown = request_plays == "once looked up"
    # the tracks are looked up one after the other
    _slow_requests(scenario, monkeypatch, "item" if unknown else "tracks", LOAD_TIME / 4)
    last_uri = ALBUM_URI if unknown else FOURTH_TRACK_URI
    option = QueueOption.REPLACE if request_plays == "replace" else None
    play = await scenario.command(
        queues.play_media(den_id, [OTHER_TRACK_URI, THIRD_TRACK_URI, last_uri], option)
    )
    await scenario.advance(2)
    step = await scenario.command(queues.next(den_id))
    assert step.done() == (not unknown)
    await scenario.advance(LOAD_TIME)
    await play
    await step
    assert _played(den) == [OTHER_TRACK_URI]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


@pytest.mark.parametrize("step", ["item", "tracks"])
@pytest.mark.parametrize("option", [None, QueueOption.PLAY, QueueOption.REPLACE])
@pytest.mark.parametrize("halt", ["stop", "pause", "play index"])
async def test_a_command_ends_a_play_request_that_looks_up_its_tracks(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    halt: str,
    option: QueueOption | None,
    step: str,
) -> None:
    """A command while the tracks of a play request are looked up acts on what Den plays."""
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    before = _plays(scenario, den_id)[1]
    _slow_requests(scenario, monkeypatch, step, LOAD_TIME)
    play = await scenario.command(queues.play_media(den_id, THIRD_TRACK_URI, option))
    await scenario.advance(2)
    assert not play.done()

    sent = await scenario.command(
        {
            "stop": lambda: players.cmd_stop(den_id),
            "pause": lambda: players.cmd_pause(den_id),
            "play index": lambda: queues.play_index(den_id, 1),
        }[halt]()
    )
    assert (sent.done(), play.done()) == (True, True)
    await sent
    await play
    expected = {"stop": ["stop"], "pause": ["pause"], "play index": ["play_media"]}[halt]
    assert _names(den) == expected
    await scenario.advance(LOAD_TIME)
    assert _names(den) == expected
    assert _plays(scenario, den_id)[1] == before


@pytest.mark.parametrize("option", [QueueOption.PLAY, QueueOption.REPLACE])
@pytest.mark.parametrize("halt", ["stop", "pause"])
async def test_a_play_after_a_station_was_halted_starts_what_the_queue_shows(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str, option: QueueOption
) -> None:
    """
    A station that is halted before its first track plays never starts by itself.

    A Play after that starts the station when it took the place of the whole queue. Otherwise the
    track that played before it goes on where it was halted, with the station behind it.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    track = await scenario.mass.music.get_item_by_uri(THIRD_TRACK_URI)
    assert isinstance(track, Track)
    station = Radio(
        item_id="station",
        provider=MUSIC_PROVIDER,
        name="Station",
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(
                item_id="station", provider_domain=MUSIC_PROVIDER, provider_instance=MUSIC_PROVIDER
            )
        },
    )

    async def _look_up_slowly(*_args: Any, **_kwargs: Any) -> list[ResolvedItem]:
        await asyncio.sleep(LOAD_TIME)
        return [ResolvedItem(track)]

    monkeypatch.setattr(queues._managed_pool, "fill", _look_up_slowly)
    play = await scenario.command(queues.play_media(den_id, station, option))
    await scenario.advance(2)
    stop = await scenario.command(
        players.cmd_stop(den_id) if halt == "stop" else players.cmd_pause(den_id)
    )
    await scenario.advance(LOAD_TIME)
    await play
    await stop
    assert _names(den) == [halt]
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_item is not None
    expected = THIRD_TRACK_URI if option == QueueOption.REPLACE else TEST_TRACK_URI
    assert queue.current_item.uri == expected
    den.commands.clear()
    await queues.play(den_id)
    await scenario.idle()
    # an unpause would play on with what the speaker still holds
    assert _names(den) == ["play_media"]
    assert _played(den) == [expected]
    assert (queue.elapsed_time >= 10) == (option == QueueOption.PLAY)


@pytest.mark.parametrize("request_adds", ["add", "by default", "once looked up"])
async def test_a_stop_leaves_a_request_alone_that_adds_its_tracks(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, request_adds: str
) -> None:
    """
    A stop while tracks that only go to the queue are looked up does not lose them.

    Only a stop that comes before it is known that the request adds them does not wait for that.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    monkeypatch.setattr(queues, "_default_enqueue_option", lambda *_: QueueOption.ADD)
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME / 2)
    media = [THIRD_TRACK_URI, ALBUM_URI] if request_adds == "once looked up" else [THIRD_TRACK_URI]
    option = QueueOption.ADD if request_adds == "add" else None
    add = await scenario.command(queues.play_media(den_id, [*media], option))
    await scenario.advance(2)
    assert not add.done()
    stop = await scenario.command(queues.stop(den_id))
    assert stop.done() == (request_adds == "once looked up")
    await scenario.advance(3 * LOAD_TIME)
    await add
    await stop
    assert _names(den) == ["stop"]
    assert _plays(scenario, den_id)[1].count(THIRD_TRACK_URI) == 2


@pytest.mark.parametrize("presses", [1, 2])
@pytest.mark.parametrize("request_adds", ["add", "by default", "once looked up"])
async def test_a_request_that_adds_its_tracks_leaves_a_next_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, request_adds: str, presses: int
) -> None:
    """
    A track that is added to the queue right after a Next does not keep Den on the old track.

    :param presses: How often Next is pressed. The second press in a row waits for a moment.
    """
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    monkeypatch.setattr(queues, "_default_enqueue_option", lambda *_: QueueOption.ADD)
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    steps = [await scenario.command(queues.next(den_id)) for _ in range(presses)]
    media = [THIRD_TRACK_URI, ALBUM_URI] if request_adds == "once looked up" else [THIRD_TRACK_URI]
    option = QueueOption.ADD if request_adds == "add" else None
    add = await scenario.command(queues.play_media(den_id, [*media], option))
    await scenario.advance(2 * LOAD_TIME)
    await asyncio.gather(*steps)
    await add
    assert _started(scenario, den, den_id) == [presses]
    state, items = _plays(scenario, den_id)
    assert state == PlaybackState.PLAYING
    assert items.count(THIRD_TRACK_URI) == 2


@pytest.mark.parametrize("default", [QueueOption.PLAY, QueueOption.REPLACE])
async def test_a_request_takes_the_place_of_a_next_once_it_is_looked_up(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, default: QueueOption
) -> None:
    """A pick that is only known to play after its lookup plays instead of a Next that waits."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    monkeypatch.setattr(queues, "_default_enqueue_option", lambda *_: default)
    den.commands.clear()
    await queues.next(den_id)
    # the second press in a row waits for a moment
    await queues.next(den_id)
    pick = await scenario.command(queues.play_media(den_id, [FOURTH_TRACK_URI, ALBUM_URI]))
    await scenario.advance(LOAD_TIME)
    await pick
    assert _played(den) == [FOURTH_TRACK_URI]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


@pytest.mark.parametrize("paused", ["while it plays", "while a track loads"])
async def test_the_end_of_a_long_pause_leaves_a_track_alone_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, paused: str
) -> None:
    """A track picked just before a paused speaker is stopped for its long pause still plays."""
    den, den_id, _queue, play = await _loading(scenario, monkeypatch)
    queues = scenario.mass.player_queues
    if paused == "while it plays":
        await scenario.advance(LOAD_TIME)
    await scenario.mass.players.cmd_pause(den_id)
    await play
    den.commands.clear()
    await scenario.advance(queues.pause_timeout - LOAD_TIME / 2)
    assert _plays(scenario, den_id)[0] == PlaybackState.PAUSED
    pick = await scenario.command(queues.play_index(den_id, 1))
    await scenario.advance(LOAD_TIME + 1)
    await pick
    assert _started(scenario, den, den_id) == [1]
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


async def test_a_track_that_is_added_does_not_make_a_pause_last_longer(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused speaker is stopped for its long pause right after an add that took a while."""
    den, den_id, _shown = await _four_tracks(scenario)
    queues = scenario.mass.player_queues
    await scenario.mass.players.cmd_pause(den_id)
    await scenario.advance(queues.pause_timeout - LOAD_TIME / 4)
    assert _plays(scenario, den_id)[0] == PlaybackState.PAUSED
    den.commands.clear()
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME / 2)
    add = await scenario.command(queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD))
    await scenario.advance(LOAD_TIME / 2 + 1)
    await add
    assert _names(den) == ["stop"]
    assert _plays(scenario, den_id)[0] == PlaybackState.IDLE


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
@pytest.mark.parametrize("gone", ["disconnected", "removed", "provider"])
async def test_a_speaker_that_goes_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, gone: str, den_plays: bool
) -> None:
    """A track that loads for a speaker that is gone is given up without an error."""
    den, den_id, queue, play = await _loading(scenario, monkeypatch, den_plays=den_plays)
    if gone == "disconnected":
        await scenario.unregister(den)
    elif gone == "removed":
        await scenario.remove(den_id)
    else:
        await scenario.remove_provider(scenario.provider("sonos"))
    assert play.done()
    await scenario.advance(2 * LOAD_TIME)
    await play
    assert "play_media" not in _names(den)
    if gone == "disconnected" and not den_plays:
        await scenario.register(den)
        await scenario.idle()
        assert (queue.state, queue.current_index) == (PlaybackState.IDLE, 2)
        again = await scenario.command(scenario.mass.players.cmd_play(den_id))
        await scenario.advance(LOAD_TIME + 1)
        await again
        assert _started(scenario, den, den_id) == [2]


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
async def test_an_input_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, den_plays: bool
) -> None:
    """An input that is selected while a track loads plays at once, and that track never does."""
    den, den_id, queue, play = await _loading(scenario, monkeypatch, den_plays=den_plays)
    await scenario.report(
        den,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.SELECT_SOURCE},
        source_list=[PlayerSource(id="hdmi", name="HDMI")],
    )
    select = await scenario.command(scenario.mass.players.select_source(den_id, "hdmi"))
    await scenario.advance(6)
    assert select.done()
    await play
    await scenario.report(den, playback_state=PlaybackState.PLAYING)
    await scenario.advance(2 * LOAD_TIME)
    assert _names(den)[-1] == "select_source"
    assert "play_media" not in _names(den)
    assert (queue.active, queue.state) == (False, PlaybackState.IDLE)


@pytest.mark.parametrize("option", [None, QueueOption.REPLACE], ids=["by default", "replace"])
async def test_a_live_source_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, option: QueueOption | None
) -> None:
    """A live source that starts while a track loads plays at once, and that track never does."""
    den, den_id, _queue, play = await _loading(scenario, monkeypatch)
    LiveSource(scenario, monkeypatch)
    source = await scenario.command(
        scenario.mass.player_queues.play_media(den_id, SOURCE_URI, option)
    )
    await scenario.advance(6)
    assert source.done()
    await source
    await play
    assert scenario.mass.players.audio_sources.get(den_id) is not None
    await scenario.advance(2 * LOAD_TIME)
    assert _names(den).count("play_media") == 1


@pytest.mark.parametrize("halt", ["stop", "pause"])
async def test_a_halt_of_a_live_source_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str
) -> None:
    """A stop or a pause while Den plays a live source and a track loads leaves it silent."""
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await LiveSource(scenario, monkeypatch).play(den_id)
    await scenario.idle()
    queue = scenario.queue(den_id)
    assert queue is not None
    assert not queue.active
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 2))
    await scenario.advance(2)
    assert not play.done()

    halted = await scenario.command(
        players.cmd_stop(den_id) if halt == "stop" else players.cmd_pause(den_id)
    )
    assert halted.done()
    await scenario.advance(2 * LOAD_TIME)
    await play
    assert "play_media" not in _names(den)
    assert queue.current_index == 2
    # the audio that was prepared for the track is let go
    assert queues.queue_data(den_id).session_id is None


@pytest.mark.parametrize("start", ["play", "resume"])
async def test_a_stop_ends_a_play_of_a_paused_live_source_that_waits(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """A Play that waits for its turn does not play the live source on once it was stopped."""
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    live_source = LiveSource(scenario, monkeypatch)
    await live_source.play(den_id)
    await live_source.pause(den_id)
    await scenario.idle()
    _slow_requests(scenario, monkeypatch, "tracks", LOAD_TIME)
    den.commands.clear()
    pick = await scenario.command(queues.play_media(den_id, THIRD_TRACK_URI, QueueOption.PLAY))
    await scenario.advance(2)
    play = await scenario.command(
        players.cmd_play(den_id) if start == "play" else players.cmd_resume(den_id)
    )
    stop = await scenario.command(players.cmd_stop(den_id))
    await scenario.advance(2 * LOAD_TIME)
    await pick
    await play
    await stop
    live_source.provider.on_source_control.assert_not_awaited()
    assert "play_media" not in _names(den)


@pytest.mark.parametrize("newer", ["stop", "play media"])
async def test_a_command_on_the_leader_ends_a_pick_on_a_member_that_goes_to_it(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, newer: str
) -> None:
    """A track picked on Kitchen for all speakers of its group gives way to a command on Den."""
    _sonos, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.configure_player(kitchen_id, play_media_overrides_group=False)
    await players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.play(den_id)
    await scenario.idle()
    den.commands.clear()
    with monkeypatch.context() as slowed:
        _slow_requests(scenario, slowed, "item", LOAD_TIME)
        older = await scenario.command(queues.play_media(kitchen_id, THIRD_TRACK_URI))
    await scenario.advance(2)
    sent = await scenario.command(
        players.cmd_stop(den_id)
        if newer == "stop"
        else queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.PLAY)
    )
    await scenario.advance(2 * LOAD_TIME)
    await older
    await sent
    assert _played(den) == ([] if newer == "stop" else [OTHER_TRACK_URI])


@pytest.mark.parametrize("start", ["play", "resume", "queue resume"])
async def test_a_play_on_the_leader_leaves_a_pick_on_a_member_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """A track picked on Kitchen for its stopped group plays, also when Den is played meanwhile."""
    _sonos, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.configure_player(kitchen_id, play_media_overrides_group=False)
    await players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.play(den_id)
    await scenario.idle()
    await players.cmd_stop(den_id)
    await scenario.idle()
    den.commands.clear()
    with monkeypatch.context() as slowed:
        _slow_requests(scenario, slowed, "item", LOAD_TIME)
        pick = await scenario.command(queues.play_media(kitchen_id, THIRD_TRACK_URI))
    await scenario.advance(2)
    play = await scenario.command(
        {
            "play": lambda: players.cmd_play(den_id),
            "resume": lambda: players.cmd_resume(den_id),
            "queue resume": lambda: queues.resume(queues.queue_id_for(den_id)),
        }[start]()
    )
    await scenario.advance(2 * LOAD_TIME)
    await play
    await pick
    assert _played(den)[-1] == THIRD_TRACK_URI
    assert _plays(scenario, den_id)[0] == PlaybackState.PLAYING


@pytest.mark.parametrize("command", ["stop", "pause", "play index"])
async def test_a_command_on_a_speaker_that_gave_up_its_stream_leaves_the_track_that_took_it_alone(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Kitchen's track loads on once it took the only stream of its service from the paused Den."""
    _den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    scenario.expect_log("does not support enqueueing")
    await scenario.play(den_id)
    await scenario.idle()
    await players.cmd_pause(den_id)
    await scenario.idle()
    den_queue_id = queues.queue_id_for(den_id)
    load = queues._load_item

    async def _take_over_and_load(queue_item: QueueItem, **kwargs: Any) -> None:
        if queue_item.queue_id != den_queue_id:
            await queues.take_over_stream_slot("test", queue_item.queue_id)
            await asyncio.sleep(LOAD_TIME)
        await load(queue_item, **kwargs)

    monkeypatch.setattr(queues, "_stream_slot_to_take_over", lambda *_: den_queue_id)
    monkeypatch.setattr(queues, "_load_item", _take_over_and_load)
    kitchen.commands.clear()
    pick = await scenario.command(
        queues.play_media(kitchen_id, THIRD_TRACK_URI, QueueOption.REPLACE)
    )
    await scenario.advance(5)
    assert not pick.done()
    assert _plays(scenario, den_id)[0] == PlaybackState.IDLE
    sent = await scenario.command(
        {
            "stop": lambda: players.cmd_stop(den_id),
            "pause": lambda: players.cmd_pause(den_id),
            "play index": lambda: queues.play_index(den_id, 0),
        }[command]()
    )
    await scenario.advance(LOAD_TIME)
    await sent
    await pick
    assert _played(kitchen) == [THIRD_TRACK_URI]


@pytest.mark.parametrize("step", ["request", "track"])
@pytest.mark.parametrize("halt", ["stop", "pause", "play pause"])
async def test_a_halt_of_a_group_member_ends_the_track_it_loads_for_itself(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, halt: str, step: str
) -> None:
    """A track picked on Kitchen, which still plays along with Den, does not play after a halt."""
    _, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    scenario.expect_log("does not support enqueueing")
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.play(den_id)
    await scenario.idle()
    option = None
    if step == "request":
        # whether it plays on Kitchen itself depends on the default of the request
        _slow_requests(scenario, monkeypatch, "item", LOAD_TIME)
    else:
        _slow_lookups(scenario, monkeypatch, LOAD_TIME)
        option = QueueOption.REPLACE
    den.commands.clear()
    kitchen.commands.clear()
    play = await scenario.command(queues.play_media(kitchen_id, THIRD_TRACK_URI, option))
    await scenario.advance(2)
    assert not play.done()

    halted = await scenario.command(
        {
            "stop": players.cmd_stop,
            "pause": players.cmd_pause,
            "play pause": players.cmd_play_pause,
        }[halt](kitchen_id)
    )
    await scenario.advance(2 * LOAD_TIME)
    await play
    await halted
    assert "play_media" not in _names(kitchen) + _names(den)
    assert _plays(scenario, den_id)[0] != PlaybackState.PLAYING


@pytest.mark.parametrize("den_plays", [True, False], ids=["playing", "stopped"])
async def test_a_power_off_ends_a_track_that_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, den_plays: bool
) -> None:
    """Den goes off at once while a track loads, which never plays."""
    den, den_id, _shown = await _four_tracks(scenario)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await scenario.configure_player(den_id, power_control=PLAYER_CONTROL_FAKE)
    await players.cmd_power(den_id, True)
    if not den_plays:
        await queues.stop(den_id)
    await scenario.idle()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 2))
    await scenario.advance(2)
    assert not play.done()

    power_off = await scenario.command(players.cmd_power(den_id, False))
    assert power_off.done()
    await scenario.advance(2 * LOAD_TIME)
    await play
    assert "play_media" not in _names(den)
    state = scenario.player(den_id)
    assert state is not None
    assert state.powered is False
    assert queues.queue_data(den_id).session_id is None


async def test_a_queue_that_moves_to_a_speaker_ends_the_track_it_loads(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The music of Kitchen plays on Den without a wait for the track that Den still loads."""
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    scenario.expect_log("does not support enqueueing")
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD)
    await scenario.play(kitchen_id, THIRD_TRACK_URI)
    await scenario.idle()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 1))
    await scenario.advance(2)
    assert not play.done()

    move = await scenario.command(queues.transfer_queue(kitchen_id, den_id))
    assert play.done()
    await play
    await scenario.advance(LOAD_TIME + 1)
    await move
    await scenario.idle()
    assert _names(den).count("play_media") == 1
    assert _names(kitchen)[-1] == "stop"
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [THIRD_TRACK_URI])
    assert _plays(scenario, kitchen_id) == (PlaybackState.IDLE, [])


async def test_a_queue_that_moves_to_a_speaker_ends_a_pick_that_waits_on_it(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pick on Den that waits behind a track that loads does not play after the move."""
    den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    scenario.expect_log("does not support enqueueing")
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD)
    await queues.play_media(kitchen_id, THIRD_TRACK_URI, QueueOption.ADD)
    await scenario.idle()
    _slow_lookups(scenario, monkeypatch, LOAD_TIME)
    den.commands.clear()
    play = await scenario.command(queues.play_index(den_id, 1))
    await scenario.advance(2)
    _slow_requests(scenario, monkeypatch, "item", LOAD_TIME)
    waiting = await scenario.command(queues.play_media(den_id, [OTHER_TRACK_URI, ALBUM_URI]))
    await scenario.advance(2)
    assert not play.done()

    await queues.transfer_queue(kitchen_id, den_id, auto_play=False)
    await scenario.advance(4 * LOAD_TIME)
    await play
    await waiting
    assert "play_media" not in _names(den)
    assert _plays(scenario, den_id)[1] == [THIRD_TRACK_URI]
