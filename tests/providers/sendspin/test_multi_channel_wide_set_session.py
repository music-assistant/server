"""Tests for a Sendspin session that plays to a multi-channel player with a centre or surrounds."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.models.player import SupportedAudioFormat
from aiosendspin.models.types import AudioCodec
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ChannelLayout, MediaType, PlayerType, SpeakerChannel

from music_assistant.constants import (
    CONF_OUTPUT_CHANNELS,
    CONF_STEREO_SOURCES,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    STEREO_SOURCES_UPMIX,
    PlaybackMethod,
)
from music_assistant.helpers.dsp import speaker_pick_filter
from music_assistant.helpers.ffmpeg import (
    FlowLayout,
    get_ffmpeg_layout_filter,
    get_stereo_mix_offset,
)
from music_assistant.providers.sendspin.multi_channel import LAYOUT_CHANNELS, SpeakerOutput
from music_assistant.providers.sendspin.playback import (
    SendspinPlaybackSession,
    _HistoryChunk,
    _PipelineConfig,
)
from music_assistant.providers.sendspin.player import SendspinPlayer

from .test_multi_channel import (
    CENTER,
    DEN,
    FC,
    LEFT,
    RIGHT,
    SUB,
    _add_speaker,
    _group_client_ids,
    _player_id,
    # the speaker changes of the multi-channel tests take effect as quickly here
    _quick_speaker_changes,  # noqa: F401
    _sendspin,
    _set_of,
    _wait_for,
)
from .test_multi_channel_join import _ChannelFifo
from .test_multi_channel_join import _pcm as _join_pcm
from .test_multi_channel_session import (
    _CHUNKS_PER_ITEM,
    LEADER_ID,
    MEMBER_ID,
    _frames,
    _front_chunk,
    _LayoutSession,
    _output_plan,
    _pcm,
    _source_chunk,
)
from .test_multi_channel_wide_sets import (
    REAR_LEFT,
    REAR_RIGHT,
    SIDE_LEFT,
    SPEAKERS_5_1,
    _compose_wide,
    _let_stream,
)
from .test_per_track_playback import _CHUNK_DURATION_US, _T0, _FakePushStream, _media, _player

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.sendspin.multi_channel import SendspinMultiChannelPlayer

pytestmark = pytest.mark.usefixtures("virtual_clock")

C = SpeakerChannel
SET_ID = "sendspin_mc_set"
# one speaker on each channel of a 7.1, a 3.1 and a 3.0 player, by client id
SPEAKERS_7_1: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
    **SPEAKERS_5_1,
    REAR_LEFT: C.BACK_LEFT,
    REAR_RIGHT: C.BACK_RIGHT,
}
SPEAKERS_3_1: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
    LEFT: C.FRONT_LEFT,
    RIGHT: C.FRONT_RIGHT,
    CENTER: C.FRONT_CENTER,
    SUB: C.LFE,
}
STUDY_3_0: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
    "speaker-study-left": C.FRONT_LEFT,
    "speaker-study-right": C.FRONT_RIGHT,
    "speaker-study-center": C.FRONT_CENTER,
}
# the formats of a client that plays 5.1 itself, and of one that plays 7.1
SIX_CHANNELS = [
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=6, sample_rate=48000, bit_depth=24)
]
EIGHT_CHANNELS = [
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=8, sample_rate=48000, bit_depth=24)
]


def _details(channels: int) -> SimpleNamespace:
    """Return the stream details of an item whose source has a channel count."""
    return SimpleNamespace(decoded_audio_format=None, audio_format=_pcm(channels))


def _speaker_session(
    output: SpeakerOutput, pull_channels: int, pull_layout: ChannelLayout | None = None
) -> SendspinPlaybackSession:
    """
    Return a session with a member that is a speaker of a multi-channel player.

    :param output: What that speaker plays.
    :param pull_channels: The channel count the item is pulled in.
    :param pull_layout: The layout the continuous stream of the item is built in, if any.
    """
    player = _player()
    player.provider.speaker_output.side_effect = lambda client_id: (
        output if client_id == MEMBER_ID else SpeakerOutput(client_id)
    )
    player.mass.streams.audio.get_player_output_plan.return_value = _output_plan("volume=0.5")
    session = SendspinPlaybackSession(player)
    session._pcm_format = _pcm(2)
    session._pull_channels, session._pull_layout = pull_channels, pull_layout
    cast("Any", session)._queue_id = "queue"
    return session


@pytest.mark.parametrize(
    ("layout", "pull_channels", "pull_layout", "stereo_sources", "placed"),
    [
        pytest.param(ChannelLayout.LAYOUT_5_1, 2, None, STEREO_SOURCES_FRONT_SPEAKERS, True),
        pytest.param(ChannelLayout.LAYOUT_5_1, 2, None, STEREO_SOURCES_ALL_SPEAKERS, True),
        pytest.param(ChannelLayout.LAYOUT_3_1, 2, None, STEREO_SOURCES_ALL_SPEAKERS, True),
        pytest.param(ChannelLayout.LAYOUT_7_1, 2, None, None, True),
        pytest.param(ChannelLayout.LAYOUT_5_1, 6, None, STEREO_SOURCES_ALL_SPEAKERS, False),
        pytest.param(ChannelLayout.LAYOUT_7_1, 8, None, STEREO_SOURCES_ALL_SPEAKERS, False),
        pytest.param(ChannelLayout.LAYOUT_3_1, 6, None, STEREO_SOURCES_FRONT_SPEAKERS, True),
        pytest.param(ChannelLayout.LAYOUT_4_0, 6, None, STEREO_SOURCES_FRONT_SPEAKERS, True),
        pytest.param(ChannelLayout.LAYOUT_7_1, 6, None, STEREO_SOURCES_FRONT_SPEAKERS, True),
        pytest.param(
            ChannelLayout.LAYOUT_3_1,
            6,
            ChannelLayout.LAYOUT_3_1,
            STEREO_SOURCES_ALL_SPEAKERS,
            False,
            id="a continuous stream built in the layout of the player",
        ),
    ],
)
def test_a_speaker_of_a_wide_player_picks_its_channels_after_the_pull_is_brought_in_its_layout(
    layout: ChannelLayout,
    pull_channels: int,
    pull_layout: ChannelLayout | None,
    stereo_sources: str | None,
    placed: bool,
) -> None:
    """
    The chain of a speaker starts with what brings the pulled audio into the layout of its player.

    A placement for a stereo pull, a fold for a wider one, and nothing for audio that is in
    the layout already. The filters of its player then run on the stream of that layout.
    """
    output = SpeakerOutput(SET_ID, FC, True, 2, layout, stereo_sources)
    session = _speaker_session(output, pull_channels, pull_layout)
    stream_channels = 8 if layout is ChannelLayout.LAYOUT_7_1 else 6

    config = session._read_pipeline_config(MEMBER_ID)

    first = get_ffmpeg_layout_filter(
        layout, pull_channels, stereo_sources or STEREO_SOURCES_FRONT_SPEAKERS
    )
    # only audio that is in the layout already has nothing ahead of the pick
    assert (first is None) is (not placed and pull_layout is None)
    assert config.filter_params == ((first, "volume=0.5") if placed else ("volume=0.5",))
    assert (config.input_channels, config.output_channels) == (pull_channels, 2)
    assert (config.requires_transform, config.channel_conform, config.on_layout) == (
        True,
        False,
        True,
    )
    assert config.input_layout == pull_layout
    assert len(config.signature) == 5
    plan = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    assert plan.call_args.args[:2] == (SET_ID, _pcm(stream_channels))
    assert plan.call_args.kwargs == {
        "handoff_format": _pcm(stream_channels),
        "queue_id": "queue",
        "session_id": None,
        "queue_item_id": None,
        "channels": FC,
        "with_subwoofer": True,
        "publish": True,
        "wire_channels": 2,
        "player_channels": LAYOUT_CHANNELS[layout],
        # a continuous stream in the layout does not tell its stereo items
        "stereo_source": pull_channels == 2,
    }


def test_the_subwoofer_of_a_wide_player_reports_no_playback_of_its_own() -> None:
    """The main speakers report what their player plays, the subwoofer plays along."""
    output = SpeakerOutput(
        SET_ID, (C.LFE,), True, 2, ChannelLayout.LAYOUT_5_1, STEREO_SOURCES_FRONT_SPEAKERS
    )
    session = _speaker_session(output, 2)

    session._read_pipeline_config(MEMBER_ID)

    plan = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    assert plan.call_args.kwargs["queue_id"] is None
    assert plan.call_args.kwargs["stereo_source"] is True


def test_a_speaker_whose_plan_fails_still_plays_its_own_channels_only() -> None:
    """Without the filters of its player a speaker gets its channels of the stream, never all."""
    output = SpeakerOutput(SET_ID, (C.SIDE_LEFT,), False, 1, ChannelLayout.LAYOUT_5_1, None)
    session = _speaker_session(output, 6)
    plan = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    plan.side_effect = RuntimeError("no plan")

    config = session._read_pipeline_config(MEMBER_ID)

    assert config.filter_params == (speaker_pick_filter((C.SIDE_LEFT,), 6, 1),)
    assert (config.input_channels, config.output_channels) == (6, 1)
    assert not config.channel_conform


def test_a_speaker_its_player_is_not_streamed_with_plays_the_stereo_stream() -> None:
    """A speaker that waits for the start of its player has a plain stereo chain meanwhile."""
    session = _speaker_session(SpeakerOutput(SET_ID), 6)

    config = session._read_pipeline_config(MEMBER_ID)

    assert (config.input_channels, config.output_channels, config.on_layout) == (2, 2, False)
    plan = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    assert plan.call_args.args[:2] == (SET_ID, _pcm(2))
    assert plan.call_args.kwargs == {
        "handoff_format": _pcm(2),
        "queue_id": "queue",
        "session_id": None,
        "queue_item_id": None,
        "channels": None,
        "with_subwoofer": False,
        "publish": True,
    }


def _owner(layout: ChannelLayout | None, *, is_set: bool) -> SimpleNamespace:
    """Return what a session reads of the player that has the layout of a member."""
    return SimpleNamespace(
        type=PlayerType.MULTI_CHANNEL if is_set else PlayerType.PLAYER,
        speaker_layout=lambda **_: layout,
    )


_SET_5_1 = _owner(ChannelLayout.LAYOUT_5_1, is_set=True)
_SET_3_1 = _owner(ChannelLayout.LAYOUT_3_1, is_set=True)
_SET_7_1 = _owner(ChannelLayout.LAYOUT_7_1, is_set=True)
_PLAYER_5_1 = _owner(ChannelLayout.LAYOUT_5_1, is_set=False)


@pytest.mark.parametrize(
    ("owners", "flow", "queue_item", "buffered", "pulled"),
    [
        pytest.param(
            [_SET_5_1], True, True, 8, (6, ChannelLayout.LAYOUT_5_1), id="a 5.1 player alone"
        ),
        pytest.param(
            [_SET_3_1], True, True, 8, (6, ChannelLayout.LAYOUT_3_1), id="a 3.1 player alone"
        ),
        pytest.param(
            [_SET_7_1], True, True, 8, (8, ChannelLayout.LAYOUT_7_1), id="a 7.1 player alone"
        ),
        pytest.param(
            [_SET_5_1, _PLAYER_5_1],
            True,
            True,
            8,
            (6, ChannelLayout.LAYOUT_5_1),
            id="a 5.1 player with a 5.1 speaker of its own",
        ),
        pytest.param(
            [_owner(ChannelLayout.LAYOUT_5_1, is_set=True), _SET_5_1],
            True,
            True,
            8,
            (6, ChannelLayout.LAYOUT_5_1),
            id="two 5.1 players",
        ),
        pytest.param([_PLAYER_5_1], True, True, 8, (6, None), id="no multi-channel player"),
        pytest.param(
            [_SET_5_1, _SET_3_1], True, True, 8, (2, None), id="two layouts in a stream as wide"
        ),
        pytest.param([_SET_5_1, _SET_7_1], True, True, 8, (2, None), id="two layouts"),
        pytest.param([_SET_5_1, None], True, True, 8, (2, None), id="a client without a player"),
        pytest.param(
            [_SET_5_1, _owner(None, is_set=False)], True, True, 8, (2, None), id="a stereo member"
        ),
        pytest.param([_SET_5_1], False, True, 8, (6, None), id="an item of its own"),
        pytest.param(
            [_SET_5_1, _SET_3_1], False, True, 8, (6, None), id="an item of its own, two layouts"
        ),
        pytest.param(
            [_SET_5_1], True, False, 8, (6, None), id="the stream of a group, no queue item"
        ),
        pytest.param([_SET_7_1], True, True, 6, (6, None), id="buffered in another width"),
    ],
)
def test_a_continuous_stream_is_built_in_a_layout_only_for_a_queue_all_members_play_in_it(
    owners: list[Any],
    flow: bool,
    queue_item: bool,
    buffered: int,
    pulled: tuple[int, ChannelLayout | None],
) -> None:
    """
    The layout names a continuous stream of a queue that a multi-channel player plays.

    Every member plays in that layout, and the stream is as wide as it. Members in more than
    one layout share a stereo stream, also when their layouts play in streams as wide. Any
    other item is pulled without a layout: an item of its own, in the channels of its source,
    and a stream that is no item of a queue.
    """
    player = _player()
    player.flow_mode = flow
    player.layout_owners = lambda: owners
    # the most channels the streams controller buffers an item in for the player
    player.pull_channel_count = lambda _source_channels: buffered
    session = SendspinPlaybackSession(player)
    cast("Any", session)._get_item_streamdetails = lambda _media: _details(6)
    media = _media("item")
    if not queue_item:
        media.queue_item_id = None

    assert session._item_pull(media) == pulled


def test_a_station_is_never_built_in_a_layout() -> None:
    """A radio station plays as an item of its own, also on a continuous player."""
    player = _player()
    player.flow_mode = True
    player.layout_owners = lambda: [_SET_5_1]
    session = SendspinPlaybackSession(player)
    cast("Any", session)._item_pull_channels = lambda _media: 6
    media = _media("item")
    media.media_type = MediaType.RADIO

    assert session._item_pull(media) == (6, None)


class _FlowSession(_LayoutSession):
    """A session of a multi-channel player that plays one stream, with its centre speaker."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        flow: bool = True,
        layout: ChannelLayout = ChannelLayout.LAYOUT_5_1,
        stereo_sources: str = STEREO_SOURCES_ALL_SPEAKERS,
    ) -> None:
        """
        Build the session.

        :param flow: The player plays its queue as one continuous stream.
        :param layout: The layout of the player.
        :param stereo_sources: The "Stereo upmix" setting of the player.
        """
        channels = self.channels = 8 if layout is ChannelLayout.LAYOUT_7_1 else 6
        super().__init__(
            monkeypatch, {"flow": channels}, {LEADER_ID: channels, MEMBER_ID: channels}
        )
        self.player.flow_mode = flow
        self.player.layout_owners = lambda: [_owner(layout, is_set=True)]
        self.player.provider.speaker_output.side_effect = lambda client_id: (
            SpeakerOutput(SET_ID, FC, False, 2, layout, None)
            if client_id == MEMBER_ID
            else SpeakerOutput(client_id)
        )
        audio = self.player.mass.streams.audio
        audio.get_stereo_sources.return_value = stereo_sources
        audio.get_player_output_plan.side_effect = lambda protocol_id, *_args, **_kwargs: (
            _output_plan(speaker_pick_filter(FC, channels, 2))
            if protocol_id == SET_ID
            else _output_plan()
        )
        # what the session held of the item while its source was read
        self.opened: list[tuple[Any, ...]] = []

    async def _source(self, media: Any, pcm_format: Any, *args: object) -> AsyncIterator[bytes]:
        session = self.session
        self.opened.append(
            (pcm_format.channels, *args, session._pull_layout, dict(session._item_layouts))
        )
        for index in range(_CHUNKS_PER_ITEM):
            yield _source_chunk(media.queue_item_id, index, pcm_format.channels)


@pytest.mark.parametrize(
    ("layout", "stereo_sources", "flow"),
    [
        pytest.param(ChannelLayout.LAYOUT_5_1, STEREO_SOURCES_ALL_SPEAKERS, True, id="5.1"),
        pytest.param(ChannelLayout.LAYOUT_7_1, STEREO_SOURCES_FRONT_SPEAKERS, True, id="7.1"),
        pytest.param(ChannelLayout.LAYOUT_3_1, STEREO_SOURCES_UPMIX, True, id="3.1, upmix"),
        pytest.param(
            ChannelLayout.LAYOUT_5_1, STEREO_SOURCES_ALL_SPEAKERS, False, id="item by item"
        ),
    ],
)
async def test_the_continuous_stream_of_a_player_is_asked_in_its_layout(
    monkeypatch: pytest.MonkeyPatch, layout: ChannelLayout, stereo_sources: str, flow: bool
) -> None:
    """
    A session asks the continuous stream of a multi-channel player in the layout of that player.

    Placed as the player that leads plays a stereo source. Each speaker then picks its own
    channel of it, with nothing ahead of the pick; an item of its own is asked without a layout.
    """
    rig = _FlowSession(monkeypatch, flow, layout, stereo_sources)

    await rig.play()

    channels = rig.channels
    built_in = layout if flow else None
    flow_layout = FlowLayout(layout, stereo_sources)
    assert rig.opened == [
        (
            channels,
            LEADER_ID,
            flow_layout if flow else None,
            built_in,
            {0: built_in} if flow else {},
        )
    ]
    assert {chunk.pull_layout for chunk in rig.history} == {built_in}
    assert {chunk.pull_channels for chunk in rig.history} == {channels}
    # the speaker plays the centre of the stream in both channels it is sent
    source = _frames(rig.source("flow", channels), channels)
    played = _frames(rig.sent(rig.channel_of(MEMBER_ID)), 2)
    assert len(played) == len(source)
    np.testing.assert_allclose(played, np.repeat(source[:, 2:3], 2, axis=1), atol=1e-6)


@pytest.mark.parametrize("source_channels", [6, 8])
@pytest.mark.parametrize(
    "layout",
    [
        ChannelLayout.LAYOUT_3_0,
        ChannelLayout.LAYOUT_4_0,
        ChannelLayout.LAYOUT_5_0,
        ChannelLayout.LAYOUT_7_1,
    ],
)
async def test_a_set_plays_a_normalized_item_as_loud_as_its_stereo_mix(
    monkeypatch: pytest.MonkeyPatch, layout: ChannelLayout, source_channels: int
) -> None:
    """The fold into the speakers of a set does not turn an item down once more."""
    monkeypatch.setitem(globals(), "_source_chunk", _front_chunk)
    rig = _FlowSession(monkeypatch, False, layout)
    rig.items["flow"] = source_channels
    front_left = (C.FRONT_LEFT,)
    rig.player.provider.speaker_output.side_effect = lambda client_id: (
        SpeakerOutput(SET_ID, front_left, False, 2, layout, None)
        if client_id == MEMBER_ID
        else SpeakerOutput(client_id)
    )
    audio = rig.player.mass.streams.audio
    audio.get_player_output_plan.side_effect = lambda protocol_id, *_args, **_kwargs: (
        _output_plan(speaker_pick_filter(front_left, rig.channels, 2))
        if protocol_id == SET_ID
        else _output_plan()
    )
    audio.pulled_level_offset.return_value = get_stereo_mix_offset(source_channels)

    await rig.play()

    assert [asked[0] for asked in rig.opened] == [source_channels]
    stereo = _frames(rig.sent(), 2)
    assert np.abs(stereo).max() > 0.03
    played = _frames(rig.sent(rig.channel_of(MEMBER_ID)), 2)
    # the offset is known to a hundredth of a dB
    np.testing.assert_allclose(played, np.repeat(stereo[:, :1], 2, axis=1), rtol=2e-3, atol=1e-6)


async def test_a_continuous_stream_is_played_at_the_level_it_is_pulled_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streams controller sets the level of each item of a stream that all members share."""
    rig = _FlowSession(monkeypatch, True, ChannelLayout.LAYOUT_3_0)
    audio = rig.player.mass.streams.audio
    audio.pulled_level_offset.return_value = get_stereo_mix_offset(6)

    await rig.play()

    source = _frames(rig.source("flow", 6), 6)
    played = _frames(rig.sent(rig.channel_of(MEMBER_ID)), 2)
    np.testing.assert_allclose(played, np.repeat(source[:, 2:3], 2, axis=1), atol=1e-6)


async def _playing_set(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    continuous: bool,
    speakers: dict[str, SpeakerChannel | list[SpeakerChannel]] = SPEAKERS_5_1,
) -> tuple[SendspinMultiChannelPlayer, SendspinPlaybackSession, Any]:
    """
    Return a player whose session is sending it a 5.1 item, the session and the item.

    :param continuous: The player plays its queue as one continuous stream.
    :param speakers: The channels of each speaker of the player, by its client id.
    """
    monkeypatch.setattr(
        SendspinPlayer,
        "playback_method",
        PlaybackMethod.CONTINUOUS if continuous else PlaybackMethod.PLAYER_QUEUE,
    )
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, speakers)
    set_protocol = _set_of(sendspin, player)
    session = set_protocol.playback_session
    monkeypatch.setattr(session, "_get_item_streamdetails", lambda _media: _details(6))
    media = _media("item")
    session._item_starts = [(0, media)]
    session._timeline_start_us = _T0
    session._push_stream = cast("Any", SimpleNamespace(now_us=lambda: _T0 + 1_000_000))
    _let_stream(set_protocol)
    return set_protocol, session, media


@pytest.mark.parametrize(
    ("continuous", "pulled", "built_in", "due"),
    [
        pytest.param(True, 6, ChannelLayout.LAYOUT_5_1, False, id="built in its layout"),
        pytest.param(True, 6, None, True, id="a continuous stream built in no layout"),
        pytest.param(True, 6, ChannelLayout.LAYOUT_5_0, True, id="built in another layout"),
        pytest.param(True, 2, None, True, id="a continuous stream pulled in stereo"),
        pytest.param(False, 6, None, False, id="an item pulled in 5.1"),
        pytest.param(False, 2, None, True, id="an item pulled in stereo"),
    ],
)
async def test_a_stream_starts_again_when_it_was_built_in_another_layout_than_its_members_play(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    continuous: bool,
    pulled: int,
    built_in: ChannelLayout | None,
    due: bool,
) -> None:
    """A continuous stream counts by the layout it was built in, an item by its channels."""
    _, session, media = await _playing_set(mass, monkeypatch, continuous=continuous)
    session._item_pulls = {0: pulled}
    session._item_layouts = {0: built_in} if built_in is not None else {}

    assert session._item_pull(media) == (6, ChannelLayout.LAYOUT_5_1 if continuous else None)
    assert session._restart_due() is due


async def test_a_stream_starts_again_for_a_player_that_is_streamed_as_another_set_up(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player whose speakers, bass or stereo upmix changed gets them from a new stream."""
    set_protocol, session, _ = await _playing_set(mass, monkeypatch, continuous=False)
    session._item_pulls = {0: 6}
    assert not session._restart_due()

    monkeypatch.setattr(set_protocol, "stream_outdated", lambda: True)

    assert session._restart_due()


async def test_a_speaker_that_joins_a_stream_is_prepared_by_its_player(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A speaker of a wide player gets its format from its player, another member its own.

    A chain that was read for the speaker before that is read again.
    """
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    session = set_protocol.playback_session
    followed = AsyncMock()
    monkeypatch.setattr(session, "_follow_session_sample_rate", followed)
    session._pipeline_config_cache[CENTER] = cast("Any", object())
    roles[CENTER].preferred_formats.clear()

    await session._prepare_joining_member(CENTER)

    assert CENTER not in session._pipeline_config_cache
    assert [cast("Any", fmt).channels for fmt, _ in roles[CENTER].preferred_formats] == [2]
    followed.assert_not_awaited()

    await _add_speaker(sendspin, DEN, "Den")
    await session._prepare_joining_member(DEN)

    followed.assert_awaited_once_with([DEN])


async def test_a_speaker_of_a_stereo_pair_that_joins_a_stream_keeps_the_format_it_was_given(
    mass: MusicAssistant,
) -> None:
    """A stereo pair sets the format of a speaker when it takes it, not when it joins a stream."""
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(mass, sendspin, {LEFT: C.FRONT_LEFT, RIGHT: C.FRONT_RIGHT})
    session = _set_of(sendspin, player).playback_session
    roles[LEFT].preferred_formats.clear()

    await session._prepare_joining_member(LEFT)

    assert roles[LEFT].preferred_formats == []


async def test_a_speaker_whose_format_is_not_set_for_its_channels_yet_is_sent_nothing(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A speaker of a wide player never gets the whole mix while its format lags behind.

    It waits on a channel that carries no audio; a player of its own gets the stereo audio.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    session = _set_of(sendspin, player).playback_session
    sent_in = {"channels": 1}
    monkeypatch.setattr(
        session,
        "_get_member_preferred_format",
        lambda _player_id: SendspinAudioFormat(
            sample_rate=48000, bit_depth=24, channels=sent_in["channels"]
        ),
    )

    waiting = session._resolve_channel_for_player(SUB)

    assert waiting == session._unfed_channel
    assert waiting not in (MAIN_CHANNEL, *session._preassigned_channels.values())
    assert session._resolve_channel_for_player(SIDE_LEFT) == waiting

    sent_in["channels"] = 2

    own = session._resolve_channel_for_player(SUB)
    assert own not in (MAIN_CHANNEL, waiting)
    assert own == session._preassigned_channels[SUB]


def _sent(index: int, pull_layout: ChannelLayout | None) -> _HistoryChunk:
    """Return a chunk that was sent, pulled in 5.1 and built in a layout or none."""
    return _HistoryChunk(
        _T0 + index * _CHUNK_DURATION_US,
        _CHUNK_DURATION_US,
        bytes([index]),
        _T0,
        _pcm(2),
        pull_channels=6,
        pull_layout=pull_layout,
    )


def test_audio_built_in_another_layout_is_not_played_again() -> None:
    """Pipelines that start over settle on audio of the layout they take, and so does a resend."""
    built = ChannelLayout.LAYOUT_5_1
    session = SendspinPlaybackSession(_player())
    session._pcm_format = _pcm(2)
    session._pull_channels, session._pull_layout = 6, built
    session._history.extend(
        _sent(index, layout) for index, layout in enumerate([None, built, built])
    )
    push_stream = cast("Any", MagicMock())
    push_stream.now_us.return_value = _T0 - 5_000_000
    session._announcement = cast("Any", MagicMock(lead_us=0))

    _, _, resend = session._replaceable_audio(push_stream)

    assert [chunk.pcm for chunk in session._dsp_warm_up_chunks()] == [bytes([1]), bytes([2])]
    assert [chunk.pcm for chunk in resend] == [bytes([1]), bytes([2])]


async def test_a_catch_up_that_started_while_the_built_layout_changed_starts_over() -> None:
    """A member that joins gets a process for the layout the audio is built in by then."""
    session = SendspinPlaybackSession(_player())
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _join_pcm(2)
    session._pull_channels = 6
    session.pending_join_members.add(MEMBER_ID)
    session_state._sync_member_pipeline = AsyncMock(
        side_effect=lambda _player_id: SimpleNamespace(
            config=_PipelineConfig(
                True,
                (),
                input_channels=6,
                output_channels=2,
                on_layout=True,
                input_layout=session._pull_layout,
            )
        )
    )
    session_state._feed_join_history = AsyncMock()
    session_state._prepare_joining_member = AsyncMock()
    ffmpegs: list[_ChannelFifo] = []

    async def _change_while_starting() -> None:
        if len(ffmpegs) == 1:
            session._pull_layout = ChannelLayout.LAYOUT_5_1

    def _create_ffmpeg(config: _PipelineConfig) -> _ChannelFifo:
        ffmpegs.append(_ChannelFifo(_change_while_starting, config.input_channels, 2))
        return ffmpegs[-1]

    session_state._create_member_ffmpeg = _create_ffmpeg

    await session._start_join_catchup(MEMBER_ID)

    assert [ffmpeg._closed for ffmpeg in ffmpegs] == [True, False]
    await session._clear_join_catchup()


async def test_a_wide_player_that_joins_a_group_brings_the_layout_of_its_stream(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The group of a leader pulls an item in the stream of a multi-channel player that plays in it.

    A continuous stream of that group stays stereo, as the leader plays no layout.
    """
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.PLAYER_QUEUE)
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, DEN, "Den")
    den = cast("SendspinPlayer", sendspin.get_protocol(DEN))
    assert den.pull_channel_count(6) == 2

    await mass.players.cmd_set_members(
        _player_id(sendspin, DEN), player_ids_to_add=[player.player_id]
    )
    await _wait_for(lambda: set(SPEAKERS_5_1) <= {c.client_id for c in den.api.group.clients})

    assert den.layout_owners() == [den, set_protocol]
    assert den.pull_channel_count(6) == 6
    session = den.playback_session
    monkeypatch.setattr(session, "_get_item_streamdetails", lambda _media: _details(6))
    assert session._item_pull(_media("item")) == (6, None)
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    assert den.pull_channel_count(6) == 2
    assert session._item_pull(_media("item")) == (2, None)
    assert {session._member_layout(client_id) for client_id in SPEAKERS_5_1} == {6}
    assert session._member_layout(DEN) is None
    assert sendspin.speaker_output(CENTER).layout == ChannelLayout.LAYOUT_5_1


async def _join(mass: MusicAssistant, leader: Player, member_player_id: str) -> None:
    """
    Let a player join the group of a multi-channel player.

    :param leader: The multi-channel player that leads.
    :param member_player_id: The player id of the player that joins.
    """
    await _wait_for(lambda: member_player_id in leader.state.can_group_with)
    await mass.players.cmd_set_members(leader.player_id, player_ids_to_add=[member_player_id])


@pytest.mark.parametrize(
    ("speakers", "layout", "stereo_sources", "channels"),
    [
        pytest.param(
            SPEAKERS_7_1, ChannelLayout.LAYOUT_7_1, STEREO_SOURCES_FRONT_SPEAKERS, 8, id="7.1"
        ),
        pytest.param(
            SPEAKERS_3_1, ChannelLayout.LAYOUT_3_1, STEREO_SOURCES_UPMIX, 6, id="3.1, upmix"
        ),
    ],
)
async def test_a_player_hands_its_layout_and_stereo_upmix_over_with_its_continuous_stream(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    speakers: dict[str, SpeakerChannel | list[SpeakerChannel]],
    layout: ChannelLayout,
    stereo_sources: str,
    channels: int,
) -> None:
    """
    The queue of a player is read in the layout of that player, with its "Stereo upmix" setting.

    In 7.1 for a player with rear speakers, and in 5.1 for a smaller layout.
    """
    set_protocol, session, media = await _playing_set(
        mass, monkeypatch, continuous=True, speakers=speakers
    )
    assert set_protocol.player is not None
    await mass.config.save_player_config(
        set_protocol.player.player_id, {CONF_STEREO_SOURCES: stereo_sources}
    )

    assert set_protocol.pull_channel_count(None) == channels
    session._pull_channels, session._pull_layout = session._item_pull(media)
    assert (session._pull_channels, session._pull_layout) == (channels, layout)
    assert session._open_in_layout(0) == FlowLayout(layout, stereo_sources)
    assert session._item_layouts == {0: layout}


@pytest.mark.parametrize(
    ("speakers", "formats", "layout", "channels"),
    [
        (SPEAKERS_5_1, SIX_CHANNELS, ChannelLayout.LAYOUT_5_1, 6),
        (SPEAKERS_7_1, EIGHT_CHANNELS, ChannelLayout.LAYOUT_7_1, 8),
    ],
    ids=["5.1", "7.1"],
)
async def test_a_client_of_the_layout_of_a_player_joins_its_continuous_stream(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    speakers: dict[str, SpeakerChannel | list[SpeakerChannel]],
    formats: list[SupportedAudioFormat],
    layout: ChannelLayout,
    channels: int,
) -> None:
    """
    A client that plays 5.1 or 7.1 itself joins a stream that is built in that layout of a player.

    It takes that stream as it is: one process for its pipeline and one to catch up, which stay.
    """
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, speakers)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, DEN, "Den", formats=formats)
    mass.config.set_protocol_value(DEN, CONF_OUTPUT_CHANNELS, layout.value)
    await _join(mass, player, _player_id(sendspin, DEN))
    await _wait_for(lambda: DEN in _group_client_ids(set_protocol))
    den = cast("SendspinPlayer", sendspin.get_protocol(DEN))
    assert den.speaker_layout(streamed=True) == layout
    session = set_protocol.playback_session
    session_state = cast("Any", session)
    monkeypatch.setattr(session, "_get_item_streamdetails", lambda _media: _details(2))
    session._pull_channels, session._pull_layout = session._item_pull(_media("item"))
    assert (session._pull_channels, session._pull_layout) == (channels, layout)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _join_pcm(2)
    made: list[_ChannelFifo] = []

    def _create_ffmpeg(config: _PipelineConfig) -> _ChannelFifo:
        assert len(made) < 4, "the catch-up of the client starts over without end"
        made.append(_ChannelFifo(None, config.input_channels, config.output_channels))
        return made[-1]

    session_state._create_member_ffmpeg = _create_ffmpeg

    await session._start_join_catchup(DEN)

    assert session._member_pipelines[DEN].config.input_layout == layout
    assert [(ffmpeg._channels, ffmpeg._closed) for ffmpeg in made] == [
        ((channels, channels), False)
    ] * 2
    assert DEN in session_state._join_catchup
    await session._clear_join_catchup()
    await session._clear_member_pipelines()


async def test_players_of_two_layouts_share_a_stereo_stream_also_when_theirs_are_as_wide(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A 3.0 and a 5.1 player in one group get a continuous stream in stereo.

    Both play in a 5.1 stream, but each places a stereo source on its own speakers. An item
    of its own is pulled in the channels of its source for both.
    """
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.CONTINUOUS)
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    study, _ = await _compose_wide(mass, sendspin, STUDY_3_0)
    study_protocol = _set_of(sendspin, study)
    assert (set_protocol.pull_channel_count(None), study_protocol.pull_channel_count(None)) == (
        6,
        6,
    )

    await _join(mass, player, study.player_id)
    await _wait_for(lambda: set(STUDY_3_0) <= _group_client_ids(set_protocol))

    assert set_protocol.layout_owners() == [set_protocol, study_protocol]
    session = set_protocol.playback_session
    monkeypatch.setattr(session, "_get_item_streamdetails", lambda _media: _details(6))
    # what the streams controller buffers the stream in, and what the session pulls it in
    assert [set_protocol.pull_channel_count(channels) for channels in (None, 2, 6)] == [2, 2, 2]
    assert session._item_pull(_media("item")) == (2, None)
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.PLAYER_QUEUE)
    assert [set_protocol.pull_channel_count(channels) for channels in (None, 2, 6)] == [8, 2, 6]
    assert session._item_pull(_media("item")) == (6, None)
