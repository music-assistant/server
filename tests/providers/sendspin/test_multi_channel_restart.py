"""Tests for when a Sendspin stream starts again because a member takes more channels of it."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType

from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from tests.providers.sendspin.test_multi_channel_move import _MovingSession
from tests.providers.sendspin.test_multi_channel_session import (
    LEADER_ID,
    MEMBER_ID,
    _LayoutSession,
    _pcm,
)
from tests.providers.sendspin.test_per_track_playback import _T0, _media, _player

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from music_assistant_models.media_items.audio_format import AudioFormat

    from music_assistant.models.player import PlayerMedia

_ITEM_US = 60_000_000
OTHER_ID = "other"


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
    before: dict[str, int | None]
    after: dict[str, int | None]
    restarts: int
    # the item that is heard, of those the session opened
    heard: int = 0
    continuous: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


class _RestartRig:
    """A playing session whose members change, with every play_media its player gets counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, case: _Case) -> None:
        """
        Build the session as it plays before the change.

        :param case: The items it opened and the layouts of its members.
        """
        self.case = case
        self.layouts = dict(case.before)
        player = self.player = _player()
        player.protocol_id = LEADER_ID
        player.flow_mode = case.continuous
        player.player = SimpleNamespace(player_id="leader-player")
        player.provider.is_silent_client.return_value = False
        self._set_clients()
        session = self.session = SendspinPlaybackSession(player)
        monkeypatch.setattr(session, "_member_layout", lambda player_id: self.layouts[player_id])
        monkeypatch.setattr(session, "add_member", AsyncMock())
        monkeypatch.setattr(session, "remove_member", AsyncMock())
        session._members = set(case.before) - {LEADER_ID}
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
        player.mass.call_later = self._call_later
        self.play_media = 0
        self.locked = False
        player.mass.players.get_group_and_player_lock = self._lock
        player.mass.players.on_player_dsp_change = self._restart

    async def change_members(self) -> None:
        """Let the members become those after the change, as the group of the leader reports."""
        self.layouts = dict(self.case.after)
        self._set_clients()
        await self.session.sync_members(set(self.case.after) - {LEADER_ID})

    async def run_timers(self) -> None:
        """Let the time of every timer pass."""
        timers, self.timers = self.timers, {}
        for _, callback, args in timers.values():
            await callback(*args)

    def _set_clients(self) -> None:
        self.player.api.group.clients = [
            SimpleNamespace(client_id=client_id) for client_id in self.layouts
        ]

    def _call_later(self, delay: float, callback: Any, *args: Any, task_id: str) -> None:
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
        self.play_media += 1


_STEREO: dict[str, int | None] = {LEADER_ID: None}
_CASES = {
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
async def test_the_stream_starts_again_only_for_audio_pulled_too_narrow(
    monkeypatch: pytest.MonkeyPatch, case: _Case
) -> None:
    """A change of members starts the stream again once, and only where the table says so."""
    rig = _RestartRig(monkeypatch, case)

    await rig.change_members()
    assert [delay for delay, _, _ in rig.timers.values()] == [1.0] * case.restarts
    await rig.run_timers()

    assert rig.play_media == case.restarts
    assert not rig.timers


async def test_members_that_join_and_leave_in_a_moment_are_one_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that joins, leaves and joins again within the wait starts the stream once."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)

    await rig.change_members()
    rig.layouts = dict(case.before)
    await rig.session.sync_members(set())
    await rig.change_members()
    await rig.run_timers()

    assert rig.play_media == 1


async def test_a_member_that_left_again_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream plays on when the member that took more channels is gone once the wait is over."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)

    await rig.change_members()
    rig.layouts = dict(case.before)
    rig._set_clients()
    await rig.run_timers()

    assert rig.play_media == 0


async def test_a_playback_that_was_replaced_meanwhile_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that started after the check is pulled for its members, and not started again."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)

    await rig.change_members()
    # a seek or the next track started another playback, which found the same items to open
    rig.session.playback_task = cast("Any", object())
    await rig.run_timers()

    assert rig.play_media == 0


async def test_a_session_that_does_not_play_checks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member that joins a session without a stream sets no timer."""
    case = _CASES["a 5.1 member joins a 5.1 item that plays as its stereo mix"]
    rig = _RestartRig(monkeypatch, case)
    rig.session._push_stream = None

    await rig.change_members()

    assert not rig.timers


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


async def test_a_player_that_gets_a_layout_starts_a_stream_pulled_too_narrow_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member set to 5.1 during a 5.1 item that plays as its stereo mix is checked as a join."""
    rig = _MovingSession(
        monkeypatch,
        {"item-1": 6, "item-2": 6},
        {LEADER_ID: None, MEMBER_ID: None},
        moved=MEMBER_ID,
        new_layout=6,
    )
    call_later = cast("MagicMock", rig.player.mass.call_later)

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is True
    # the first item was pulled in stereo, the next one in 5.1 for the member
    assert rig.pulled_channels == [2, 6]
    checks = [
        call
        for call in call_later.call_args_list
        if call.kwargs.get("task_id") == f"sendspin_pull_{LEADER_ID}"
    ]
    assert len(checks) == 1
    assert checks[0].args[0] == playback._PULL_CHECK_DELAY_S
