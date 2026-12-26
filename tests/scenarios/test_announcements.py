"""Who an announcement plays on, and what plays on after it."""

from __future__ import annotations

import asyncio
from collections import Counter
from itertools import groupby
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import (
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    SleepTimerMode,
)
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import PlayerSource

from music_assistant.controllers.streams.announcements import AnnouncementRender
from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context

from .harness import DEFAULT_FEATURES
from .test_group_power_on import _announce, _clips_play_out, _rendered_clip
from .test_grouping import (
    _device,
    _fixed_group_without_a_member,
    _group,
    _player_id,
    _speakers,
    _state,
    _stop,
)
from .test_paused_live_source import SOURCE_ID, SOURCE_URI, LiveSource
from .test_paused_queue import PLAYED_SECONDS, _play_in_flow_mode, _speaker
from .test_queue_paused_by_a_stop import _watch_queue_states

if TYPE_CHECKING:
    from music_assistant_models.player import PlayerMedia

    from .harness import FakeProtocol, Scenario


def _commands(speaker: FakeProtocol) -> list[tuple[object, ...]]:
    """Return the playback and grouping commands a speaker received, what it played by type."""
    return [
        (command[0], command[1].media_type) if command[0] == "play_media" else command
        for command in speaker.commands
        if command[0] in ("play_media", "stop", "set_members")
    ]


async def test_an_announcement_to_a_leader_plays_on_the_leader_alone(scenario: Scenario) -> None:
    """
    An announcement to a player that leads others plays on that player alone.

    Kitchen leads Office and plays. The announcement to Kitchen stops the group and takes
    Office off Kitchen, so only Kitchen plays the clip. Office joins Kitchen again after it,
    and the group plays on, on both.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()
    await scenario.play(kitchen_id)
    kitchen.commands.clear()

    await _announce(scenario, kitchen_id, None, [kitchen, office])
    await scenario.idle()

    assert _commands(kitchen) == [
        ("stop",),
        ("set_members", None, ["sonos_office"]),
        ("play_media", MediaType.ANNOUNCEMENT),
        ("stop",),
        ("set_members", ["sonos_office"], None),
        ("play_media", MediaType.TRACK),
    ]
    assert _commands(office) == []
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, office_id]
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, kitchen_id)


async def test_an_announcement_to_a_member_that_dropped_off_leaves_its_group_playing(
    scenario: Scenario,
) -> None:
    """
    An announcement to a member of a fixed group that fell out of it plays on that member.

    Kitchen leads the group and plays on meanwhile, and takes Office back after the clip.
    """
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    office_id = _player_id(scenario, office)
    office.commands.clear()

    await _announce(scenario, office_id, None, [office])

    assert _commands(office) == [("play_media", MediaType.ANNOUNCEMENT), ("stop",)]
    assert _commands(kitchen) == []
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await scenario.report(kitchen, volume_level=20)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_an_announcement_to_a_member_of_a_fixed_group_leaves_the_group_playing(
    scenario: Scenario, group_type: str
) -> None:
    """
    An announcement to a member of a group with fixed members plays on that member alone.

    Downstairs, a group of Kitchen, Office and Den with a fixed member list, plays. The
    announcement to Office takes Office out of the playback of the group for the clip while
    Kitchen and Den play on, and puts it back afterwards. Downstairs plays all along.

    :param group_type: ``"sync_group"`` (led by Kitchen) or ``"universal_group"``.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen, office, den = speakers
    player_ids = [_player_id(scenario, speaker) for speaker in speakers]
    office_id = player_ids[1]
    group_id = await _group(scenario, group_type, *player_ids, dynamic=False)
    await scenario.play(group_id)
    await scenario.idle()
    for speaker in speakers:
        speaker.commands.clear()
    scenario.clear_events()

    await _announce(scenario, office_id, group_id, speakers)
    await scenario.idle()

    assert {state.playback_state for state in scenario.player_updates(group_id)} <= {
        PlaybackState.PLAYING
    }
    assert _commands(den) == []
    if group_type == "sync_group":
        assert _commands(kitchen) == [
            ("set_members", None, ["sonos_office"]),
            ("set_members", ["sonos_office"], None),
        ]
        assert _commands(office) == [("play_media", MediaType.ANNOUNCEMENT), ("stop",)]
        assert _state(scenario, office_id).synced_to == player_ids[0]
    else:
        assert _commands(kitchen) == []
        assert _commands(office) == [
            ("stop",),
            ("play_media", MediaType.ANNOUNCEMENT),
            ("stop",),
            ("play_media", MediaType.FLOW_STREAM),
        ]
    assert _state(scenario, office_id).active_group == group_id
    assert sorted(_state(scenario, group_id).group_members) == sorted(player_ids)
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_member_of_a_fixed_group_returns_to_it_after_an_announcement_that_failed(
    scenario: Scenario, group_type: str
) -> None:
    """
    A member that a fixed group let out for an announcement returns to it when the clip fails.

    :param group_type: ``"sync_group"`` (led by Kitchen) or ``"universal_group"``.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    office, den = speakers[1:]
    player_ids = [_player_id(scenario, speaker) for speaker in speakers]
    office_id = player_ids[1]
    group_id = await _group(scenario, group_type, *player_ids, dynamic=False)
    await scenario.play(group_id)
    await scenario.idle()
    den.commands.clear()
    play_media = office.play_media

    async def _refuse_the_clip(media: PlayerMedia) -> None:
        if media.media_type == MediaType.ANNOUNCEMENT:
            raise PlayerCommandFailed("The speaker refuses the clip")
        await play_media(media)

    with (
        patch.object(AnnouncementRender, "_render", new=_rendered_clip),
        patch.object(office, "play_media", side_effect=_refuse_the_clip),
    ):
        clip = await scenario.command(
            scenario.mass.players.play_announcement(
                office_id, url="http://clip.invalid/announcement.wav", pre_announce=False
            )
        )
        await scenario.advance(20)
        with pytest.raises(PlayerCommandFailed):
            await clip
    await scenario.idle()

    assert _commands(den) == []
    assert _state(scenario, office_id).active_group == group_id
    if group_type == "sync_group":
        assert _state(scenario, office_id).synced_to == player_ids[0]
    else:
        assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_universal_group_stops_for_an_announcement_to_its_only_member_that_plays(
    scenario: Scenario,
) -> None:
    """
    A universal group that can not play on without the announced member stops for the clip.

    Downstairs, a universal group of Kitchen and Office with a fixed member list, plays, but
    Kitchen was stopped on the speaker itself, so only Office plays it. The announcement to
    Office stops Downstairs for the clip, and Downstairs plays again afterwards, on both.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office")
    kitchen, office = speakers
    kitchen_id, office_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "universal_group", kitchen_id, office_id, dynamic=False)
    await scenario.play(group_id)
    await scenario.idle()
    await scenario.report(kitchen, playback_state=PlaybackState.IDLE)
    await scenario.idle()
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    for speaker in speakers:
        speaker.commands.clear()

    await _announce(scenario, office_id, group_id, speakers)
    await scenario.idle()

    assert _commands(office) == [
        ("stop",),
        ("play_media", MediaType.ANNOUNCEMENT),
        ("stop",),
        ("play_media", MediaType.FLOW_STREAM),
    ]
    assert _commands(kitchen) == [("play_media", MediaType.FLOW_STREAM)]
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_queue_paused_before_an_announcement_plays_on_from_its_pause(
    scenario: Scenario,
) -> None:
    """After the announcement the paused queue follows its idle player and resumes where it was."""
    speaker, player_id = await _speaker(scenario, can_pause=True)
    await _play_in_flow_mode(scenario, speaker, player_id)
    await scenario.advance(PLAYED_SECONDS)
    await scenario.mass.players.cmd_pause(player_id)
    await scenario.advance(1)

    await _announce(scenario, player_id, None, [speaker])
    await scenario.advance(1)

    queue = scenario.queue(player_id)
    assert queue is not None
    assert queue.state == PlaybackState.IDLE
    assert queue.resume_pos == PLAYED_SECONDS
    speaker.commands.clear()
    await scenario.mass.players.cmd_play(player_id)
    await scenario.settle()
    # the speaker has no stream to unpause, so the queue starts it again at its pause
    assert [x[0] for x in speaker.commands if x[0] in ("play", "play_media")] == ["play_media"]
    queue = scenario.queue(player_id)
    assert queue is not None
    assert queue.state == PlaybackState.PLAYING
    assert queue.elapsed_time == pytest.approx(PLAYED_SECONDS, abs=1)


async def test_a_player_stays_playing_while_its_music_starts_again_after_an_announcement(
    scenario: Scenario,
) -> None:
    """
    A playing player and its queue stay playing until the music plays again after the clip.

    Kitchen has a sleep timer to the end of its track and takes a second and a half to start
    the music again after the announcement. Clients see neither the player nor its queue leave
    playing in the meantime, and the sleep timer stays set.
    """
    speaker, player_id = await _speaker(scenario, can_pause=True)
    await _play_in_flow_mode(scenario, speaker, player_id)
    await scenario.advance(PLAYED_SECONDS)
    scenario.mass.players.set_sleep_timer(player_id, mode=SleepTimerMode.END_OF_ITEM)
    await scenario.advance(1)
    play_media = speaker.play_media

    async def _start_music_slowly(media: PlayerMedia) -> None:
        if media.media_type == MediaType.ANNOUNCEMENT:
            await play_media(media)
            return
        speaker.commands.append(("play_media", media))
        asyncio.get_running_loop().call_later(
            1.5,
            lambda: speaker._apply(
                "started",
                playback_state=PlaybackState.PLAYING,
                current_media=media,
                elapsed_time=0,
                elapsed_time_last_updated=scenario.wall_time(),
            ),
        )

    scenario.clear_events()
    queue_states = _watch_queue_states(scenario, player_id)
    with patch.object(speaker, "play_media", side_effect=_start_music_slowly):
        await _announce(scenario, player_id, None, [speaker])
        await scenario.advance(5)

    player_states = {state.playback_state for state in scenario.player_updates(player_id)}
    assert player_states <= {PlaybackState.PLAYING}
    assert set(queue_states()) <= {PlaybackState.PLAYING}
    assert _state(scenario, player_id).sleep_timer_mode == SleepTimerMode.END_OF_ITEM


@pytest.mark.parametrize("playing", ["Kitchen", "Office", "Kitchen and Office"])
@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_the_members_of_an_idle_group_play_their_own_music_on_after_its_announcement(
    scenario: Scenario, group_type: str, playing: str
) -> None:
    """
    A member that plays its own music stops for an announcement to its idle group and plays on.

    Downstairs, a group of Kitchen and Office, plays nothing. What a member plays itself stops
    for the clip and continues after it where it was, with its sleep timer. A member that
    played nothing stays idle, and so does Downstairs.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param playing: The members that play their own music.
    """
    names = ("Kitchen", "Office")
    _, speakers = await _speakers(scenario, *names)
    player_ids = [_player_id(scenario, speaker) for speaker in speakers]
    group_id = await _group(scenario, group_type, *player_ids)
    busy = [player_ids[names.index(name)] for name in names if name in playing]
    for player_id in busy:
        await scenario.play(player_id)
        scenario.mass.players.set_sleep_timer(player_id, mode=SleepTimerMode.END_OF_ITEM)
    # longer than it plays after the clip, so music that starts over does not get this far again
    await scenario.advance(20)
    played = {player_id: _elapsed(scenario, player_id) for player_id in busy}
    for speaker in speakers:
        speaker.commands.clear()

    announced_at = scenario.wall_time()
    await _announce(scenario, group_id, group_id, speakers)

    for speaker, player_id in zip(speakers, player_ids, strict=True):
        state = _state(scenario, player_id)
        assert (state.active_group, state.synced_to) == (None, None)
        if player_id not in busy:
            assert state.playback_state == PlaybackState.IDLE
            continue
        assert _commands(speaker)[0] == ("stop",)
        assert _commands(speaker)[-1] == ("play_media", MediaType.TRACK)
        assert state.playback_state == PlaybackState.PLAYING
        assert state.sleep_timer_mode == SleepTimerMode.END_OF_ITEM
        # it missed the seconds the clip took, and no more than that
        elapsed = _elapsed(scenario, player_id)
        assert played[player_id] < elapsed
        assert elapsed < played[player_id] + scenario.wall_time() - announced_at
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    for player_id in busy:
        await _stop(scenario, player_id)


async def test_the_members_of_an_idle_group_play_on_after_its_announcement_failed(
    scenario: Scenario,
) -> None:
    """The music that a member played itself continues when the clip to its idle group fails."""
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    office_id = _player_id(scenario, office)
    group_id = await _group(scenario, "sync_group", _player_id(scenario, kitchen), office_id)
    await scenario.play(office_id)
    await scenario.idle()
    office.commands.clear()
    clip_refused = AsyncMock(side_effect=PlayerCommandFailed("The speaker refuses the clip"))

    with (
        patch.object(AnnouncementRender, "_render", new=_rendered_clip),
        patch.object(kitchen, "play_media", new=clip_refused),
    ):
        clip = await scenario.command(
            scenario.mass.players.play_announcement(
                group_id, url="http://clip.invalid/announcement.wav", pre_announce=False
            )
        )
        await scenario.advance(20)
        with pytest.raises(PlayerCommandFailed):
            await clip

    clip_refused.assert_awaited_once()
    assert _commands(office) == [("stop",), ("play_media", MediaType.TRACK)]
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, office_id)


@pytest.mark.parametrize("leader", ["Kitchen", "Office", "Den"])
@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_member_of_an_idle_group_plays_on_with_the_player_it_was_grouped_with(
    scenario: Scenario, group_type: str, leader: str
) -> None:
    """
    An announcement to an idle group leaves its members grouped as they were.

    Downstairs, a group of Kitchen and Office, plays nothing. Its members were grouped by hand,
    with each other or Office with Den, and play. They play on in that same group after the
    clip, and Den plays all along: only Office leaves it for the clip.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param leader: The speaker that leads what plays: Kitchen leads Office, Office leads
        Kitchen, or Den, which is not in Downstairs, leads Office.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, group_type, kitchen_id, office_id)
    leader_id = {"Kitchen": kitchen_id, "Office": office_id, "Den": den_id}[leader]
    follower_id = kitchen_id if leader == "Office" else office_id
    await scenario.mass.players.cmd_set_members(leader_id, player_ids_to_add=[follower_id])
    await scenario.idle()
    await scenario.play(leader_id)
    follower = next(x for x in speakers if _player_id(scenario, x) == follower_id)
    # it plays on for a moment after it was taken off its leader, as a real speaker does
    await scenario.report(follower, playback_state=PlaybackState.PLAYING)
    await scenario.idle()
    scenario.clear_events()

    await _announce(scenario, group_id, group_id, speakers)

    assert _state(scenario, leader_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, leader_id).group_members == [leader_id, follower_id]
    assert _state(scenario, follower_id).synced_to == leader_id
    if leader == "Den":
        states = {state.playback_state for state in scenario.player_updates(leader_id)}
        assert states <= {PlaybackState.PLAYING}
    await _stop(scenario, leader_id)


@pytest.mark.parametrize("plays", ["live source", "TV input"])
@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_member_of_an_idle_group_returns_to_its_source_after_the_announcement(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, group_type: str, plays: str
) -> None:
    """
    A member that played a source of its own returns to it after a clip to its idle group.

    Office, a member of the idle group Downstairs, plays Spotify Connect, or the TV that is
    connected to it. Spotify Connect is paused for the clip and told to play on after it, and
    is never let go. The TV input is selected again.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param plays: What Office plays.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office")
    office = speakers[1]
    office_id = _player_id(scenario, office)
    group_id = await _group(scenario, group_type, _player_id(scenario, speakers[0]), office_id)
    live_source = LiveSource(scenario, monkeypatch)
    live_source.provider.pause_for_announcement = AsyncMock()
    live_source.provider.resume_after_announcement = AsyncMock(return_value=True)
    select_input = AsyncMock()
    if plays == "live source":
        await live_source.play(office_id)
    else:
        monkeypatch.setattr(office, "select_source", select_input)
        await scenario.report(
            office,
            supported_features=office.supported_features | {PlayerFeature.SELECT_SOURCE},
            source_list=[PlayerSource(id="tv", name="TV", is_input=True)],
            active_source="tv",
            playback_state=PlaybackState.PLAYING,
        )
        await scenario.idle()

    await _announce(scenario, group_id, group_id, speakers)

    if plays == "live source":
        assert _state(scenario, office_id).active_source == SOURCE_URI
        live_source.provider.pause_for_announcement.assert_awaited_once_with(SOURCE_ID, office_id)
        live_source.provider.resume_after_announcement.assert_awaited_once_with(
            SOURCE_ID, office_id
        )
        live_source.provider.on_source_released.assert_not_awaited()
    else:
        select_input.assert_awaited_once_with("tv")
    await _stop(scenario, office_id)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_the_music_of_a_member_plays_on_after_an_announcement_of_a_user_without_access_to_it(
    scenario: Scenario, group_type: str
) -> None:
    """
    A user who may only play on a group stops the music of its members for the clip alone.

    The user has access to Downstairs, but not to its members Kitchen and Office. Office plays
    with Den, and is grouped with it again after the clip. Kitchen plays its own music on.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, group_type, kitchen_id, office_id)
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[office_id])
    await scenario.idle()
    for player_id in (kitchen_id, den_id):
        await scenario.play(player_id)
    await scenario.report(speakers[1], playback_state=PlaybackState.PLAYING)
    await scenario.idle()
    guest = User(user_id="guest", username="guest", role=UserRole.USER, player_filter=[group_id])

    with user_auth_context(guest):
        await _announce(scenario, group_id, group_id, speakers)

    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, den_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).synced_to == den_id
    for player_id in (kitchen_id, den_id):
        await _stop(scenario, player_id)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_member_of_two_groups_returns_to_the_one_that_plays_after_the_announcement(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, dynamic: bool
) -> None:
    """
    A member that plays in another group returns to it after a clip to its idle group.

    Office is a member of the idle group Downstairs and of the sync group Upstairs, which
    plays and is led by Den. Office leaves Upstairs for the clip and joins Den again after it,
    without another command on Upstairs in between.

    :param dynamic: Whether the members of Upstairs can change; else it has a fixed member list.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id)
    playing_id = await _upstairs(scenario, "sync_group", den_id, office_id, dynamic=dynamic)
    await scenario.play(playing_id)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == den_id
    den = speakers[2]
    set_members = den.set_members
    upstairs_locked = []

    async def _set_members(*args: Any, **kwargs: Any) -> None:
        upstairs_locked.append(scenario.mass.players.is_player_locked(playing_id))
        await set_members(*args, **kwargs)

    monkeypatch.setattr(den, "set_members", _set_members)
    scenario.clear_events()

    await _announce(scenario, group_id, group_id, speakers)

    assert upstairs_locked == [True, True]
    assert _state(scenario, office_id).synced_to == den_id
    assert _state(scenario, office_id).active_group == playing_id
    states = {state.playback_state for state in scenario.player_updates(playing_id)}
    assert states <= {PlaybackState.PLAYING}
    await _stop(scenario, playing_id)


@pytest.mark.parametrize("members", ["Kitchen Office", "Office Den Kitchen"])
@pytest.mark.parametrize("dynamic", [True, False])
@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_group_plays_on_as_a_whole_after_an_announcement_to_another_group_of_its_members(
    scenario: Scenario, group_type: str, dynamic: bool, members: str
) -> None:
    """
    A group plays on where it was after a clip to an idle group that took its members.

    Kitchen and Office are the members of the idle group Downstairs. They also play in
    Upstairs, alone or with Den, which Office leads when Upstairs is a sync group.

    :param group_type: The type of Upstairs, ``"sync_group"`` or ``"universal_group"``.
    :param dynamic: Whether the members of Upstairs can change; else it has a fixed member list.
    :param members: The members of Upstairs, the one that leads it first.
    """
    names = ("Kitchen", "Office", "Den")
    _, speakers = await _speakers(scenario, *names)
    ids = dict(zip(names, (_player_id(scenario, speaker) for speaker in speakers), strict=True))
    group_id = await _group(scenario, "sync_group", ids["Kitchen"], ids["Office"])
    member_ids = [ids[name] for name in members.split()]
    playing_id = await _upstairs(scenario, group_type, *member_ids, dynamic=dynamic)
    await scenario.play(playing_id)
    # longer than it plays after the clip, so music that starts over does not get this far again
    await scenario.advance(20)
    played = _elapsed(scenario, playing_id)

    await _announce(scenario, group_id, group_id, speakers)

    assert _state(scenario, playing_id).playback_state == PlaybackState.PLAYING
    assert sorted(_state(scenario, playing_id).group_members) == sorted(member_ids)
    assert _elapsed(scenario, playing_id) > played
    for member_id in member_ids:
        assert _state(scenario, member_id).playback_state == PlaybackState.PLAYING
        assert _state(scenario, member_id).active_group == playing_id
    await _stop(scenario, playing_id)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_group_plays_on_after_an_announcement_to_the_members_of_it_that_still_play(
    scenario: Scenario, dynamic: bool
) -> None:
    """
    A universal group plays on after a clip to an idle group that took all that played it.

    Upstairs, a universal group of Kitchen, Office and Den, plays, but Den was stopped on the
    speaker itself. Kitchen and Office are the members of the idle group Downstairs.

    :param dynamic: Whether the members of Upstairs can change; else it has a fixed member list.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id)
    playing_id = await _upstairs(
        scenario, "universal_group", kitchen_id, office_id, den_id, dynamic=dynamic
    )
    await scenario.play(playing_id)
    # longer than it plays after the clip, so music that starts over does not get this far again
    await scenario.advance(20)
    await scenario.report(speakers[2], playback_state=PlaybackState.IDLE)
    await scenario.idle()
    played = _elapsed(scenario, playing_id)

    await _announce(scenario, group_id, group_id, speakers)

    assert _elapsed(scenario, playing_id) > played
    for player_id in (playing_id, kitchen_id, office_id):
        assert _state(scenario, player_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, playing_id)


@pytest.mark.parametrize("seconds_apart", [0, 1])
@pytest.mark.parametrize("first", ["Downstairs", "Upstairs"])
@pytest.mark.parametrize(
    ("plays", "dynamic"),
    [("Upstairs", True), ("Upstairs", False), ("Office", True), ("nothing", False)],
)
async def test_announcements_to_two_groups_that_share_a_member_play_after_each_other(
    scenario: Scenario, plays: str, dynamic: bool, first: str, seconds_apart: int
) -> None:
    """
    Announcements to two groups that share a member both play on it in full, and its music after.

    Office is a member of Downstairs, with Kitchen, and of Upstairs, with Den. Both get an
    announcement at about the same time, while Upstairs plays, Office plays music of its own or
    nothing plays. The second clip starts once the first is over, without a long wait.

    :param plays: The player that plays before the announcements.
    :param dynamic: Whether the members of Upstairs can change; else it has a fixed member list.
    :param first: The group that gets the announcement first.
    :param seconds_apart: How long after that the other group gets its announcement.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id)
    other_id = await _upstairs(scenario, "sync_group", office_id, den_id, dynamic=dynamic)
    playing_id = {"Upstairs": other_id, "Office": office_id}.get(plays)
    if playing_id is not None:
        await scenario.play(playing_id)
        await scenario.advance(PLAYED_SECONDS)

    if plays == "nothing":
        # a group that played on none of its members before holds them for a while after its clip
        scenario.expect_log("still reports synced_to")
    target_ids = [group_id, other_id] if first == "Downstairs" else [other_id, group_id]
    clips = []
    # the clip that plays on Office, every eighth of a second
    heard: list[str | None] = []
    # how often each clip was seen playing
    played: Counter[str | None] = Counter()
    with _clips_play_out(scenario, None, speakers):
        for tick in range(160):
            for target_id, sent_at in zip(target_ids, (0, seconds_apart * 8), strict=True):
                if tick == sent_at:
                    announcement = scenario.mass.players.play_announcement(
                        target_id, url="http://clip.invalid/announcement.wav", pre_announce=False
                    )
                    clips.append(await scenario.command(announcement))
            await scenario.advance(0.125)
            heard.append(_heard_clip(scenario, office_id))
            played.update({_heard_clip(scenario, x) for x in (kitchen_id, office_id, den_id)})
        assert all(clip.done() for clip in clips)
        await asyncio.gather(*clips)

    clip_urls = [scenario.mass.streams.get_announcement_url(x) for x in target_ids]
    assert [clip_url for clip_url, _ in groupby(heard) if clip_url] == clip_urls
    # a clip takes a second
    assert all(played[clip_url] >= 7 for clip_url in clip_urls)
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.IDLE
    if playing_id is not None:
        assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
        assert _state(scenario, playing_id).playback_state == PlaybackState.PLAYING
        await _stop(scenario, playing_id)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_group_that_is_stopped_during_the_clip_that_interrupts_it_stays_stopped(
    scenario: Scenario, dynamic: bool
) -> None:
    """
    A group that is stopped during a clip to an idle group of its leader does not play on after it.

    Upstairs, a sync group led by Office, plays, and is interrupted by an announcement to the idle
    group Downstairs, of which Office is a member too.

    :param dynamic: Whether the members of Upstairs can change; else it has a fixed member list.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id)
    playing_id = await _upstairs(scenario, "sync_group", office_id, den_id, dynamic=dynamic)
    await scenario.play(playing_id)
    await scenario.advance(PLAYED_SECONDS)

    with _clips_play_out(scenario, None, speakers):
        clip = await scenario.command(
            scenario.mass.players.play_announcement(
                group_id, url="http://clip.invalid/announcement.wav", pre_announce=False
            )
        )
        await scenario.advance(1)
        assert _heard_clip(scenario, office_id)
        stop = await scenario.command(scenario.mass.players.cmd_stop(playing_id))
        await scenario.advance(20)
        assert clip.done()
        assert stop.done()
        await asyncio.gather(clip, stop)

    for player_id in (playing_id, office_id, den_id):
        assert _state(scenario, player_id).playback_state == PlaybackState.IDLE


@pytest.mark.parametrize("plays", ["music", "live source"])
async def test_a_member_of_an_idle_cast_group_plays_on_after_its_announcement(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, plays: str
) -> None:
    """
    A member of an idle Google Cast group plays on after the clip, once the group let it go.

    Everywhere, a Cast group of Kitchen and Office, is switched on by what it plays and holds its
    members until it reports that it is off again, two seconds after it was told to. Office plays
    its own music, or Spotify Connect. Everywhere is switched off once and stays off.

    :param plays: What Office plays.
    """
    cast = await scenario.add_provider("chromecast")
    speakers = [
        cast.protocol(f"cast_{name.lower()}", name, identifiers=_device(number))
        for number, name in enumerate(("Kitchen", "Office"), start=10)
    ]
    for speaker in speakers:
        await scenario.register(speaker)
    everywhere = cast.protocol(
        "cast_everywhere",
        "Everywhere",
        type=PlayerType.GROUP,
        powered=False,
        supported_features={*DEFAULT_FEATURES, PlayerFeature.POWER},
    )
    await scenario.register(everywhere)
    await scenario.idle()
    member_ids = [speaker.protocol_id for speaker in speakers]
    await scenario.report(everywhere, group_members=member_ids, static_group_members=member_ids)
    await scenario.idle()
    office_id = _player_id(scenario, speakers[1])
    group_id = _player_id(scenario, everywhere)
    play_media = everywhere.play_media
    switched: list[bool] = []

    async def _play_media(media: PlayerMedia) -> None:
        everywhere._attr_powered = True
        await play_media(media)

    async def _power(powered: bool) -> None:
        switched.append(powered)
        asyncio.get_running_loop().call_later(
            2, lambda: everywhere._apply("power", powered=powered)
        )

    monkeypatch.setattr(everywhere, "play_media", _play_media)
    monkeypatch.setattr(everywhere, "power", _power)
    live_source = LiveSource(scenario, monkeypatch)
    live_source.provider.pause_for_announcement = AsyncMock()
    live_source.provider.resume_after_announcement = AsyncMock(return_value=True)
    if plays == "live source":
        await live_source.play(office_id)
    else:
        await scenario.play(office_id)
    await scenario.advance(PLAYED_SECONDS)

    await _announce(scenario, group_id, group_id, [*speakers, everywhere])

    if plays == "live source":
        assert _state(scenario, office_id).active_source == SOURCE_URI
        live_source.provider.resume_after_announcement.assert_awaited_once_with(
            SOURCE_ID, office_id
        )
        live_source.provider.on_source_released.assert_not_awaited()
    else:
        assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert switched.count(False) == 1
    assert not _state(scenario, group_id).powered
    # off the second at which the player is polled, as the clock of a scenario stands still between
    # two timers that are less than its resolution apart
    await scenario.advance(0.5)
    await _stop(scenario, office_id)


async def _upstairs(
    scenario: Scenario, group_type: str, *member_ids: str, dynamic: bool = True
) -> str:
    """
    Create the group Upstairs of the given players and return its id.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    """
    if scenario.mass.get_provider(group_type) is None:
        await scenario.mass.config._create_provider_instance(group_type, {})
    group = await scenario.mass.players.create_group_player(
        group_type, "Upstairs", list(member_ids), dynamic=dynamic
    )
    await scenario.idle()
    return group.player_id


def _heard_clip(scenario: Scenario, player_id: str) -> str | None:
    """Return the url of the announcement a speaker plays right now, None when it plays none."""
    player = scenario.mass.players.get_player(player_id)
    leader = scenario.mass.players.get_player(player.synced_to or player_id) if player else None
    if leader is None or leader.own_protocol is None or leader.playback_state == PlaybackState.IDLE:
        return None
    media = leader.own_protocol.current_media
    return media.uri if media and media.media_type == MediaType.ANNOUNCEMENT else None


def _elapsed(scenario: Scenario, player_id: str) -> float:
    """Return how far the queue of a player is in its track."""
    queue = scenario.queue(player_id)
    assert queue is not None
    return queue.corrected_elapsed_time
