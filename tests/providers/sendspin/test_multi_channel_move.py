"""Tests for a Sendspin member whose 5.1 or 7.1 layout changes while its session sends it audio."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL

from music_assistant.helpers.audio import fold_pcm_to_stereo, resample_pcm_audio
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from tests.providers.sendspin.test_multi_channel_session import (
    _CHUNK_FRAMES,
    _CHUNKS_PER_ITEM,
    LEADER_ID,
    MEMBER_ID,
    _frames,
    _LayoutSession,
    _output_plan,
    _pcm,
)
from tests.providers.sendspin.test_per_track_playback import _real_sleep

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
    from music_assistant_models.media_items.audio_format import AudioFormat

OTHER_ID = "other"


class _MovingSession(_LayoutSession):
    """A session in which the layout of one player changes while an item plays."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        items: dict[str, int],
        layouts: dict[str, int | None],
        *,
        moved: str,
        new_layout: int | None,
    ) -> None:
        """
        Build the session.

        :param items: Per queue item id, in play order, the channel count of its source.
        :param layouts: Per client id the channel count of its layout, None for stereo.
        :param moved: The player whose layout changes with the second chunk of the first item.
        :param new_layout: The layout its config asks for from then on.
        """
        super().__init__(monkeypatch, items, layouts)
        self.layouts = layouts
        self.moved, self.new_layout = moved, new_layout
        # the channel count of the format each client is streamed in
        self.client_channels = {player_id: layout or 2 for player_id, layout in layouts.items()}
        # per player what it was handed: the audio, its channel count and its channel
        self.handed: dict[str, list[tuple[bytes, int, UUID]]] = {
            player_id: [] for player_id in layouts
        }
        self.left_to_session: bool | None = None
        # the channel counts of the audio in the channel the client resumes in with its format
        self.resumed_on: set[int] | None = None

    def handed_in(self, player_id: str, channels: int) -> bytes:
        """Return the audio a player was handed in a number of channels."""
        return b"".join(pcm for pcm, handed, _ in self.handed[player_id] if handed == channels)

    def _prepare_audio(
        self, pcm: bytes, audio_format: SendspinAudioFormat, *, channel_id: UUID
    ) -> None:
        super()._prepare_audio(pcm, audio_format, channel_id=channel_id)
        for player_id, handed in self.handed.items():
            if self.session._resolve_channel_for_player(player_id) == channel_id:
                # what a player is handed is in the channel count of its client's format
                assert audio_format.channels == self.client_channels[player_id], player_id
                handed.append((pcm, audio_format.channels, channel_id))

    def _set_format(self) -> None:
        self.client_channels[self.moved] = self.new_layout or 2
        resumes_in = self.session._resolve_channel_for_player(self.moved)
        self.resumed_on = self.sent_channels(resumes_in)

    async def _source(
        self, media: Any, pcm_format: AudioFormat, *args: object
    ) -> AsyncIterator[bytes]:
        index = 0
        async for chunk in super()._source(media, pcm_format, *args):
            if media is self.media[0] and index == 1:
                # the first audio was sent in the layout the player had
                while not self.audio:
                    await _real_sleep(0)
                # the config of the player changed
                self.layouts[self.moved] = self.new_layout
                self.left_to_session = self.session.move_member(self.moved, self._set_format)
                # the format waits for the audio in the new layout
                assert self.client_channels[self.moved] != (self.new_layout or 2)
            index += 1
            yield chunk


async def _in_layout(source: bytes, channels: int, layout: int) -> np.ndarray:
    """Return audio as the core makes it for a layout, one row per frame."""
    converted = b"".join(
        [chunk async for chunk in resample_pcm_audio(source, _pcm(channels), _pcm(layout))]
    )
    return _frames(converted, layout)


@pytest.mark.parametrize("moved", [MEMBER_ID, LEADER_ID])
async def test_a_player_that_loses_its_layout_goes_on_with_the_stereo_mix(
    monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """A 5.1 player set to a stereo format during a 5.1 item gets that format with stereo audio."""
    layouts: dict[str, int | None] = {LEADER_ID: None, MEMBER_ID: None, moved: 6}
    rig = _MovingSession(
        monkeypatch, {"item-1": 6, "item-2": 6}, layouts, moved=moved, new_layout=None
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is True
    assert rig.client_channels[moved] == 2
    # the client resumes in the stereo audio of the session
    assert rig.resumed_on == {2}
    source = rig.source("item-1", 6)
    in_layout = _frames(rig.handed_in(moved, 6), 6)
    in_stereo = _frames(rig.handed_in(moved, 2), 2)
    # nothing is lost or played twice: the stereo mix goes on where the 5.1 audio stops
    assert (
        0 < len(in_layout) < len(in_layout) + len(in_stereo) == 2 * _CHUNKS_PER_ITEM * _CHUNK_FRAMES
    )
    np.testing.assert_allclose(in_layout, _frames(source, 6)[: len(in_layout)], atol=1e-6)
    # the next item is pulled in stereo, as no member has a layout any more
    assert rig.pulled_channels == [6, 2]
    stereo = fold_pcm_to_stereo(source, _pcm(6)) + rig.source("item-2", 2)
    np.testing.assert_array_equal(in_stereo, _frames(stereo, 2)[len(in_layout) :])


async def test_one_of_two_7_1_members_set_to_5_1_goes_on_in_5_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member set to 5.1 during a 7.1 item is moved alone, and no other member misses audio."""
    held_back = ("pan=stereo|c0=c0|c1=c0", "alimiter=limit=-2dB:level=false:asc=true:latency=true")
    rig = _MovingSession(
        monkeypatch,
        {"item-1": 8, "item-2": 8},
        {LEADER_ID: None, OTHER_ID: 8, MEMBER_ID: 8},
        moved=MEMBER_ID,
        new_layout=6,
    )
    rig.player.mass.streams.audio.get_player_output_plan.side_effect = (
        lambda protocol_id, *_args, **_kwargs: (
            _output_plan(*held_back) if protocol_id == LEADER_ID else _output_plan()
        )
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is True
    # the client resumes in a channel that never held its 7.1 audio
    assert rig.resumed_on == set()
    assert rig.pulled_channels == [8, 8]
    source = rig.source("item-1", 8) + rig.source("item-2", 8)
    frames = 2 * _CHUNKS_PER_ITEM * _CHUNK_FRAMES
    # the other 7.1 member plays on in its own channel
    assert len({channel_id for _, _, channel_id in rig.handed[OTHER_ID]}) == 1
    np.testing.assert_allclose(
        _frames(rig.handed_in(OTHER_ID, 8), 8), _frames(source, 8), atol=1e-6
    )
    # and so does the stereo leader with a chain that holds audio back
    stereo = _frames(rig.sent(), 2)
    leader = _frames(rig.handed_in(LEADER_ID, 2), 2)
    assert len(stereo) == len(leader) == frames
    np.testing.assert_allclose(leader, np.repeat(stereo[:, :1], 2, axis=1), atol=1e-4)
    # the moved member goes on in 5.1 where its 7.1 audio stops, in a channel of that format
    in_7_1 = _frames(rig.handed_in(MEMBER_ID, 8), 8)
    in_5_1 = _frames(rig.handed_in(MEMBER_ID, 6), 6)
    assert 0 < len(in_7_1) < len(in_7_1) + len(in_5_1) == frames
    np.testing.assert_allclose(in_7_1, _frames(source, 8)[: len(in_7_1)], atol=1e-6)
    np.testing.assert_allclose(in_5_1, (await _in_layout(source, 8, 6))[len(in_7_1) :], atol=1e-6)
    for channel_id in {channel_id for _, _, channel_id in rig.handed[MEMBER_ID]}:
        assert len(rig.sent_channels(channel_id)) == 1


async def test_a_stereo_member_that_gets_a_layout_goes_on_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose format gets a 5.1 layout during a stereo item goes on in a channel of it."""
    rig = _MovingSession(
        monkeypatch,
        {"item-1": 2, "item-2": 2},
        {LEADER_ID: None, MEMBER_ID: None},
        moved=MEMBER_ID,
        new_layout=6,
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is True
    assert rig.resumed_on == set()
    source = rig.source("item-1", 2) + rig.source("item-2", 2)
    in_stereo = _frames(rig.handed_in(MEMBER_ID, 2), 2)
    in_layout = _frames(rig.handed_in(MEMBER_ID, 6), 6)
    assert (
        0 < len(in_stereo) < len(in_stereo) + len(in_layout) == 2 * _CHUNKS_PER_ITEM * _CHUNK_FRAMES
    )
    np.testing.assert_array_equal(in_stereo, _frames(source, 2)[: len(in_stereo)])
    np.testing.assert_allclose(in_layout[:, :2], _frames(source, 2)[len(in_stereo) :], atol=1e-6)
    assert not in_layout[:, 2:].any()
    assert {channel_id for _, channels, channel_id in rig.handed[MEMBER_ID] if channels == 2} == {
        MAIN_CHANNEL
    }


async def test_a_format_the_commit_loop_did_not_get_to_is_set_when_the_audio_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A format that waits for audio in its layout is set once no more audio is committed."""
    rig = _MovingSession(
        monkeypatch,
        {"item-1": 6},
        {LEADER_ID: None, MEMBER_ID: 6},
        moved=MEMBER_ID,
        new_layout=None,
    )
    monkeypatch.setattr(rig.session, "_move_members", AsyncMock(return_value=False))
    monkeypatch.setattr(rig, "_set_format", lambda: rig.client_channels.update({MEMBER_ID: 2}))
    # only the audio of the layout it had is checked here: no pipeline was made for the new one
    rig.handed = {}

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is True
    assert rig.client_channels[MEMBER_ID] == 2


async def test_a_player_whose_layout_stays_is_not_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A config change that leaves the layout of a player as it is sets its format right away."""
    rig = _MovingSession(
        monkeypatch, {"item-1": 6}, {LEADER_ID: None, MEMBER_ID: 6}, moved=MEMBER_ID, new_layout=6
    )
    # the caller sets the format itself
    monkeypatch.setattr(rig, "_set_format", MagicMock(side_effect=AssertionError))
    rig.client_channels[MEMBER_ID] = 0

    async def _source(media: Any, pcm_format: AudioFormat, *args: object) -> AsyncIterator[bytes]:
        async for chunk in _LayoutSession._source(rig, media, pcm_format, *args):
            rig.left_to_session = rig.session.move_member(MEMBER_ID, rig._set_format)
            yield chunk

    rig.player.mass.streams.get_stream = MagicMock(side_effect=_source)
    rig.client_channels[MEMBER_ID] = 6

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.left_to_session is False
    assert len({channel_id for _, _, channel_id in rig.handed[MEMBER_ID]}) == 1


def test_a_session_that_does_not_play_leaves_the_format_to_its_caller() -> None:
    """Without a stream there is no audio a format has to wait for."""
    session = SendspinPlaybackSession(MagicMock())

    assert session.move_member(MEMBER_ID, MagicMock(side_effect=AssertionError)) is False
