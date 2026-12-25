"""Tests for when a Sendspin stream starts again for the 5.1 or 7.1 layouts of its members."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
from aiosendspin.models import AudioCodec
from music_assistant_models.enums import MediaType

from music_assistant.constants import PlaybackMethod
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.providers.sendspin.test_member_layout import (
    LAYOUT_CLIENT,
    _member,
    _set_playback_quality,
)
from tests.providers.sendspin.test_multi_channel_session import (
    LEADER_ID,
    MEMBER_ID,
    STATION_LEVEL,
    _frames,
    _LayoutSession,
    _pcm,
    station_buffer,
    station_stereo_mix_level,
)
from tests.providers.sendspin.test_per_track_playback import _T0, _media

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from aiosendspin.server.roles.player.v1 import PlayerV1Role
    from music_assistant_models.media_items.audio_format import AudioFormat

    from music_assistant.models.player import PlayerMedia

_ITEM_US = 60_000_000
OTHER_ID = "other"
_OUTPUT_CHANNELS = {None: "stereo", 6: "5.1", 8: "7.1"}


@dataclass
class _Item:
    """An item the session opened."""

    source_channels: int
    # the channel count it was pulled in, None for a source that is not pulled from a queue
    pulled: int | None


@dataclass
class _Case:
    """A change of the members of a playing session, and whether its stream starts again."""

    items: list[_Item]
    # per member the channel count of its layout, None for stereo
    before: dict[str, int | None]
    after: dict[str, int | None]
    restarts: int
    # the item that is heard, of those the session opened
    heard: int = 0
    continuous: bool = False


class _RestartRig:
    """A playing session of real players whose members change, with every restart it asks for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, case: _Case) -> None:
        """
        Build the session as it plays before the change.

        :param case: The items it opened and the layouts of its members.
        """
        self.case = case
        monkeypatch.setattr(
            SendspinPlayer,
            "playback_method",
            PlaybackMethod.CONTINUOUS if case.continuous else PlaybackMethod.PLAYER_QUEUE,
        )
        self.players: dict[str, SendspinPlayer] = {}
        self.roles: dict[str, PlayerV1Role] = {}
        for player_id, layout in (case.after | case.before).items():
            player, role = _member(LAYOUT_CLIENT, _OUTPUT_CHANNELS[layout], player_id=player_id)
            provider = cast("Any", player.provider)
            provider.get_protocol = provider.layout_owner = self.players.get
            self.players[player_id], self.roles[player_id] = player, role
        leader = self.leader = self.players[LEADER_ID]
        leader._player = cast("Any", SimpleNamespace(player_id="leader-player"))
        assert leader.playback_session is not None
        session = self.session = leader.playback_session
        # joining a stream is not what these tests look at
        monkeypatch.setattr(session, "_start_join_catchup", AsyncMock())
        self.media = [_media(f"item-{index}") for index in range(len(case.items))]
        channels = {
            media.queue_item_id: item.source_channels
            for media, item in zip(self.media, case.items, strict=True)
        }
        monkeypatch.setattr(
            session,
            "_get_item_streamdetails",
            lambda media: SimpleNamespace(
                decoded_audio_format=None, audio_format=_pcm(channels[media.queue_item_id])
            ),
        )
        session._item_starts = [(index * _ITEM_US, media) for index, media in enumerate(self.media)]
        session._item_pulls = {
            index * _ITEM_US: item.pulled
            for index, item in enumerate(case.items)
            if item.pulled is not None
        }
        session._timeline_start_us = _T0
        session._push_stream = cast(
            "Any", SimpleNamespace(now_us=lambda: _T0 + case.heard * _ITEM_US + 1_000_000)
        )
        session.playback_task = cast("Any", object())
        # the timers the session sets, by their id
        self.timers: dict[str, tuple[float, Any, tuple[Any, ...]]] = {}
        mass = cast("Any", leader.mass)
        mass.call_later = self._call_later
        self.restarts = 0
        self.locked = False
        mass.players.get_group_and_player_lock = self._lock
        mass.players.on_player_dsp_change = self._restart

    async def start(self) -> None:
        """Let the session send the members before the change audio, as a start of it does."""
        self._set_group(self.case.before)
        for player_id in self.case.before:
            await self.players[player_id]._apply_preferred_format()
        self.session._members = set(self.case.before) - {LEADER_ID}
        self.session._playback_running = True

    async def change_members(self, members: dict[str, int | None] | None = None) -> None:
        """
        Let the group of the leader get other members, as its group tells the session.

        :param members: The members of the group, those after the change of the case for None.
        """
        members = self.case.after if members is None else members
        self._set_group(members)
        await self.session.sync_members(set(members) - {LEADER_ID})

    async def set_layout(self, player_id: str, layout: int | None) -> None:
        """
        Save another output channels setting for a player.

        :param player_id: The player.
        :param layout: The channel count of its new layout, None for stereo.
        """
        player = self.players[player_id]
        cast("Any", player.mass.streams.audio).get_output_channels.return_value = _OUTPUT_CHANNELS[
            layout
        ]
        await player._apply_preferred_format()

    async def set_playback_quality(self, player_id: str, playback_quality: str) -> None:
        """
        Save another playback quality setting for a player.

        :param player_id: The player.
        :param playback_quality: The value of the setting.
        """
        _set_playback_quality(self.players[player_id], playback_quality)
        await self.players[player_id]._apply_preferred_format()

    def sent_format(self, player_id: str) -> tuple[int, AudioCodec | None]:
        """Return the channel count and the codec of the format a player is set to."""
        role = self.roles[player_id]
        assert role.preferred_format is not None
        return role.preferred_format.channels, role.preferred_codec

    async def run_timers(self) -> None:
        """Let the time of every timer pass."""
        timers, self.timers = self.timers, {}
        for _, callback, args in timers.values():
            await callback(*args)

    def _set_group(self, members: dict[str, int | None]) -> None:
        clients = [self.players[player_id].api for player_id in members]
        for player_id, player in self.players.items():
            cast("Any", player.api.group).clients = (
                clients if player_id in members else [player.api]
            )

    def _call_later(self, delay: float, callback: Any, *args: Any, task_id: str) -> None:
        assert task_id == f"sendspin_layout_{LEADER_ID}"
        self.timers[task_id] = (delay, callback, args)

    @asynccontextmanager
    async def _lock(self, player_id: str) -> AsyncIterator[None]:
        assert player_id == "leader-player"
        self.locked = True
        yield
        self.locked = False

    async def _restart(self, player_id: str, *, after_group_change: bool) -> None:
        # the players controller starts the queue of a playing player again
        assert (player_id, after_group_change, self.locked) == ("leader-player", True, True)
        self.restarts += 1


_STEREO: dict[str, int | None] = {LEADER_ID: None}
_CASES = {
    "a stereo member joins a stereo item": _Case(
        [_Item(2, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: None}, restarts=0
    ),
    "a stereo member joins a 5.1 item of a stereo group": _Case(
        [_Item(6, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: None}, restarts=0
    ),
    "a 5.1 member joins a stereo item": _Case(
        [_Item(2, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=0
    ),
    "a 5.1 member joins a 5.1 item that plays as its stereo mix": _Case(
        [_Item(6, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=1
    ),
    "a 7.1 member joins a 7.1 item that plays as its stereo mix": _Case(
        [_Item(8, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 8}, restarts=1
    ),
    "a 5.1 member joins a stereo item with a 5.1 item opened behind it": _Case(
        [_Item(2, 2), _Item(6, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=1
    ),
    "a 5.1 member joins a stereo item that follows a 5.1 item": _Case(
        [_Item(6, 2), _Item(2, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=0, heard=1
    ),
    "a second 5.1 member joins a 5.1 item": _Case(
        [_Item(6, 6)],
        {LEADER_ID: None, OTHER_ID: 6},
        {LEADER_ID: None, OTHER_ID: 6, MEMBER_ID: 6},
        restarts=0,
    ),
    "a 5.1 member joins a 7.1 item pulled for a 7.1 member": _Case(
        [_Item(8, 8)],
        {LEADER_ID: None, OTHER_ID: 8},
        {LEADER_ID: None, OTHER_ID: 8, MEMBER_ID: 6},
        restarts=0,
    ),
    "a 7.1 member joins a 5.1 item pulled for a 5.1 member": _Case(
        [_Item(6, 6)],
        {LEADER_ID: None, OTHER_ID: 6},
        {LEADER_ID: None, OTHER_ID: 6, MEMBER_ID: 8},
        restarts=0,
    ),
    "a stereo member joins a 5.1 item": _Case(
        [_Item(6, 6)],
        {LEADER_ID: None, OTHER_ID: 6},
        {LEADER_ID: None, OTHER_ID: 6, MEMBER_ID: None},
        restarts=0,
    ),
    "the last 5.1 member leaves a 5.1 item": _Case(
        [_Item(6, 6)], {LEADER_ID: None, MEMBER_ID: 6}, _STEREO, restarts=0
    ),
    "a stereo member joins a continuous 5.1 stream": _Case(
        [_Item(6, 6)], {LEADER_ID: 6}, {LEADER_ID: 6, MEMBER_ID: None}, restarts=1, continuous=True
    ),
    "a 5.1 member joins a continuous 5.1 stream": _Case(
        [_Item(6, 6)], {LEADER_ID: 6}, {LEADER_ID: 6, MEMBER_ID: 6}, restarts=0, continuous=True
    ),
    "a 5.1 member joins a continuous stereo stream of a stereo member": _Case(
        [_Item(6, 2)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=0, continuous=True
    ),
    "the stereo member leaves a continuous stream of 5.1 members": _Case(
        [_Item(6, 2)], {LEADER_ID: 6, MEMBER_ID: None}, {LEADER_ID: 6}, restarts=0, continuous=True
    ),
    "a stereo member joins a 5.1 item pulled for a member that left": _Case(
        [_Item(6, 6)], _STEREO, {LEADER_ID: None, MEMBER_ID: None}, restarts=0
    ),
    "a 5.1 member joins a source that is not pulled from a queue": _Case(
        [_Item(6, None)], _STEREO, {LEADER_ID: None, MEMBER_ID: 6}, restarts=0
    ),
}


@pytest.mark.parametrize("case", _CASES.values(), ids=_CASES.keys())
async def test_a_change_of_members_starts_the_stream_again_only_for_audio_pulled_too_narrow(
    monkeypatch: pytest.MonkeyPatch, case: _Case
) -> None:
    """A change of members starts the stream again once, and only where the table says so."""
    rig = _RestartRig(monkeypatch, case)
    await rig.start()

    await rig.change_members()

    assert rig.session._members == set(case.after) - {LEADER_ID}
    # a look is taken after a join, in a group with a layout
    joined = set(case.after) - set(case.before)
    looks = bool(joined) and any(layout is not None for layout in case.after.values())
    assert [delay for delay, _, _ in rig.timers.values()] == (
        [playback._RESTART_CHECK_DELAY_S] if looks else []
    )
    await rig.run_timers()

    assert rig.restarts == case.restarts
    assert not rig.timers


@pytest.mark.parametrize("source_channels", [2, 6])
async def test_a_stereo_member_that_joins_a_station_on_a_continuous_player_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """A station is pulled as an item on a continuous player too, so it plays on as an item does."""
    case = _Case(
        [_Item(source_channels, None)],
        {LEADER_ID: 6},
        {LEADER_ID: 6, MEMBER_ID: None},
        restarts=0,
        continuous=True,
    )
    rig = _RestartRig(monkeypatch, case)
    rig.media[0].media_type = MediaType.RADIO
    await rig.start()
    # the pull the session keeps of the station when it opens it
    pulled = rig.session._item_pull_channels(rig.media[0])
    rig.session._item_pulls = {0: pulled}

    await rig.change_members()
    await rig.run_timers()

    assert pulled == source_channels
    assert rig.restarts == 0


@pytest.mark.parametrize(
    ("source_channels", "layouts", "width", "levels"),
    [
        (2, {LEADER_ID: 6}, 2, [0, STATION_LEVEL]),
        (6, {LEADER_ID: 6}, 6, [0, 0, STATION_LEVEL, 0, 0, 0]),
        # the 5.1 the streams controller keeps of it, which has its centre lower
        (8, {LEADER_ID: 6}, 6, None),
        (6, {LEADER_ID: 6, MEMBER_ID: None}, 2, [station_stereo_mix_level()] * 2),
    ],
    ids=["stereo", "5.1", "7.1", "5.1 with a stereo member"],
)
async def test_a_station_on_a_continuous_player_is_pulled_in_the_channels_of_its_buffer(
    monkeypatch: pytest.MonkeyPatch,
    source_channels: int,
    layouts: dict[str, int | None],
    width: int,
    levels: list[float] | None,
) -> None:
    """A station is never pulled wider than the streams controller buffers it for the player."""
    case = _Case([_Item(source_channels, None)], layouts, layouts, restarts=0, continuous=True)
    rig = _RestartRig(monkeypatch, case)
    rig.media[0].media_type = MediaType.RADIO
    await rig.start()
    buffer, tasks = await station_buffer(rig.leader, source_channels)

    try:
        pulled = rig.session._item_pull_channels(rig.media[0])
        audio = b"".join([chunk async for chunk in buffer.get_stream(_pcm(pulled))])
    finally:
        await asyncio.gather(*tasks)
        await buffer.clear()
    rig.session._item_pulls = {0: pulled}

    assert pulled == buffer.pcm_format.channels == width
    frames = _frames(audio, pulled)
    heard = frames[len(frames) // 2]
    if levels is None:
        assert 0 < heard[2] < STATION_LEVEL
        assert not np.delete(heard, 2).any()
    else:
        np.testing.assert_allclose(heard, levels, atol=0.001)
    # a station that plays in the channels it can get asks for no restart
    assert not rig.session._restart_due()


async def test_a_station_on_a_continuous_player_is_compared_as_an_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station that was pulled in more channels than its members take by now plays on."""
    before: dict[str, int | None] = {LEADER_ID: None, OTHER_ID: 6}
    case = _Case([_Item(6, 6)], before, before | {MEMBER_ID: None}, restarts=0, continuous=True)
    rig = _RestartRig(monkeypatch, case)
    rig.media[0].media_type = MediaType.RADIO
    await rig.start()

    await rig.change_members()
    # the member with the layout leaves before the look is taken
    await rig.change_members({LEADER_ID: None, MEMBER_ID: None})
    await rig.run_timers()

    assert rig.restarts == 0


async def test_members_that_join_and_leave_in_a_moment_are_one_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that joins, leaves and joins again within the wait starts the stream once."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)
    await rig.start()

    await rig.change_members()
    await rig.change_members(case.before)
    await rig.change_members()
    await rig.run_timers()

    assert rig.restarts == 1


async def test_a_member_that_left_again_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream plays on when the member that took more channels is gone once the wait is over."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)
    await rig.start()

    await rig.change_members()
    await rig.change_members(case.before)
    await rig.run_timers()

    assert rig.restarts == 0


async def test_a_playback_that_was_replaced_meanwhile_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that started after the check is pulled for its members, and not started again."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)
    await rig.start()

    await rig.change_members()
    # a seek or the next track started another playback, which found the same items to open
    rig.session.playback_task = cast("Any", object())
    await rig.run_timers()

    assert rig.restarts == 0


async def test_a_session_that_does_not_play_checks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member that joins a session without a stream sets no timer."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)
    await rig.start()
    rig.session._playback_running = False

    await rig.change_members()

    assert not rig.timers


_LAYOUT_CHANGES = pytest.mark.parametrize(
    ("before", "after", "source_channels", "pulled"),
    [
        (6, None, 6, 6),
        (6, None, 2, 2),
        (6, 8, 6, 6),
        (None, 6, 2, 2),
        (None, 6, 6, 2),
    ],
    ids=[
        "5.1 to stereo in a 5.1 item",
        "5.1 to stereo in a stereo item",
        "5.1 to 7.1",
        "stereo to 5.1 in a stereo item",
        "stereo to 5.1 in a 5.1 item that plays as its stereo mix",
    ],
)


@_LAYOUT_CHANGES
@pytest.mark.parametrize("player_id", [LEADER_ID, MEMBER_ID])
async def test_a_member_whose_layout_changes_while_it_plays_starts_the_stream_again_once(
    monkeypatch: pytest.MonkeyPatch,
    before: int | None,
    after: int | None,
    source_channels: int,
    pulled: int,
    player_id: str,
) -> None:
    """Another layout for a member that plays is one restart, with its format untouched till then."""
    members = {LEADER_ID: None, MEMBER_ID: None} | {player_id: before}
    rig = _RestartRig(monkeypatch, _Case([_Item(source_channels, pulled)], members, members, 0))
    await rig.start()
    sent_format = rig.sent_format(player_id)

    await rig.set_layout(player_id, after)
    # a second save within the wait
    await rig.set_layout(player_id, after)

    assert rig.sent_format(player_id) == sent_format
    assert rig.session._member_layout(player_id) == before
    assert rig.restarts == 0
    assert [delay for delay, _, _ in rig.timers.values()] == [playback._RESTART_CHECK_DELAY_S]
    await rig.run_timers()

    assert rig.restarts == 1
    assert rig.sent_format(player_id) == sent_format
    assert not rig.timers


@pytest.mark.parametrize("player_id", [LEADER_ID, MEMBER_ID])
async def test_a_quality_that_brings_a_layout_leaves_the_format_until_the_stream_starts_again(
    monkeypatch: pytest.MonkeyPatch, player_id: str
) -> None:
    """A lossless quality for a member that plays Opus, which has no 5.1, is one restart."""
    members = {LEADER_ID: None, MEMBER_ID: None} | {player_id: 6}
    rig = _RestartRig(monkeypatch, _Case([_Item(6, 2)], members, members, 0))
    _set_playback_quality(rig.players[player_id], "compressed")
    await rig.start()
    assert rig.sent_format(player_id) == (2, AudioCodec.OPUS)
    assert rig.session._member_layout(player_id) is None

    await rig.set_playback_quality(player_id, "lossless_compressed")

    assert rig.sent_format(player_id) == (2, AudioCodec.OPUS)
    assert rig.session._member_layout(player_id) is None
    assert rig.restarts == 0
    assert [delay for delay, _, _ in rig.timers.values()] == [playback._RESTART_CHECK_DELAY_S]
    await rig.run_timers()

    assert rig.restarts == 1
    assert rig.sent_format(player_id) == (2, AudioCodec.OPUS)
    assert not rig.timers


@_LAYOUT_CHANGES
async def test_a_layout_that_changed_before_the_playback_was_replaced_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
    before: int | None,
    after: int | None,
    source_channels: int,
    pulled: int,
) -> None:
    """The start that follows a saved setting has the new layout, so the check finds nothing."""
    members = {LEADER_ID: None, MEMBER_ID: before}
    rig = _RestartRig(monkeypatch, _Case([_Item(source_channels, pulled)], members, members, 0))
    await rig.start()

    await rig.set_layout(MEMBER_ID, after)
    # the players controller started the queue again for the saved setting
    rig.session.playback_task = cast("Any", object())
    await rig.run_timers()

    assert rig.restarts == 0


async def test_a_layout_that_was_set_back_within_the_wait_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that has the layout of its stream again when the look is taken plays on."""
    members: dict[str, int | None] = {LEADER_ID: None, MEMBER_ID: 6}
    rig = _RestartRig(monkeypatch, _Case([_Item(6, 6)], members, members, 0))
    await rig.start()

    await rig.set_layout(MEMBER_ID, None)
    await rig.set_layout(MEMBER_ID, 6)
    await rig.run_timers()

    assert rig.restarts == 0
    assert rig.sent_format(MEMBER_ID) == (6, AudioCodec.FLAC)


async def test_a_session_records_the_channels_each_item_is_pulled_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pull of every item is kept by where the item starts, for the items of a queue."""
    rig = _LayoutSession(
        monkeypatch, {"item-1": 6, "item-2": 2, "item-3": 8}, {LEADER_ID: None, MEMBER_ID: 6}
    )
    pulls: list[dict[int, int]] = []
    monkeypatch.setattr(
        SendspinPlaybackSession,
        "_wait_for_buffer_drain",
        AsyncMock(side_effect=lambda: pulls.append(dict(rig.session._item_pulls))),
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert pulls == [{0: 6, 300_000: 2, 600_000: 8}]
    assert rig.session._item_pulls == {}


async def test_an_item_that_is_being_opened_has_no_pull_of_an_item_cut_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pull kept for where an item starts is that of the item itself, also after a cut."""
    rig = _LayoutSession(monkeypatch, {"item-1": 2, "item-2": 2}, {LEADER_ID: None})
    while_opening: list[dict[int, int]] = []

    async def _load(media: PlayerMedia) -> None:
        if media is rig.media[0]:
            # an item that was cut from the session started where the second one starts
            rig.session._item_pulls[300_000] = 6
        else:
            while_opening.append(dict(rig.session._item_pulls))

    monkeypatch.setattr(rig.session, "_load_item_streamdetails", _load)

    await asyncio.wait_for(rig.play(), timeout=20)

    assert while_opening == [{0: 2}]


async def test_a_source_that_is_not_pulled_from_a_queue_keeps_no_pull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line-in plays as it comes, so no member that joins starts it again for its channels."""
    rig = _LayoutSession(monkeypatch, {"item-1": 2}, {LEADER_ID: None, MEMBER_ID: 6})
    rig.media[0].media_type = MediaType.AUDIO_SOURCE

    async def _stream(pcm_format: AudioFormat) -> AsyncIterator[bytes]:
        async for chunk in rig._source(rig.media[0], pcm_format):
            yield chunk

    source_stream = SimpleNamespace(
        streamdetails=rig.session._get_item_streamdetails(rig.media[0]),
        stream=_stream,
        aclose=AsyncMock(),
    )
    rig.player.mass.streams.open_audio_source_stream = AsyncMock(return_value=source_stream)
    pulls: list[dict[int, int]] = []
    monkeypatch.setattr(
        SendspinPlaybackSession,
        "_wait_for_buffer_drain",
        AsyncMock(side_effect=lambda: pulls.append(dict(rig.session._item_pulls))),
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.sent() == rig.source("item-1", 2)
    assert pulls == [{}]
