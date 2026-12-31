"""Tests for a Sendspin session that plays a 5.1 or 7.1 source to a member with that layout."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ChannelLayout, ContentType, MediaType, PlayerType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import (
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    STEREO_SOURCES_UPMIX,
)
from music_assistant.controllers.streams.audio import LiveDspAnswer, StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.audio import fold_pcm_to_stereo, resample_pcm_audio
from music_assistant.helpers.ffmpeg import (
    get_ffmpeg_stereo_source_filter,
    get_ffmpeg_stream,
    get_fold_scale,
    get_stereo_mix_offset,
)
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import (
    SendspinPlaybackSession,
    _BufferedFfmpegProcessor,
    _HistoryChunk,
    _MemberPipeline,
    _PipelineConfig,
)
from tests.controllers.streams.test_audio_buffer import _make_mass_for_get_buffer
from tests.controllers.streams.test_multi_channel_buffer import _details
from tests.helpers.test_stereo_source_filter import (
    ABOVE,
    BELOW,
    LEFT_SPEAKERS,
    _level,
    _low,
    _place,
    _source,
)
from tests.providers.sendspin.test_dsp_channel_alignment import _FifoFFMpeg
from tests.providers.sendspin.test_per_track_playback import (
    _CHUNK_DURATION_US,
    _SAMPLE_RATE,
    _T0,
    _media,
    _next_item_in,
    _player,
    _real_sleep,
    _session,
    _TailHoldingFFMpeg,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from uuid import UUID

    from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat

LEADER_ID = "leader"
MEMBER_ID = "member"
_CHUNK_FRAMES = _SAMPLE_RATE * _CHUNK_DURATION_US // 1_000_000
_CHUNKS_PER_ITEM = 3
# the level of the one channel a station of these tests has a signal on
STATION_LEVEL = 0.25


def _pcm(channels: int) -> AudioFormat:
    """Return the session PCM format in a number of channels."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=_SAMPLE_RATE,
        bit_depth=32,
        channels=channels,
    )


def station_stereo_mix_level() -> float:
    """Return the level of a 5.1 or 7.1 station of these tests in its stereo mix."""
    centre_only = np.zeros((1, 6), dtype="<f4")
    centre_only[:, 2] = STATION_LEVEL
    return float(_frames(fold_pcm_to_stereo(centre_only.tobytes(), _pcm(6)), 2)[0, 0])


async def station_buffer(
    leader: Any, source_channels: int
) -> tuple[AudioBuffer, list[asyncio.Task[None]]]:
    """
    Return the buffer the streams controller keeps of a radio station, and the tasks that fill it.

    The station has a signal on one channel only: its centre, or its right one in stereo.

    :param leader: The player whose session pulls the station.
    :param source_channels: The channel count of the station.
    """
    details = _details(source_channels)
    details.media_type = MediaType.RADIO
    details.duration = None
    details.allow_seek = False
    details.is_realtime = True
    queue_item = SimpleNamespace(
        media_type=MediaType.RADIO, queue_id=details.queue_id, streamdetails=details
    )
    mass, _start_analysis, tasks = _make_mass_for_get_buffer()
    mass.players.get_next_play_protocol.return_value = leader

    async def _signal() -> AsyncGenerator[bytes]:
        frames = np.zeros((details.audio_format.sample_rate, source_channels), dtype="<i2")
        frames[:, min(2, source_channels - 1)] = round(STATION_LEVEL * 32768)
        for _ in range(3):
            yield frames.tobytes()

    mass.streams.audio.get_media_stream = lambda streamdetails, pcm_format, **_: get_ffmpeg_stream(
        _signal(), streamdetails.audio_format, pcm_format, chunk_size=pcm_format.pcm_sample_size
    )
    audio = StreamsAudio(mass)
    buffer = await AudioBuffer.get_buffer(
        mass,
        details,
        wait_ready=True,
        reason="test",
        stream_channels=lambda: audio.queue_item_channel_count(cast("Any", queue_item)),
    )
    return buffer, tasks


def _output_plan(*filter_params: str) -> SimpleNamespace:
    """Return the output plan of a player without DSP, or with the given filters."""
    return SimpleNamespace(
        filter_params=list(filter_params),
        dsp_config_id="dsp-config",
        output_details=SimpleNamespace(dsp=SimpleNamespace(loudness_bass_db=None)),
    )


def _frames(pcm: bytes, channels: int) -> np.ndarray:
    """Return float PCM as an array with one row per frame."""
    return np.frombuffer(pcm, dtype="<f4").reshape(-1, channels)


def _in_layout(source: np.ndarray, layout: int) -> np.ndarray:
    """
    Return the frames a member in a 5.1 or 7.1 layout plays of a source that fits in it.

    Every channel keeps its level. The surround pair of 5.1 is the side pair of 7.1, which
    follows the rear pair.

    :param source: The frames of the source.
    :param layout: The channel count of the layout.
    """
    channels = source.shape[1]
    played = np.zeros((len(source), layout), dtype=source.dtype)
    if (channels, layout) == (6, 8):
        played[:, :4] = source[:, :4]
        played[:, 6:] = source[:, 4:]
    else:
        played[:, :channels] = source
    return played


def _assert_in_layout(played: np.ndarray, source: np.ndarray) -> None:
    """
    Check that a member in a 5.1 or 7.1 layout plays a source that fits in it, see `_in_layout`.

    :param played: The frames the member plays.
    :param source: The frames of the source.
    """
    expected = _in_layout(source, played.shape[1])
    np.testing.assert_allclose(played, expected, atol=1e-6)
    # a channel the source has nothing for is silent to the last bit
    assert not played[:, ~expected.any(axis=0)].any()


def _source_chunk(item_id: str, index: int, channels: int) -> bytes:
    """Return a chunk of an item whose every sample tells its item, chunk and channel apart."""
    seed = sum(item_id.encode()) * 1000 + index * 10 + channels
    samples = np.random.default_rng(seed).uniform(-0.1, 0.1, (_CHUNK_FRAMES, channels))
    return samples.astype("<f4").tobytes()


def _front_chunk(item_id: str, index: int, channels: int) -> bytes:
    """Return a chunk of an item with a signal on its front pair only."""
    seed = sum(item_id.encode()) * 1000 + index
    frames = np.zeros((_CHUNK_FRAMES, channels), dtype="<f4")
    frames[:, :2] = np.random.default_rng(seed).uniform(-0.1, 0.1, (_CHUNK_FRAMES, 2))
    return frames.tobytes()


def _layout_owner(channels: int | None) -> SimpleNamespace:
    """Return what a session reads of a player that plays 5.1 or 7.1, or stereo for None."""
    layout = ChannelLayout(MULTI_CHANNEL_LAYOUTS[channels]) if channels is not None else None
    return SimpleNamespace(type=PlayerType.PLAYER, speaker_layout=lambda **_: layout)


class _LayoutSession:
    """A session that plays items of given channel counts to members with given layouts."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        items: dict[str, int],
        layouts: dict[str, int | None],
        *,
        start_queue_us: int = 0,
    ) -> None:
        """
        Build the session.

        :param items: Per queue item id, in play order, the channel count of its source.
        :param layouts: Per client id the channel count of its layout, None for stereo.
        :param start_queue_us: The length of the audio the first commit waits for.
        """
        self.items = items
        self.media = [_media(item_id) for item_id in items]
        player = self.player = _player()
        player.protocol_id = LEADER_ID
        player.flow_mode = False
        player._attr_current_media = self.media[0]
        player.api.group.clients = [SimpleNamespace(client_id=client_id) for client_id in layouts]
        player.mass.player_queues.get_next_item.side_effect = _next_item_in(list(items))
        player.mass.streams.get_stream = MagicMock(side_effect=self._source)
        session, self.push_stream = self.session, _ = _session(monkeypatch, player)
        self.push_stream.commit_lag = 3
        # the audio prepared for each channel, with the channel count of its format
        self.audio: dict[UUID, list[tuple[bytes, int]]] = {}
        monkeypatch.setattr(self.push_stream, "prepare_audio", self._prepare_audio)
        monkeypatch.setattr(
            session,
            "_select_session_pcm_formats",
            lambda: playback._session_pcm_formats(_SAMPLE_RATE),
        )
        monkeypatch.setattr(playback, "_START_QUEUE_US", start_queue_us)
        monkeypatch.setattr(SendspinPlaybackSession, "_wait_for_buffer_drain", AsyncMock())
        monkeypatch.setattr(session, "_member_layout", layouts.get)
        player.layout_owners = lambda: [_layout_owner(count) for count in layouts.values()]
        # what the player answers the streams controller for these layouts
        player.pull_channel_count = lambda source_channels: playback.pull_channel_count(
            {owner.speaker_layout() for owner in player.layout_owners()},
            player.flow_mode,
            source_channels,
        )
        session._members.update(layouts.keys() - {LEADER_ID})
        audio = player.mass.streams.audio
        audio.get_stereo_sources.return_value = STEREO_SOURCES_FRONT_SPEAKERS
        audio.get_player_output_plan.return_value = _output_plan()
        monkeypatch.setattr(
            session,
            "_get_item_streamdetails",
            lambda media: SimpleNamespace(
                provider="test",
                sample_rate=_SAMPLE_RATE,
                seek_position=0,
                is_realtime=False,
                decoded_audio_format=None,
                audio_format=_pcm(items[media.queue_item_id]),
            ),
        )
        monkeypatch.setattr(
            session, "_later_item_sample_rate", AsyncMock(return_value=_SAMPLE_RATE)
        )
        monkeypatch.setattr(session, "_follow_session_sample_rate", AsyncMock())
        self.history: list[_HistoryChunk] = []
        monkeypatch.setattr(
            session,
            "_fanout_history_chunk_to_join_processors",
            AsyncMock(side_effect=self.history.append),
        )

    async def play(self) -> None:
        """Play all items to the end."""
        await self.session._run_playback(self.media[0])

    def make_live_input(self) -> list[int]:
        """
        Let the only item be a live input, which the streams controller opens for the session.

        :return: The channel counts the input gets asked in, filled as it is asked.
        """
        (item_id,) = self.items
        (media,) = self.media
        media.media_type = MediaType.AUDIO_SOURCE
        asked: list[int] = []

        async def _stream(pcm_format: AudioFormat) -> AsyncIterator[bytes]:
            asked.append(pcm_format.channels)
            for index in range(_CHUNKS_PER_ITEM):
                yield _source_chunk(item_id, index, pcm_format.channels)

        self.player.mass.streams.open_audio_source_stream = AsyncMock(
            return_value=SimpleNamespace(
                streamdetails=self.session._get_item_streamdetails(media),
                stream=_stream,
                aclose=AsyncMock(),
            )
        )
        # a live input is no item of a queue
        media.queue_item_id = None
        cast("Any", self.session)._get_item_streamdetails = lambda _media: None
        return asked

    @property
    def pulled_channels(self) -> list[int]:
        """Return the channel count each item was asked from the streams controller in."""
        get_stream = cast("MagicMock", self.player.mass.streams.get_stream)
        return [call.args[1].channels for call in get_stream.call_args_list]

    def sent(self, channel_id: UUID = MAIN_CHANNEL) -> bytes:
        """Return all audio sent on a channel."""
        return b"".join(pcm for pcm, _ in self.audio.get(channel_id, []))

    def sent_channels(self, channel_id: UUID = MAIN_CHANNEL) -> set[int]:
        """Return the channel counts of the formats a channel was sent in."""
        return {channels for _, channels in self.audio.get(channel_id, [])}

    def channel_of(self, player_id: str) -> UUID:
        """Return the channel a member with a pipeline of its own gets its audio on."""
        return self.session._preassigned_channels[player_id]

    def source(self, item_id: str, channels: int) -> bytes:
        """Return all audio of an item as its source gives it in a number of channels."""
        return b"".join(
            _source_chunk(item_id, index, channels) for index in range(_CHUNKS_PER_ITEM)
        )

    def _prepare_audio(
        self, pcm: bytes, audio_format: SendspinAudioFormat, *, channel_id: UUID
    ) -> None:
        self.audio.setdefault(channel_id, []).append((pcm, audio_format.channels))

    async def _source(
        self, media: Any, pcm_format: AudioFormat, *_args: object
    ) -> AsyncIterator[bytes]:
        # the queue hands over the next item once this one plays
        self.player._attr_current_media = media
        following = self.media.index(media) + 1
        if following < len(self.media):
            assert self.session.set_next_media(self.media[following])
        for index in range(_CHUNKS_PER_ITEM):
            yield _source_chunk(media.queue_item_id, index, pcm_format.channels)


@pytest.mark.parametrize("source_channels", [1, 2, 6, 8])
async def test_a_group_without_a_layout_pulls_every_source_in_stereo(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """Without a member with a layout the session asks for stereo and never mixes down itself."""
    rig = _LayoutSession(monkeypatch, {"item-1": source_channels}, {LEADER_ID: None})
    monkeypatch.setattr(playback, "fold_pcm_to_stereo", MagicMock(side_effect=AssertionError))

    await rig.play()

    assert rig.pulled_channels == [2]
    assert rig.sent() == rig.source("item-1", 2)
    assert rig.sent_channels() == {2}
    assert all(chunk.pulled is None and chunk.pull_channels == 2 for chunk in rig.history)


@pytest.mark.parametrize(
    ("source_channels", "layout", "pulled"),
    [(6, 6, 6), (8, 8, 8), (6, 8, 6), (8, 6, 8)],
)
async def test_a_multi_channel_source_is_pulled_in_its_layout_and_sent_as_its_stereo_mix(
    monkeypatch: pytest.MonkeyPatch, source_channels: int, layout: int, pulled: int
) -> None:
    """With a layout member a 5.1 or 7.1 source keeps its layout, and stereo is its direct mix."""
    rig = _LayoutSession(
        monkeypatch, {"item-1": source_channels}, {LEADER_ID: None, MEMBER_ID: layout}
    )

    await rig.play()

    assert rig.pulled_channels == [pulled]
    source = rig.source("item-1", pulled)
    assert rig.sent() == fold_pcm_to_stereo(source, _pcm(pulled))
    assert rig.sent_channels() == {2}
    assert b"".join(chunk.pulled.pcm for chunk in rig.history if chunk.pulled) == source
    assert {chunk.pull_channels for chunk in rig.history} == {pulled}


@pytest.mark.parametrize("source_channels", [1, 2])
async def test_a_stereo_source_is_pulled_in_stereo_also_with_a_layout_member(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """A mono or stereo source is asked in stereo and sent as it comes, whoever is in the group."""
    rig = _LayoutSession(monkeypatch, {"item-1": source_channels}, {LEADER_ID: 8, MEMBER_ID: None})
    monkeypatch.setattr(playback, "fold_pcm_to_stereo", MagicMock(side_effect=AssertionError))

    await rig.play()

    assert rig.pulled_channels == [2]
    assert rig.sent() == rig.source("item-1", 2)
    assert all(chunk.pulled is None for chunk in rig.history)


@pytest.mark.parametrize(
    ("source_channels", "layouts", "continuous", "pulled"),
    [
        (6, {LEADER_ID: None, MEMBER_ID: 6}, False, 6),
        (8, {LEADER_ID: None, MEMBER_ID: 8}, False, 8),
        (8, {LEADER_ID: None, MEMBER_ID: 6}, False, 8),
        # one source, so it keeps its layout where the items of a queue share a stereo stream
        (6, {LEADER_ID: None, MEMBER_ID: 6}, True, 6),
        (2, {LEADER_ID: None, MEMBER_ID: 6}, False, 2),
        (6, {LEADER_ID: None, MEMBER_ID: None}, False, 2),
    ],
)
async def test_a_live_input_is_opened_in_its_own_layout_for_a_member_that_has_one(
    monkeypatch: pytest.MonkeyPatch,
    source_channels: int,
    layouts: dict[str, int | None],
    continuous: bool,
    pulled: int,
) -> None:
    """A 5.1 or 7.1 live input reaches a layout member in its own channels, stereo as its mix."""
    rig = _LayoutSession(monkeypatch, {"input": source_channels}, layouts)
    rig.player.flow_mode = continuous
    asked = rig.make_live_input()
    # the pulls the session keeps while the input is open
    pulls: list[dict[int, int]] = []
    monkeypatch.setattr(
        SendspinPlaybackSession,
        "_wait_for_buffer_drain",
        AsyncMock(side_effect=lambda: pulls.append(dict(rig.session._item_pulls))),
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert asked == [pulled]
    source = rig.source("input", pulled)
    assert rig.sent() == (source if pulled == 2 else fold_pcm_to_stereo(source, _pcm(pulled)))
    assert rig.sent_channels() == {2}
    if (layout := layouts[MEMBER_ID]) is not None:
        played = _frames(rig.sent(rig.channel_of(MEMBER_ID)), layout)
        if pulled <= layout:
            np.testing.assert_allclose(played[:, :pulled], _frames(source, pulled), atol=1e-6)
            assert not played[:, pulled:].any()
        else:
            assert played.any()
    # no member that joins starts a live input again
    assert pulls == [{}]


@pytest.mark.parametrize(
    ("source_channels", "layouts", "pulled"),
    [
        (2, {LEADER_ID: 6}, 2),
        (6, {LEADER_ID: 6}, 6),
        # no wider than the continuous stream of these members
        (8, {LEADER_ID: 6}, 6),
        (6, {LEADER_ID: 6, MEMBER_ID: None}, 2),
    ],
    ids=["stereo", "5.1", "7.1", "5.1 with a stereo member"],
)
async def test_a_station_on_a_continuous_player_is_pulled_as_an_item(
    monkeypatch: pytest.MonkeyPatch,
    source_channels: int,
    layouts: dict[str, int | None],
    pulled: int,
) -> None:
    """A radio station is a stream of its own on a continuous player, pulled as an item is."""
    rig = _LayoutSession(monkeypatch, {"station": source_channels}, layouts)
    rig.player.flow_mode = True
    rig.media[0].media_type = MediaType.RADIO
    pulls: list[dict[int, int]] = []
    monkeypatch.setattr(
        SendspinPlaybackSession,
        "_wait_for_buffer_drain",
        AsyncMock(side_effect=lambda: pulls.append(dict(rig.session._item_pulls))),
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    assert rig.pulled_channels == [pulled]
    assert pulls == [{0: pulled}]


async def test_a_5_1_station_on_a_continuous_player_with_a_stereo_member_plays_as_its_stereo_mix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Members with and without a layout hear the stereo mix the streams controller keeps of it."""
    rig = _LayoutSession(monkeypatch, {"station": 6}, {LEADER_ID: 6, MEMBER_ID: None})
    rig.player.flow_mode = True
    rig.player.resolve_output_protocol.return_value = rig.player
    rig.media[0].media_type = MediaType.RADIO
    buffer, tasks = await station_buffer(rig.player, 6)
    rig.player.mass.streams.get_stream = MagicMock(
        side_effect=lambda _media, pcm_format, *_: buffer.get_stream(pcm_format)
    )

    try:
        await asyncio.wait_for(rig.play(), timeout=20)
    finally:
        await asyncio.gather(*tasks)
        await buffer.clear()

    assert rig.pulled_channels == [buffer.pcm_format.channels] == [2]
    mix = station_stereo_mix_level()
    stereo = _frames(rig.sent(), 2)
    np.testing.assert_allclose(stereo[len(stereo) // 2], [mix, mix], atol=0.001)
    # the member with the layout plays it on its front pair
    played = _frames(rig.sent(rig.channel_of(LEADER_ID)), 6)
    np.testing.assert_allclose(played[len(played) // 2], [mix, mix, 0, 0, 0, 0], atol=0.001)


async def test_a_member_that_joins_while_a_change_of_format_plays_out_counts_for_the_next_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next item is opened for the members there are once the queued audio played out."""
    layouts: dict[str, int | None] = {LEADER_ID: None}
    rig = _LayoutSession(monkeypatch, {"item-1": 2, "item-2": 6}, layouts)
    session = rig.session
    # the second item plays at another rate, so the session lets its queued audio play out
    monkeypatch.setattr(session, "_later_item_sample_rate", AsyncMock(return_value=96000))
    monkeypatch.setattr(session, "_start_join_catchup", AsyncMock())
    rig.push_stream.hold_commits_after = 1
    due_when_opened: list[bool] = []
    source = rig.player.mass.streams.get_stream.side_effect

    def _source(media: Any, pcm_format: AudioFormat, *args: object) -> AsyncIterator[bytes]:
        if media is rig.media[1]:
            due_when_opened.append(session._restart_due())
        return cast("AsyncIterator[bytes]", source(media, pcm_format, *args))

    rig.player.mass.streams.get_stream.side_effect = _source
    playing = asyncio.create_task(rig.play())
    async with asyncio.timeout(20):
        while not session._producer_eof_sent:
            await _real_sleep(0)

        layouts[MEMBER_ID] = 6
        rig.player.api.group.clients.append(SimpleNamespace(client_id=MEMBER_ID))
        await session.sync_members({MEMBER_ID})
        rig.push_stream.commits_released.set()
        await playing

    assert rig.pulled_channels == [2, 6]
    # so the stream has nothing to start again for
    assert due_when_opened == [False]


async def test_the_audio_of_the_start_queue_keeps_its_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chunks the first commit joins are joined in their pulled layout too."""
    rig = _LayoutSession(
        monkeypatch, {"item-1": 6}, {LEADER_ID: 6}, start_queue_us=2 * _CHUNK_DURATION_US
    )

    await rig.play()

    first = rig.history[0]
    assert first.duration_us == 2 * _CHUNK_DURATION_US
    assert first.pulled is not None
    assert first.pcm == fold_pcm_to_stereo(first.pulled.pcm, _pcm(6))


@pytest.mark.parametrize("items", [{"item-1": 2, "item-2": 6}, {"item-1": 8, "item-2": 2}])
async def test_an_item_in_another_layout_starts_the_member_pipelines_over(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, int]
) -> None:
    """Between a stereo and a 5.1 or 7.1 item the pipelines play out and start over, gapless."""
    rig = _LayoutSession(monkeypatch, items, {LEADER_ID: None, MEMBER_ID: 8})
    session = rig.session
    monkeypatch.setattr(
        session,
        "_read_pipeline_config",
        lambda player_id: _PipelineConfig(
            requires_transform=player_id == LEADER_ID,
            filter_params=("volume=1.0",) if player_id == LEADER_ID else (),
        ),
    )
    ffmpegs: list[tuple[_TailHoldingFFMpeg, int]] = []
    flushed_when_replaced: list[bool] = []

    def _create_ffmpeg(_config: object) -> _TailHoldingFFMpeg:
        flushed_when_replaced.extend(ffmpeg._eof for ffmpeg, _ in ffmpegs)
        ffmpeg = _TailHoldingFFMpeg()
        ffmpegs.append((ffmpeg, session._pull_channels))
        return ffmpeg

    monkeypatch.setattr(session, "_create_member_ffmpeg", _create_ffmpeg)

    await rig.play()

    pulls = list(items.values())
    assert rig.pulled_channels == pulls
    assert [pull for _, pull in ffmpegs] == pulls
    assert flushed_when_replaced == [True]
    stereo = b"".join(
        rig.source(item_id, 2)
        if channels == 2
        else fold_pcm_to_stereo(rig.source(item_id, channels), _pcm(channels))
        for item_id, channels in items.items()
    )
    assert rig.sent() == stereo
    (dsp_channel,) = rig.audio.keys() - {MAIN_CHANNEL}
    # the pipeline of the stereo member with DSP loses and repeats nothing at the change
    assert rig.sent(dsp_channel) == stereo
    per_item = [
        {chunk.pull_channels for chunk in rig.history[index : index + _CHUNKS_PER_ITEM]}
        for index in (0, _CHUNKS_PER_ITEM)
    ]
    assert per_item == [{pull} for pull in pulls]


def _history(pull_channels: list[int]) -> list[_HistoryChunk]:
    """Return sent chunks, oldest first, each pulled in the given channel count."""
    return [
        _HistoryChunk(
            _T0 + index * _CHUNK_DURATION_US,
            _CHUNK_DURATION_US,
            bytes([index]),
            _T0,
            _pcm(2),
            pull_channels=channels,
        )
        for index, channels in enumerate(pull_channels)
    ]


def test_pipelines_that_start_over_warm_up_on_audio_of_the_layout_they_take() -> None:
    """The audio a pipeline settles its filters on ends where the pulled layout changes."""
    session = SendspinPlaybackSession(_player())
    session._pcm_format = _pcm(2)
    session._pull_channels = 6
    session._history.extend(_history([2, 2, 6, 6]))

    assert [chunk.pcm for chunk in session._dsp_warm_up_chunks()] == [bytes([2]), bytes([3])]


def test_an_announcement_replaces_sent_audio_of_the_layout_that_plays_only() -> None:
    """Audio sent before a change of the pulled layout is not sent again for an announcement."""
    session = SendspinPlaybackSession(_player())
    session._pcm_format = _pcm(2)
    session._pull_channels = 6
    session._history.extend(_history([2, 2, 6, 6]))
    push_stream = cast("Any", MagicMock())
    # early enough for the players to take other audio for every chunk
    push_stream.now_us.return_value = _T0 - 5_000_000
    session._announcement = cast("Any", MagicMock(lead_us=0))

    _, _, resend = session._replaceable_audio(push_stream)

    assert [chunk.pcm for chunk in resend] == [bytes([2]), bytes([3])]


def _layout_member_session(
    pull_channels: int, layout: int | None, stereo_sources: str = STEREO_SOURCES_FRONT_SPEAKERS
) -> SendspinPlaybackSession:
    """
    Return a session whose members all have a layout, or none, while an item is pulled.

    :param pull_channels: The channel count the item is pulled in.
    :param layout: The channel count of the members' layout, None for stereo members.
    :param stereo_sources: The members' stereo sources setting.
    """
    player = _player()
    audio = player.mass.streams.audio
    audio.get_stereo_sources.return_value = stereo_sources
    audio.get_player_output_plan.return_value = _output_plan("volume=0.5")
    session = SendspinPlaybackSession(player)
    session._pcm_format, session._sendspin_pcm_format = playback._session_pcm_formats(_SAMPLE_RATE)
    session._pull_channels = pull_channels
    cast("Any", session)._member_layout = lambda _player_id: layout
    return session


@pytest.mark.parametrize(
    ("pull_channels", "layout", "stereo_sources"),
    [
        (2, 6, STEREO_SOURCES_FRONT_SPEAKERS),
        (2, 8, STEREO_SOURCES_ALL_SPEAKERS),
        (2, 6, STEREO_SOURCES_UPMIX),
        (6, 6, STEREO_SOURCES_ALL_SPEAKERS),
        (8, 6, STEREO_SOURCES_UPMIX),
        (6, 8, STEREO_SOURCES_FRONT_SPEAKERS),
    ],
)
def test_a_layout_member_has_a_pipeline_that_gives_its_layout(
    pull_channels: int, layout: int, stereo_sources: str
) -> None:
    """A member with a layout always plays through a chain of its own, which ends in its layout."""
    session = _layout_member_session(pull_channels, layout, stereo_sources)

    config = session._read_pipeline_config(MEMBER_ID)

    placement = (
        get_ffmpeg_stereo_source_filter(stereo_sources, 2, layout) if pull_channels == 2 else None
    )
    assert config.requires_transform
    assert (config.input_channels, config.output_channels) == (pull_channels, layout)
    assert config.filter_params == ((placement, "volume=0.5") if placement else ("volume=0.5",))
    assert config.channel_conform is (placement is None)
    assert not config.follows_volume
    # its own filters run on its layout
    plan_call = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    assert plan_call.call_args.args[1] == _pcm(layout)
    assert plan_call.call_args.kwargs["handoff_format"] == _pcm(layout)


@pytest.mark.parametrize("pull_channels", [2, 6, 8])
def test_a_member_without_a_layout_keeps_its_pipeline(pull_channels: int) -> None:
    """A stereo member plays the session audio as before, whatever the item is pulled in."""
    session = _layout_member_session(pull_channels, None)

    config = session._read_pipeline_config(MEMBER_ID)

    assert (config.input_channels, config.output_channels) == (2, 2)
    assert config.filter_params == ("volume=0.5",)
    assert config.signature == (True, ("volume=0.5",), 2, 2, False)
    plan_call = cast("MagicMock", session.player.mass.streams.audio.get_player_output_plan)
    assert plan_call.call_args.args[1] is session._pcm_format
    assert plan_call.call_args.kwargs["handoff_format"] is session._pcm_format
    cast("MagicMock", session.player.mass.streams.audio.get_stereo_sources).assert_not_called()


def test_a_pipeline_is_another_one_when_it_takes_or_gives_other_channels() -> None:
    """The same filters on another layout make another pipeline."""
    signatures = {
        _PipelineConfig(True, (), input_channels=pull, output_channels=layout).signature
        for pull, layout in [(2, 2), (2, 6), (6, 6), (8, 6), (8, 8)]
    }

    assert len(signatures) == 5


def test_a_pipeline_on_a_layout_is_another_one_than_the_same_chain_without_a_layout() -> None:
    """The same filters and channel counts on a layout make another pipeline."""
    on_layout = _PipelineConfig(True, ("volume=0.5",), on_layout=True)

    assert on_layout.signature != _PipelineConfig(True, ("volume=0.5",)).signature


@pytest.mark.parametrize(
    ("pull_channels", "stereo_sources"),
    [(2, STEREO_SOURCES_FRONT_SPEAKERS), (2, STEREO_SOURCES_ALL_SPEAKERS), (8, "")],
)
def test_the_process_of_a_layout_member_takes_the_pulled_audio_and_gives_its_layout(
    monkeypatch: pytest.MonkeyPatch, pull_channels: int, stereo_sources: str
) -> None:
    """The filter process is started for the two layouts, and leaves a placement to its filter."""
    session = _layout_member_session(pull_channels, 6, stereo_sources)
    config = session._read_pipeline_config(MEMBER_ID)
    ffmpeg = MagicMock()
    monkeypatch.setattr(playback, "FFMpeg", ffmpeg)

    session._create_member_ffmpeg(config)

    ffmpeg.assert_called_once_with(
        audio_input="-",
        input_format=_pcm(pull_channels),
        output_format=_pcm(6),
        filter_params=list(config.filter_params),
        channel_conform=stereo_sources != STEREO_SOURCES_ALL_SPEAKERS,
    )


async def _through_pipeline(session: SendspinPlaybackSession, source: bytes) -> bytes:
    """Return what the pipeline of a member of a session makes of audio, with a real FFmpeg."""
    ffmpeg = session._create_member_ffmpeg(session._read_pipeline_config(MEMBER_ID))
    await ffmpeg.start()
    try:
        await ffmpeg.write(source)
        await ffmpeg.write_eof()
        output = b""
        while chunk := await ffmpeg.read(65536):
            output += chunk
        return output
    finally:
        await ffmpeg.close()


@pytest.mark.parametrize(("pull_channels", "layout"), [(2, 6), (2, 8), (6, 6), (8, 8), (6, 8)])
async def test_a_layout_member_plays_each_source_channel_at_its_own_level(
    pull_channels: int, layout: int
) -> None:
    """A source keeps the level of each channel it has on a member whose layout holds them."""
    session = _layout_member_session(pull_channels, layout)
    cast(
        "MagicMock", session.player.mass.streams.audio.get_player_output_plan
    ).return_value = _output_plan()
    source = _source_chunk("item", 0, pull_channels)

    played = _frames(await _through_pipeline(session, source), layout)

    assert len(played) == _CHUNK_FRAMES
    _assert_in_layout(played, _frames(source, pull_channels))


@pytest.mark.parametrize("layout", [6, 8])
@pytest.mark.parametrize("stereo_sources", [STEREO_SOURCES_ALL_SPEAKERS, STEREO_SOURCES_UPMIX])
async def test_a_layout_member_places_a_stereo_source_ahead_of_its_own_filters(
    stereo_sources: str, layout: int
) -> None:
    """A stereo source is placed as the setting of the member says, then its filters run."""
    assert _SAMPLE_RATE == 48000
    session = _layout_member_session(2, layout, stereo_sources)
    source = _source(2)

    played = _frames(await _through_pipeline(session, source.astype("<f4").tobytes()), layout)

    # the filter of the member halves the level
    np.testing.assert_allclose(played, 0.5 * _place(stereo_sources, source, layout), atol=1e-6)
    # the bass of each side on its front speaker alone
    front_left, *others_left = LEFT_SPEAKERS[layout]
    assert _level(played, front_left, BELOW[0]) == pytest.approx(0.5 * 0.25, rel=0.01)
    for speaker in others_left:
        assert _level(played, speaker, BELOW[0]) < 0.5 * 0.25 / 100
        if stereo_sources == STEREO_SOURCES_ALL_SPEAKERS:
            # the rest on every speaker of the side, as loud together as the front one alone
            share = len(LEFT_SPEAKERS[layout]) ** -0.5
            assert _level(played, speaker, ABOVE[0]) == pytest.approx(
                0.5 * 0.25 * share * (1 - _low(ABOVE[0])), rel=0.01
            )


async def test_a_7_1_source_plays_on_a_5_1_member_as_the_core_mixes_it_down() -> None:
    """A 7.1 item is brought to the 5.1 of a member by the channel conversion of the core."""
    session = _layout_member_session(8, 6)
    cast(
        "MagicMock", session.player.mass.streams.audio.get_player_output_plan
    ).return_value = _output_plan()
    source = _source_chunk("item", 0, 8)

    played = await _through_pipeline(session, source)

    expected = b"".join([chunk async for chunk in resample_pcm_audio(source, _pcm(8), _pcm(6))])
    np.testing.assert_allclose(_frames(played, 6), _frames(expected, 6), atol=1e-6)
    assert np.abs(_frames(played, 6)).max() <= 0.1


async def test_every_member_is_sent_audio_in_its_own_channel_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through items of every width each member gets its own format, chunk by chunk in step."""
    items = {"item-1": 2, "item-2": 6, "item-3": 8, "item-4": 2}
    rig = _LayoutSession(monkeypatch, items, {LEADER_ID: None, "six": 6, "eight": 8})

    await rig.play()

    assert rig.pulled_channels == [2, 6, 8, 2]
    stereo = rig.audio[MAIN_CHANNEL]
    assert len(stereo) == len(items) * _CHUNKS_PER_ITEM
    for player_id, layout in (("six", 6), ("eight", 8)):
        sent = rig.audio[rig.channel_of(player_id)]
        assert {channels for _, channels in sent} == {layout}
        # the audio really has that many channels, and every chunk the length of the stereo one
        assert [len(pcm) // (4 * layout) for pcm, _ in sent] == [
            len(pcm) // (4 * 2) for pcm, _ in stereo
        ]
    assert rig.sent_channels() == {2}
    six = _frames(rig.sent(rig.channel_of("six")), 6)
    eight = _frames(rig.sent(rig.channel_of("eight")), 8)
    item_frames = _CHUNKS_PER_ITEM * _CHUNK_FRAMES
    for index, (item_id, channels) in enumerate(items.items()):
        played = slice(index * item_frames, (index + 1) * item_frames)
        source = _frames(rig.source(item_id, channels), channels)
        if channels <= 6:
            _assert_in_layout(six[played], source)
        _assert_in_layout(eight[played], source)
    # the 7.1 item on the 5.1 member, which keeps the time of every frame
    mixed_down = b"".join(
        [chunk async for chunk in resample_pcm_audio(rig.source("item-3", 8), _pcm(8), _pcm(6))]
    )
    np.testing.assert_allclose(
        six[2 * item_frames : 3 * item_frames], _frames(mixed_down, 6), atol=1e-6
    )


@pytest.mark.parametrize("source_channels", [6, 8])
async def test_every_member_plays_a_normalized_item_as_loud_as_its_stereo_mix(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """The front pair of a 5.1 or 7.1 item is as loud on a 5.1, a 7.1 and a stereo member."""
    monkeypatch.setitem(globals(), "_source_chunk", _front_chunk)
    rig = _LayoutSession(
        monkeypatch, {"item-1": source_channels}, {LEADER_ID: None, "six": 6, "eight": 8}
    )
    rig.player.mass.streams.audio.pulled_level_offset.return_value = get_stereo_mix_offset(
        source_channels
    )

    await rig.play()

    stereo = _frames(rig.sent(), 2)
    assert np.abs(stereo).max() > 0.03
    for player_id, layout in (("six", 6), ("eight", 8)):
        played = _frames(rig.sent(rig.channel_of(player_id)), layout)
        # the offset is known to a hundredth of a dB
        np.testing.assert_allclose(played[:, :2], stereo, rtol=2e-3, atol=1e-6)


@pytest.mark.parametrize("source_channels", [6, 8])
async def test_the_level_of_the_pulled_audio_changes_on_the_first_frame_of_an_item(
    monkeypatch: pytest.MonkeyPatch, source_channels: int
) -> None:
    """An item without an offset after one with an offset is played as it is pulled."""
    items = {"item-1": source_channels, "item-2": source_channels}
    rig = _LayoutSession(monkeypatch, items, {LEADER_ID: None, MEMBER_ID: 6})
    offset = get_stereo_mix_offset(source_channels)
    rig.player.mass.streams.audio.pulled_level_offset.side_effect = [offset, None]

    await rig.play()

    played = _frames(rig.sent(rig.channel_of(MEMBER_ID)), 6)
    # what the member plays of each item without an offset
    first, second = [
        _frames(
            b"".join(
                [
                    chunk
                    async for chunk in resample_pcm_audio(
                        rig.source(item_id, source_channels), _pcm(source_channels), _pcm(6)
                    )
                ]
            ),
            6,
        )
        for item_id in items
    ]
    scale = 10 ** (offset / 20) / get_fold_scale(source_channels, 6)
    np.testing.assert_allclose(played, np.concatenate([first * scale, second]), atol=1e-6)


@pytest.mark.parametrize(
    "items",
    [{"item-1": 2, "item-2": 6, "item-3": 2}, {"item-1": 8, "item-2": 2, "item-3": 8}],
)
async def test_filters_that_hold_audio_back_lose_nothing_at_a_change_of_layout(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, int]
) -> None:
    """Chains that give their last audio only once more follows play every item whole, in step."""
    held_back = ("pan=stereo|c0=c0|c1=c0", "alimiter=limit=-2dB:level=false:asc=true:latency=true")
    rig = _LayoutSession(monkeypatch, items, {LEADER_ID: None, MEMBER_ID: 8})
    audio = rig.player.mass.streams.audio
    audio.get_stereo_sources.return_value = STEREO_SOURCES_UPMIX
    audio.get_player_output_plan.side_effect = lambda protocol_id, *_args, **_kwargs: (
        _output_plan(*held_back) if protocol_id == LEADER_ID else _output_plan()
    )

    await asyncio.wait_for(rig.play(), timeout=20)

    item_frames = _CHUNKS_PER_ITEM * _CHUNK_FRAMES
    stereo = _frames(rig.sent(), 2)
    leader = _frames(rig.sent(rig.channel_of(LEADER_ID)), 2)
    member = _frames(rig.sent(rig.channel_of(MEMBER_ID)), 8)
    assert len(stereo) == len(leader) == len(member) == len(items) * item_frames
    # the stereo member with DSP plays the left channel of the session audio on both sides
    np.testing.assert_allclose(leader, np.repeat(stereo[:, :1], 2, axis=1), atol=1e-4)
    upmix = _layout_member_session(2, 8, STEREO_SOURCES_UPMIX)
    cast(
        "MagicMock", upmix.player.mass.streams.audio.get_player_output_plan
    ).return_value = _output_plan()
    for index, (item_id, channels) in enumerate(items.items()):
        played = member[index * item_frames : (index + 1) * item_frames]
        source = rig.source(item_id, channels)
        if channels == 2:
            expected = _frames(await _through_pipeline(upmix, source), 8)
        else:
            expected = _in_layout(_frames(source, channels), 8)
        np.testing.assert_allclose(played, expected, atol=1e-4)


def _playing_layout_pipeline(session: SendspinPlaybackSession) -> _MemberPipeline:
    """Give a session a member that plays through a 5.1 pipeline, and return that pipeline."""
    config = _PipelineConfig(True, ("volume=0.5",), "dsp-config", output_channels=6, on_layout=True)
    processor = _BufferedFfmpegProcessor(
        cast("Any", _FifoFFMpeg(None, yielding_writes=False)), _pcm(6)
    )
    pipeline = _MemberPipeline(MEMBER_ID, uuid4(), config, processor)
    session._member_pipelines[MEMBER_ID] = pipeline
    return pipeline


async def test_a_layout_pipeline_leaves_a_dsp_change_to_a_restart() -> None:
    """A changed chain is not taken by a pipeline in a 5.1 or 7.1 layout, without a warning."""
    session = _layout_member_session(6, 6)
    _playing_layout_pipeline(session)
    session._short_buffer = True

    answer = await session._hand_over_dsp("dsp-config", heard_late=True)

    assert answer == LiveDspAnswer(taken=False)
    assert not session._takes_dsp_changes("dsp-config")
    cast("MagicMock", session.player.logger.warning).assert_not_called()


async def test_a_layout_pipeline_that_plays_the_chain_already_has_nothing_to_restart_for() -> None:
    """A DSP change that leaves the chain of a layout pipeline as it is counts as taken."""
    session = _layout_member_session(6, 6)
    pipeline = _playing_layout_pipeline(session)
    pipeline.config = session._read_pipeline_config(MEMBER_ID)

    answer = await session._hand_over_dsp("dsp-config", heard_late=True)

    assert answer == LiveDspAnswer(taken=True)


@pytest.mark.parametrize("pull_channels", [2, 6, 8])
@pytest.mark.parametrize("layout", [None, 6, 8])
def test_a_pipeline_is_on_a_layout_for_a_member_that_has_one(
    pull_channels: int, layout: int | None
) -> None:
    """The layout of its member says that a pipeline is on a layout, not what is pulled."""
    session = _layout_member_session(pull_channels, layout)

    assert session._read_pipeline_config(MEMBER_ID).on_layout is (layout is not None)


def _stereo_output_pipeline(session: SendspinPlaybackSession, on_layout: bool) -> _MemberPipeline:
    """
    Add a playing pipeline that gives two channels to a session, and return it.

    :param session: The session of the member.
    :param on_layout: Whether the pipeline is on a 5.1 or 7.1 layout.
    """
    config = _PipelineConfig(True, ("volume=0.5",), "dsp-config", on_layout=on_layout)
    processor = _BufferedFfmpegProcessor(
        cast("Any", _FifoFFMpeg(None, yielding_writes=False)), _pcm(2)
    )
    pipeline = _MemberPipeline(MEMBER_ID, uuid4(), config, processor)
    session._member_pipelines[MEMBER_ID] = pipeline
    return pipeline


def test_the_process_of_a_pipeline_on_a_layout_is_a_plain_one_whatever_it_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipeline on a layout that gives two channels has no stage that switches DSP live."""
    session = _layout_member_session(6, None)
    session._switching = True
    config = _PipelineConfig(True, ("volume=0.5",), input_channels=6, on_layout=True)
    ffmpeg = MagicMock()
    monkeypatch.setattr(playback, "FFMpeg", ffmpeg)

    session._create_member_ffmpeg(config)

    ffmpeg.assert_called_once_with(
        audio_input="-",
        input_format=_pcm(6),
        output_format=_pcm(2),
        filter_params=["volume=0.5"],
        channel_conform=True,
    )


@pytest.mark.parametrize(
    ("playing", "changed"),
    [(True, True), (True, False), (False, True)],
    ids=["stays on its layout", "leaves its layout", "comes on a layout"],
)
async def test_a_pipeline_on_a_layout_leaves_a_dsp_change_to_a_restart_whatever_it_gives(
    playing: bool, changed: bool
) -> None:
    """A changed chain is not taken live when the pipeline is on a layout before or after it."""
    session = _layout_member_session(2, None)
    pipeline = _stereo_output_pipeline(session, playing)
    session._short_buffer = True
    cast("Any", session)._read_pipeline_config = lambda _player_id, **_kwargs: _PipelineConfig(
        True, ("volume=0.8",), "dsp-config", on_layout=changed
    )

    answer = await session._hand_over_dsp("dsp-config", heard_late=True)

    assert answer == LiveDspAnswer(taken=False)
    assert session._takes_dsp_changes("dsp-config") is not playing
    assert pipeline.config.filter_params == ("volume=0.5",)
    cast("MagicMock", session.player.logger.warning).assert_not_called()


@pytest.mark.parametrize(("client_channels", "own_channel"), [(2, True), (1, False)])
async def test_a_client_of_a_pipeline_on_a_layout_gets_its_channel_in_the_count_it_asked_for_only(
    monkeypatch: pytest.MonkeyPatch, client_channels: int, own_channel: bool
) -> None:
    """A client whose format is not what its pipeline on a layout gives gets the stereo audio."""
    session = _layout_member_session(6, None)
    pipeline = _stereo_output_pipeline(session, on_layout=True)
    monkeypatch.setattr(
        session, "_get_member_preferred_format", lambda _player_id: _pcm(client_channels)
    )

    channel = session._resolve_channel_for_player(MEMBER_ID)

    assert channel == (pipeline.channel_id if own_channel else MAIN_CHANNEL)


async def test_a_pipeline_that_leaves_its_layout_with_the_same_chain_starts_over() -> None:
    """A pipeline on a layout does not count as playing the same chain without a layout."""
    session = _layout_member_session(2, None)
    _stereo_output_pipeline(session, on_layout=True)
    cast("Any", session)._read_pipeline_config = lambda _player_id, **_kwargs: _PipelineConfig(
        True, ("volume=0.5",), "dsp-config"
    )

    answer = await session._hand_over_dsp("dsp-config", heard_late=True)

    assert answer == LiveDspAnswer(taken=False)
