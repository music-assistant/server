"""Moving the music of a player to another one: the two players swap their queues."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.dsp import DSPConfig
from music_assistant_models.enums import (
    EventType,
    IdentifierType,
    PlaybackState,
    QueueOption,
    RepeatMode,
)
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import CONF_PLAYER_QUEUE_IDS, CONF_PLAYERS
from music_assistant.controllers.player_queues.autoplay import AutoplayMode
from music_assistant.controllers.player_queues.constants import CONF_AUTOPLAY_MODE, REFILL_DELAY

from .harness import MUSIC_PROVIDER, TEST_TRACK_URI, Scenario
from .players import WEB_PLAYER
from .test_commands import OTHER_TRACK_URI, THIRD_TRACK_URI, _names, _plays, _slow, _two_speakers
from .test_grouping import (
    _group,
    _grouping_commands,
    _player_id,
    _report_releases_late,
    _speakers,
    _state,
    _stop,
)
from .test_paused_live_source import INSTANCE_ID, SOURCE_ID, LiveSource
from .test_paused_queue import SETTLE_SECONDS, TRACK_SECONDS

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

OFFICE = {
    IdentifierType.MAC_ADDRESS: "00:11:22:33:44:77",
    IdentifierType.IP_ADDRESS: "192.168.1.32",
}


async def test_a_move_swaps_the_queues_of_the_two_players(scenario: Scenario) -> None:
    """
    The player the music moves to holds the source's queue; the source holds the other, emptied.

    Each player keeps its own name and queue settings, and the source the repeat it showed. The
    target is a browser player without a stored config. After a restart, each player finds the
    queue it held, with its content.
    """
    den, den_id, _kitchen, _kitchen_id = await _two_speakers(scenario)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True, **WEB_PLAYER)
    await scenario.register(browser)
    await scenario.idle()
    browser_id = scenario.single_player(browser).player_id
    queues = scenario.mass.player_queues
    config = scenario.mass.config
    assert browser_id not in config.get(CONF_PLAYERS, {})
    den_queue_id, browser_queue_id = queues.queue_id_for(den_id), queues.queue_id_for(browser_id)
    await config.save_player_queue_config(
        den_queue_id, {CONF_AUTOPLAY_MODE: AutoplayMode.LIBRARY.value}
    )
    await scenario.play(den_id)
    await queues.set_repeat(den_id, RepeatMode.ALL)
    await queues.set_shuffle(browser_id, True)

    await queues.transfer_queue(den_id, browser_id)
    await scenario.idle()

    assert (queues.queue_id_for(browser_id), queues.queue_id_for(den_id)) == (
        den_queue_id,
        browser_queue_id,
    )
    assert (queues.player_id_for(den_queue_id), queues.player_id_for(browser_queue_id)) == (
        browser_id,
        den_id,
    )
    links = config.get(CONF_PLAYER_QUEUE_IDS)
    assert (links[den_id], links[browser_id]) == (browser_queue_id, den_queue_id)
    assert _plays(scenario, browser_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert _names(den)[-1] == "stop"
    for player_id, name in ((browser_id, "Web Browser"), (den_id, "Den")):
        queue = scenario.queue(player_id)
        assert queue is not None
        assert (queue.display_name, queue.repeat_mode, queue.shuffle_enabled) == (
            name,
            RepeatMode.ALL,
            False,
        )
    assert config.get_raw_player_queue_config_value(browser_queue_id, CONF_AUTOPLAY_MODE) == (
        AutoplayMode.LIBRARY.value
    )
    assert config.get_raw_player_queue_config_value(den_queue_id, CONF_AUTOPLAY_MODE) is None

    await scenario.restart()
    await scenario.idle()
    await scenario.register(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()

    queues = scenario.mass.player_queues
    assert (queues.queue_id_for(browser_id), queues.queue_id_for(den_id)) == (
        den_queue_id,
        browser_queue_id,
    )
    assert _plays(scenario, browser_id)[1] == [TEST_TRACK_URI]
    assert _plays(scenario, den_id)[1] == []
    assert scenario.mass.config.get_raw_player_queue_config_value(
        browser_queue_id, CONF_AUTOPLAY_MODE
    ) == (AutoplayMode.LIBRARY.value)


@pytest.mark.parametrize("second_target", ["Kitchen", "Office"])
async def test_a_second_move_of_the_same_music_finds_the_queue_the_first_one_emptied(
    scenario: Scenario, second_target: str
) -> None:
    """
    A move of Den's music sent while a first one still waits for Den to stop finds nothing.

    Once the first move is done, Den holds the emptied queue: the second move, to the same
    Kitchen or to Office, fails as there is nothing to move, and Kitchen plays the music on.

    :param second_target: The player the second move is sent to.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    sonos = scenario.provider("sonos")
    office = sonos.protocol("RINCON_OFFICE", "Office", identifiers=OFFICE)
    await scenario.register(office)
    await scenario.idle()
    office_id = scenario.single_player(office).player_id
    queues = scenario.mass.player_queues
    den_queue_id = queues.queue_id_for(den_id)
    await scenario.play(den_id)
    _slow(den, "stop", 40)
    first = await scenario.command(queues.transfer_queue(den_id, kitchen_id))
    second = await scenario.command(
        queues.transfer_queue(den_id, kitchen_id if second_target == "Kitchen" else office_id)
    )

    await scenario.advance(40)
    await first
    with pytest.raises(QueueEmpty):
        await second
    await scenario.idle()

    assert queues.queue_id_for(kitchen_id) == den_queue_id
    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert _plays(scenario, office_id) == (PlaybackState.IDLE, [])
    assert "play_media" not in _names(office)
    assert _names(kitchen).count("play_media") == 1


async def test_a_step_on_a_stopped_player_does_not_play_on_the_player_its_queue_moved_to(
    scenario: Scenario,
) -> None:
    """
    A Next on stopped Den that its music moves away from within a second plays nowhere.

    It comes soon after another one, so it plays its item after a second; by then Kitchen
    holds Den's queue, and stays stopped. What Kitchen reports afterwards reaches its queue.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await queues.play_media(den_id, [OTHER_TRACK_URI, THIRD_TRACK_URI], QueueOption.ADD)
    await queues.next(den_id)
    await scenario.advance(1)
    await queues.stop(den_id)
    await scenario.advance(1)
    await queues.next(den_id)
    await scenario.advance(0.5)
    assert _names(den)[-1] == "stop"

    await queues.transfer_queue(den_id, kitchen_id)
    await scenario.advance(2)

    assert "play_media" not in _names(kitchen)
    assert _plays(scenario, kitchen_id) == (
        PlaybackState.IDLE,
        [TEST_TRACK_URI, OTHER_TRACK_URI, THIRD_TRACK_URI],
    )
    queue = scenario.queue(kitchen_id)
    assert queue is not None
    assert queue.current_item is not None
    assert queue.current_item.uri == THIRD_TRACK_URI

    await scenario.report(kitchen, playback_state=PlaybackState.PAUSED)
    await scenario.idle()

    assert queue.state == PlaybackState.PAUSED


async def test_a_refill_of_the_target_that_ends_after_the_move_adds_nothing_to_the_source(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Autoplay tracks that Kitchen's own queue was still looking for do not land on Den.

    Kitchen plays its own track and Autoplay looks for what follows it, which takes a while.
    Meanwhile Den's music moves to Kitchen, and Den holds Kitchen's queue, emptied: the tracks
    found afterwards are not added to it.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    queues.set_autoplay(kitchen_id, True)
    kitchen_play = await scenario.command(queues.play_media(kitchen_id, OTHER_TRACK_URI))
    await scenario.advance(1)
    await kitchen_play
    found = asyncio.Event()
    looking = asyncio.Event()

    async def _slow_lookup(queue_id: str) -> None:
        looking.set()
        await found.wait()
        await queues.play_media(queue_id, THIRD_TRACK_URI, QueueOption.ADD)

    monkeypatch.setattr(queues, "_fill_autoplay_music_tracks", _slow_lookup)
    await scenario.advance(REFILL_DELAY + 1)
    assert looking.is_set()

    await queues.transfer_queue(den_id, kitchen_id)
    found.set()
    await scenario.idle()

    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])


async def test_a_move_ends_the_playback_of_a_source_that_went_idle_by_itself(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Den's playback that ended at the speaker, without a stop from the server, ends with a move.

    Its audio is released, and the queue arrives at Kitchen without that playback, so nothing
    that belonged to it acts on Kitchen.
    """
    den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await scenario.report(den, playback_state=PlaybackState.IDLE, current_media=None)
    await scenario.idle()
    den_queue_id = queues.queue_id_for(den_id)
    session_id = queues.queue_data(den_id).session_id
    assert session_id is not None
    audio_processing = scenario.mass.streams.audio_processing
    released: list[tuple[str, str | None]] = []
    clear = audio_processing.clear

    def _clear(queue_id: str, session_id: str | None = None) -> None:
        released.append((queue_id, session_id))
        clear(queue_id, session_id)

    monkeypatch.setattr(audio_processing, "clear", _clear)

    await queues.transfer_queue(den_id, kitchen_id)
    await scenario.idle()

    assert queues.queue_id_for(kitchen_id) == den_queue_id
    assert (den_queue_id, session_id) in released
    assert queues.queue_data(kitchen_id).session_id is None
    assert _plays(scenario, kitchen_id) == (PlaybackState.IDLE, [TEST_TRACK_URI])


@pytest.mark.parametrize("reported", ["before the move", "after the move"])
async def test_the_stop_of_the_source_shows_on_the_source_only(
    scenario: Scenario, reported: str
) -> None:
    """
    Den's stop is reported on Den, also when the speaker reports it only after the move.

    Kitchen holds the moved queue, stopped where Den was, and does not show Den's playback,
    also while Den still reports that it plays.

    :param reported: When the speaker reports that it stopped.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await scenario.advance(30)
    den_queue_id = queues.queue_id_for(den_id)
    if reported == "after the move":

        async def _stop_reported_later() -> None:
            den.commands.append(("stop",))

        den.stop = _stop_reported_later  # type: ignore[method-assign]

    await queues.transfer_queue(den_id, kitchen_id, auto_play=False)
    await scenario.settle()
    target = scenario.queue(kitchen_id)
    assert target is not None
    assert target.state == PlaybackState.IDLE
    if reported == "after the move":
        await scenario.report(den, playback_state=PlaybackState.IDLE, current_media=None)
    await scenario.idle()

    assert target.queue_id == den_queue_id
    assert target.state == PlaybackState.IDLE
    assert target.resume_pos == 30
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert "play_media" not in _names(kitchen)


async def test_music_added_to_the_emptied_queue_starts_from_its_beginning(
    scenario: Scenario,
) -> None:
    """
    Den gets Kitchen's queue empty: a track added and played there starts at 0 s.

    Kitchen was half way into a track of its own, and nothing of that track is left in the
    queue Den holds now, also not as a track Autoplay follows up on.
    """
    _den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    kitchen_play = await scenario.command(queues.play_media(kitchen_id, THIRD_TRACK_URI))
    await scenario.advance(30)
    await kitchen_play
    await queues.stop(kitchen_id)

    await queues.transfer_queue(den_id, kitchen_id)
    await queues.play_media(den_id, OTHER_TRACK_URI, QueueOption.ADD)
    play = await scenario.command(queues.play(den_id))
    await scenario.advance(1)
    await play

    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.elapsed_time < 2
    await scenario.idle()
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [OTHER_TRACK_URI])
    assert [item.uri for item in queues.queue_data(den_id).enqueued_media_items] == [
        OTHER_TRACK_URI
    ]
    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert "play_media" in _names(kitchen)


async def test_a_listener_sees_both_queues_complete_at_the_first_event_of_a_move(
    scenario: Scenario,
) -> None:
    """
    A listener inside the server reads both players' queues as they end up, from the first event.

    Den plays with repeat on, Kitchen had shuffle on. At the first queue event that shows
    the swap, both queues already hold their final content and play settings, and the last item
    a client can no longer move.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await queues.set_repeat(den_id, RepeatMode.ALL)
    await queues.set_shuffle(kitchen_id, True)
    den_queue_id = queues.queue_id_for(den_id)
    seen: list[tuple[Any, ...]] = []

    def _both_queues() -> tuple[Any, ...]:
        state: list[Any] = [queues.queue_id_for(kitchen_id), queues.queue_id_for(den_id)]
        for player_id in (kitchen_id, den_id):
            queue = scenario.queue(player_id)
            assert queue is not None
            state += [
                [item.uri for item in queues.items(player_id)],
                queue.current_item.uri if queue.current_item else None,
                queue.repeat_mode,
                queue.shuffle_enabled,
                queue.display_name,
                queue.last_locked_index,
            ]
        return tuple(state)

    async def _listen(_event: MassEvent) -> None:
        seen.append(_both_queues())

    unsubscribe = scenario.mass.subscribe(
        _listen, (EventType.QUEUE_UPDATED, EventType.QUEUE_ITEMS_UPDATED)
    )
    await queues.transfer_queue(den_id, kitchen_id, auto_play=False)
    unsubscribe()

    swapped = [state for state in seen if state[0] == den_queue_id]
    assert swapped
    assert swapped[0] == _both_queues()
    assert swapped[0][2:8] == (
        [TEST_TRACK_URI],
        TEST_TRACK_URI,
        RepeatMode.ALL,
        False,
        "Kitchen",
        0,
    )
    assert swapped[0][8:] == ([], None, RepeatMode.ALL, False, "Den", None)


async def test_each_player_names_its_own_queue_as_its_source_after_a_move(
    scenario: Scenario,
) -> None:
    """
    Right after the move, Den names the queue it holds now as its source, not the moved one.

    Kitchen names the moved queue, which is its own now.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    den_queue_id = queues.queue_id_for(den_id)

    await queues.transfer_queue(den_id, kitchen_id, auto_play=False)
    await scenario.settle()

    assert queues.queue_id_for(kitchen_id) == den_queue_id
    for player_id in (den_id, kitchen_id):
        state = scenario.player(player_id)
        sent = scenario.player_as_sent(player_id)
        assert state is not None
        assert sent is not None
        assert state.active_source == queues.queue_id_for(player_id)
        assert sent.active_source == player_id


@pytest.mark.parametrize("auto_play", [False, True])
async def test_a_restart_for_the_dsp_of_the_leader_does_not_start_the_music_moved_to_its_follower(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, auto_play: bool
) -> None:
    """
    Den leads Kitchen with DSP on, and its music moves to Kitchen, which leaves Den on its own.

    Den on its own applies its DSP anew, which restarts what Den plays. That restart does not
    start the music that moved to Kitchen: without a start asked for Kitchen stays stopped, with
    one Kitchen plays the music once.

    :param auto_play: Whether the move asks Kitchen to play.
    """
    _, (den, kitchen) = await _speakers(scenario, "Den", "Kitchen")
    den_id, kitchen_id = _player_id(scenario, den), _player_id(scenario, kitchen)
    await scenario.mass.config.save_dsp_config(den_id, DSPConfig(enabled=True))
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()
    await scenario.play(den_id)
    queues = scenario.mass.player_queues
    den_queue_id = queues.queue_id_for(den_id)
    players = scenario.mass.players
    restarts: list[tuple[str, str]] = []
    restart = players._resume_queue_after_dsp_change

    async def _record_restart(
        player_id: str, queue_id: str, restarted: asyncio.Future[float]
    ) -> None:
        restarts.append((player_id, queue_id))
        await restart(player_id, queue_id, restarted)

    monkeypatch.setattr(players, "_resume_queue_after_dsp_change", _record_restart)

    await queues.transfer_queue(den_id, kitchen_id, auto_play=auto_play)
    await scenario.idle()

    assert restarts == [(den_id, den_queue_id)]
    assert queues.queue_id_for(kitchen_id) == den_queue_id
    assert _names(kitchen).count("play_media") == (1 if auto_play else 0)
    assert _plays(scenario, kitchen_id) == (
        PlaybackState.PLAYING if auto_play else PlaybackState.IDLE,
        [TEST_TRACK_URI],
    )
    assert _names(den).count("play_media") == 1


async def test_a_play_on_a_former_member_of_a_moved_group_does_not_play_on_the_target(
    scenario: Scenario,
) -> None:
    """
    A play on Kitchen right after the music of its universal group moved to Den does not reach Den.

    Kitchen and Office played the group's music, and are on their own once it moves to Den.
    For a few seconds after it stopped, Kitchen would still name the group's queue as its source;
    a play on Kitchen in that time does not start Den again, but finds Kitchen's own queue empty.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, s) for s in (kitchen, office, den))
    group_id = await _group(scenario, "universal_group", kitchen_id, office_id)
    await scenario.play(group_id)
    queues = scenario.mass.player_queues
    group_queue_id = queues.queue_id_for(group_id)

    await queues.transfer_queue(group_id, den_id)
    await scenario.advance(1)
    play = await scenario.command(scenario.mass.players.cmd_play(kitchen_id))
    await scenario.advance(1)

    assert queues.queue_id_for(den_id) == group_queue_id
    assert _names(den).count("play_media") == 1
    with pytest.raises(QueueEmpty):
        await play
    await scenario.idle()
    assert _plays(scenario, den_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, kitchen_id) == (PlaybackState.IDLE, [])


async def test_a_target_that_plays_a_live_source_during_a_move_plays_the_moved_music_after_it(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Kitchen plays a live source while Den's paused music moves to it, and plays that music after.

    The move starts nothing, so the live source plays on. Right after it ended, a play on Kitchen
    resumes the moved music where Den paused it, not the queue Kitchen held before the move.
    """
    live_source = LiveSource(scenario, monkeypatch)
    _den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await scenario.advance(15)
    await queues.pause(den_id)
    await scenario.advance(1)
    await live_source.play(kitchen_id)
    den_queue_id = queues.queue_id_for(den_id)

    await queues.transfer_queue(den_id, kitchen_id)
    await scenario.advance(1)
    players = scenario.mass.players
    session = players.audio_sources.get(kitchen_id)
    assert session is not None
    await players.deselect_source(
        kitchen_id,
        stop_playback=True,
        provider_instance_id=INSTANCE_ID,
        source_id=SOURCE_ID,
        playback_session_id=session.playback_session_id,
    )
    await scenario.advance(1)
    kitchen.commands.clear()

    await players.cmd_play(kitchen_id)
    await scenario.advance(1)

    assert queues.queue_id_for(kitchen_id) == den_queue_id
    assert _names(kitchen).count("play_media") == 1
    queue = scenario.queue(kitchen_id)
    assert queue is not None
    assert queue.state == PlaybackState.PLAYING
    assert queue.current_item is not None
    assert queue.current_item.uri == TEST_TRACK_URI
    assert 15 <= queue.elapsed_time < 17
    await scenario.idle()


async def test_music_found_for_a_queue_that_played_to_its_end_does_not_start_where_it_moved_to(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Den played its last track to its end, and its music moves to Kitchen without a start.

    Autoplay still looked for what follows that track. What it finds lands on the queue Kitchen
    holds now, and Kitchen stays stopped: the end of Den's playback does not play it on.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    found = asyncio.Event()
    looking = asyncio.Event()

    async def _slow_lookup(queue_id: str) -> None:
        looking.set()
        await found.wait()
        await queues.play_media(queue_id, THIRD_TRACK_URI, QueueOption.ADD)

    monkeypatch.setattr(queues, "_fill_autoplay_music_tracks", _slow_lookup)
    await scenario.play(den_id)
    queues.set_autoplay(den_id, True)
    queue = scenario.queue(den_id)
    assert queue is not None
    assert queue.current_item is not None
    queues.mark_item_served(queue.queue_id, queue.current_item.queue_item_id)
    await scenario.report(den, elapsed_time=0, elapsed_time_last_updated=scenario.wall_time())
    await scenario.advance(TRACK_SECONDS)
    assert looking.is_set()
    await scenario.report(den, playback_state=PlaybackState.IDLE, current_media=None)
    for _ in range(16):
        if queue.state == PlaybackState.IDLE:
            break
        # the queue follows its player with a short delay
        await scenario.advance(0.125)
    assert queue.state == PlaybackState.IDLE

    await queues.transfer_queue(den_id, kitchen_id, auto_play=False)
    found.set()
    await scenario.advance(SETTLE_SECONDS + 1)

    assert "play_media" not in _names(kitchen)
    await scenario.idle()
    state, uris = _plays(scenario, kitchen_id)
    assert state == PlaybackState.IDLE
    assert set(uris) == {TEST_TRACK_URI, THIRD_TRACK_URI}
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])


@pytest.mark.parametrize("track_seconds", [22, TRACK_SECONDS])
async def test_a_paused_track_that_moves_without_a_start_is_reported_on_its_source_only(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, track_seconds: int
) -> None:
    """
    Den paused its track at 15 s, and its music moves to Kitchen without a start.

    Den's play of the track is reported, as played and to the music provider that streamed it.
    Nothing reports a play of it on Kitchen, which played none of it, also for a track shorter
    than the interval of the reports, which is reported after a pause too.

    :param track_seconds: How long the track lasts.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    played: list[str | None] = []
    reported: list[str | None] = []

    async def _on_played(event: MassEvent) -> None:
        played.append(event.data.player_id)

    async def _on_playback_progress(
        report: MediaItemPlaybackProgressReport, _item_id: str, _state: PlaybackState
    ) -> None:
        reported.append(report.player_id)

    unsubscribe = scenario.mass.subscribe(_on_played, EventType.MEDIA_ITEM_PLAYED)
    monkeypatch.setattr(
        scenario.mass.get_provider(MUSIC_PROVIDER), "on_playback_progress", _on_playback_progress
    )
    queue = scenario.queue(den_id)
    assert queue is not None
    item = queue.current_item
    assert item is not None
    assert item.streamdetails is not None
    item.duration = item.streamdetails.duration = track_seconds
    queues.mark_item_served(queue.queue_id, item.queue_item_id)
    await scenario.advance(15)
    await queues.pause(den_id)
    await scenario.advance(1)

    await queues.transfer_queue(den_id, kitchen_id)
    await scenario.idle()
    unsubscribe()

    assert set(played) == {den_id}
    assert set(reported) == {den_id}


@pytest.mark.parametrize("named_by", ["its player", "its own id"])
async def test_the_queue_of_another_player_selected_as_its_source_moves_to_the_player(
    scenario: Scenario, named_by: str
) -> None:
    """
    Kitchen selects the queue of Den as its source: Den's music moves to Kitchen and plays on.

    Den played its track for 20 s. Kitchen plays it on from there, Den is stopped with an empty
    queue, and each player names its own queue as its source.

    :param named_by: Whether the source names Den's queue by the id of Den or of the queue.
    """
    _den, den_id, _kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(den_id)
    await scenario.advance(20)
    den_queue_id = queues.queue_id_for(den_id)
    den_queue = scenario.queue(den_queue_id)
    assert den_queue is not None
    position = int(den_queue.corrected_elapsed_time)
    assert position >= 20

    await scenario.mass.players.select_source(
        kitchen_id, den_id if named_by == "its player" else den_queue_id
    )
    await scenario.idle()

    assert queues.queue_id_for(kitchen_id) == den_queue_id
    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    moved = scenario.queue(queues.queue_id_for(kitchen_id))
    assert moved is not None
    assert moved.current_item is not None
    assert moved.current_item.streamdetails is not None
    assert moved.current_item.streamdetails.seek_position == position
    for player_id in (den_id, kitchen_id):
        state = scenario.player(player_id)
        sent = scenario.player_as_sent(player_id)
        assert state is not None
        assert sent is not None
        assert state.active_source == queues.queue_id_for(player_id)
        assert sent.active_source == player_id


async def test_an_empty_queue_of_another_player_selected_as_its_source_moves_nothing(
    scenario: Scenario,
) -> None:
    """
    Kitchen plays and selects the empty queue of Den as its source: the selection fails.

    Each player keeps its queue, Kitchen plays its track on and names its own queue as its
    source, and neither speaker gets a command.
    """
    den, den_id, kitchen, kitchen_id = await _two_speakers(scenario)
    queues = scenario.mass.player_queues
    await scenario.play(kitchen_id)
    den_queue_id, kitchen_queue_id = queues.queue_id_for(den_id), queues.queue_id_for(kitchen_id)
    den.commands.clear()
    kitchen.commands.clear()

    with pytest.raises(QueueEmpty):
        await scenario.mass.players.select_source(kitchen_id, den_id)
    await scenario.idle()

    assert (queues.queue_id_for(den_id), queues.queue_id_for(kitchen_id)) == (
        den_queue_id,
        kitchen_queue_id,
    )
    assert _plays(scenario, kitchen_id) == (PlaybackState.PLAYING, [TEST_TRACK_URI])
    assert _plays(scenario, den_id) == (PlaybackState.IDLE, [])
    assert (_names(den), _names(kitchen)) == ([], [])
    state = scenario.player(kitchen_id)
    assert state is not None
    assert state.active_source == kitchen_queue_id


@pytest.mark.parametrize("dynamic", [False, True], ids=["fixed", "dynamic"])
@pytest.mark.parametrize(
    ("target_names", "reported"),
    [
        (("Kitchen", "Office", "Den", "Living"), "one by one"),
        (("Living", "Kitchen", "Office", "Den"), "one by one"),
        (("Living", "Kitchen", "Office", "Den"), "at once"),
    ],
    ids=["same_leader_late", "new_leader_late", "new_leader_at_once"],
)
async def test_a_move_between_sync_groups_that_share_speakers_plays_on_all_of_the_target(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    target_names: tuple[str, ...],
    reported: str,
    dynamic: bool,
) -> None:
    """
    The music of a sync group that Kitchen leads moves to one that shares its speakers.

    The leader of the target gets all other members in one command, so no speaker is left out
    or joins later.

    :param target_names: The speakers of the target, its leader first.
    :param reported: When Kitchen reports that it let go of the members of the source.
    :param dynamic: Whether the members of the two groups can change.
    """
    names = ("Kitchen", "Office", "Den", "Living")
    _, speakers = await _speakers(scenario, *names)
    by_name = dict(zip(names, speakers, strict=True))
    ids = {name: _player_id(scenario, speaker) for name, speaker in by_name.items()}
    source_id = await _group(
        scenario, "sync_group", *(ids[name] for name in names[:3]), dynamic=dynamic
    )
    target_id = await _group(
        scenario, "sync_group", *(ids[name] for name in target_names), dynamic=dynamic
    )
    await scenario.play(source_id)
    await scenario.idle()
    if reported == "one by one":
        _report_releases_late(scenario, monkeypatch, by_name["Kitchen"], interval=0.1)

    move = await scenario.command(scenario.mass.player_queues.transfer_queue(source_id, target_id))
    await scenario.idle()
    await move

    leader_name, *member_names = target_names
    target_ids = [ids[name] for name in target_names]
    assert _state(scenario, target_id).group_members == target_ids
    assert _state(scenario, target_id).playback_state == PlaybackState.PLAYING
    assert [_state(scenario, x).synced_to for x in target_ids[1:]] == [ids[leader_name]] * 3
    assert _grouping_commands(by_name[leader_name])[-1] == (
        "set_members",
        [by_name[name].protocol_id for name in member_names],
        None,
    )
    await _stop(scenario, target_id)
