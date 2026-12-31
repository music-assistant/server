"""Tests for a member with a 5.1 or 7.1 layout that joins a playing Sendspin session."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ChannelLayout, ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import STEREO_SOURCES_FRONT_SPEAKERS
from music_assistant.helpers.ffmpeg import get_fold_scale
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.playback import (
    SendspinPlaybackSession,
    _HistoryChunk,
    _PendingChunk,
    _PipelineConfig,
    _PulledAudio,
)
from tests.helpers.test_layout_filter import _into_layout
from tests.providers.sendspin.test_dsp_channel_alignment import (
    DSP_ID,
    SAMPLE_RATE,
    SLICE_FRAMES,
    _assert_aligned,
    _FifoFFMpeg,
    _SessionHarness,
)
from tests.providers.sendspin.test_multi_channel_session import _output_plan
from tests.providers.sendspin.test_per_track_playback import (
    _CHUNK_DURATION_US,
    _T0,
    _FakePushStream,
    _player,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from uuid import UUID

LAYOUT_ID = "layout-member"
# the session sends this far ahead of what plays
SEND_AHEAD_SLICES = playback._PRODUCER_BUFFER_LIMIT_US // 100_000


def _pcm(channels: int, sample_rate: int = SAMPLE_RATE) -> AudioFormat:
    """Return the session PCM format in a number of channels."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=sample_rate,
        bit_depth=32,
        channels=channels,
    )


def _ramp_slice(index: int, channels: int) -> bytes:
    """Return slice `index` of a ramp: frame index + 1, times its number on each channel."""
    start = index * SLICE_FRAMES + 1
    frames = np.arange(start, start + SLICE_FRAMES, dtype=np.float32)
    return (frames[:, np.newaxis] * np.arange(1, channels + 1, dtype=np.float32)).tobytes()


class _ChannelFifo(_FifoFFMpeg):
    """A filter process that gives its input on the first channels of a wider output."""

    def __init__(
        self,
        on_start: Callable[[], Awaitable[None]] | None,
        input_channels: int,
        output_channels: int,
    ) -> None:
        super().__init__(on_start, yielding_writes=False)
        self._channels = (input_channels, output_channels)

    async def write(self, data: bytes) -> None:
        input_channels, output_channels = self._channels
        frames = np.frombuffer(data, dtype="<f4").reshape(-1, input_channels)
        widened = np.zeros((len(frames), output_channels), dtype="<f4")
        widened[:, :input_channels] = frames
        await super().write(widened.tobytes())


class _LayoutJoinHarness(_SessionHarness):
    """A session harness with a member that has a 5.1 layout, and a source pulled as given."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, pull_channels: int, layout: int = 6
    ) -> None:
        super().__init__(monkeypatch, dsp_ids={DSP_ID})
        self._pull_channels = pull_channels
        session = self.session
        monkeypatch.setattr(session, "_item_pull_channels", lambda _media: pull_channels)
        stereo_config = session._read_pipeline_config
        monkeypatch.setattr(
            session,
            "_read_pipeline_config",
            lambda player_id: (
                _PipelineConfig(
                    requires_transform=True,
                    filter_params=("volume=1.0",),
                    input_channels=pull_channels,
                    output_channels=layout,
                    on_layout=True,
                )
                if player_id == LAYOUT_ID
                else stereo_config(player_id)
            ),
        )
        monkeypatch.setattr(session, "_create_member_ffmpeg", self._create_channel_fifo)

    def frames(self, channel_id: UUID, channels: int) -> list[tuple[int, np.ndarray]]:
        """Return the committed chunks of a channel: the time each plays at and its frames."""
        return [
            (chunk.timestamp_us, np.frombuffer(chunk.pcm_data, dtype="<f4").reshape(-1, channels))
            for chunk in self.push_stream.get_cached_pcm_chunks(channel_id)
        ]

    def _create_channel_fifo(self, config: _PipelineConfig) -> _ChannelFifo:
        ffmpeg = _ChannelFifo(
            self.start_hooks.popleft() if self.start_hooks else None,
            config.input_channels,
            config.output_channels,
        )
        self.ffmpegs.append(ffmpeg)
        return ffmpeg

    async def _source(self) -> AsyncIterator[bytes]:
        index = 0
        while True:
            self.source_reads += 1
            while self._source_limit is not None and index >= self._source_limit:
                if self.source_ended:
                    return
                self._source_wakeup.clear()
                await self._source_wakeup.wait()
            yield _ramp_slice(index, self._pull_channels)
            index += 1


async def test_a_layout_member_that_joins_a_stereo_song_is_heard_as_soon_as_a_dsp_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the send ahead filled, a 5.1 member is given the sent audio from where a DSP one is."""
    harness = _LayoutJoinHarness(monkeypatch, pull_channels=2)
    try:
        await harness.start()
        await harness.commit(SEND_AHEAD_SLICES)

        await harness.add_member(DSP_ID)
        await harness.add_member(LAYOUT_ID)
        await harness.commit(30)

        session = harness.session
        assert not session._join_catchup
        dsp_channel = session._member_pipelines[DSP_ID].channel_id
        layout_channel = session._member_pipelines[LAYOUT_ID].channel_id
        first_played_us = harness.chunks(MAIN_CHANNEL)[0][0]
        # both from the first audio the session still holds, not from the end of what was sent
        assert harness.chunks(layout_channel)[0][0] == harness.chunks(dsp_channel)[0][0]
        assert harness.chunks(layout_channel)[0][0] == first_played_us
        _assert_aligned(harness.offsets_us(dsp_channel))
        _assert_aligned(harness.offsets_us(layout_channel))
        for _, frames in harness.frames(layout_channel, 6):
            # the stereo audio on its front pair
            np.testing.assert_array_equal(frames[:, 1], frames[:, 0] * 2)
            assert not frames[:, 2:].any()
    finally:
        await harness.close()


@pytest.mark.parametrize("layout", [6, 8])
async def test_a_layout_member_that_joins_a_5_1_item_gets_the_audio_as_it_was_pulled(
    monkeypatch: pytest.MonkeyPatch, layout: int
) -> None:
    """A member that joins a 5.1 item is given its sent audio in 5.1, at the time it plays."""
    harness = _LayoutJoinHarness(monkeypatch, pull_channels=6, layout=layout)
    try:
        await harness.start()
        await harness.commit(SEND_AHEAD_SLICES)

        await harness.add_member(LAYOUT_ID)
        await harness.commit(30)

        session = harness.session
        assert not session._join_catchup
        stereo = harness.push_stream.get_cached_pcm_chunks(MAIN_CHANNEL)
        sent = harness.frames(session._member_pipelines[LAYOUT_ID].channel_id, layout)
        # from the first audio the session still holds to the last it sent, without a hole
        assert sent[0][0] == stereo[0].timestamp_us
        end_us = sent[0][0]
        for timestamp, frames in sent:
            assert timestamp == end_us
            end_us += len(frames) * 1_000_000 // SAMPLE_RATE
        assert end_us == stereo[-1].timestamp_us + stereo[-1].duration_us
        for timestamp, frames in sent:
            first_frame = (timestamp - stereo[0].timestamp_us) * SAMPLE_RATE // 1_000_000
            ramp = np.arange(first_frame + 1, first_frame + len(frames) + 1, dtype=np.float32)
            np.testing.assert_array_equal(
                frames[:, :6], ramp[:, np.newaxis] * np.arange(1, 7, dtype=np.float32)
            )
            assert not frames[:, 6:].any()
    finally:
        await harness.close()


def _sent(
    index: int,
    pcm: bytes,
    pulled: bytes | None = None,
    channels: int = 2,
    at_mix_level: bool = False,
) -> _HistoryChunk:
    """Return a chunk that was sent, at 48 kHz."""
    return _HistoryChunk(
        _T0 + index * _CHUNK_DURATION_US,
        _CHUNK_DURATION_US,
        pcm,
        0,
        _pcm(2),
        pulled=_PulledAudio(pulled, at_mix_level) if pulled is not None else None,
        pull_channels=channels,
    )


@pytest.mark.parametrize(
    ("pull_channels", "history", "converted", "replayed"),
    [
        # a 5.1 item plays: the stereo item sent before it is brought to 5.1
        (
            6,
            [_sent(0, b"st"), _sent(1, b"er"), _sent(2, b"fold", b"five.1", 6)],
            [(b"ster", 2, 6)],
            [b"converted", b"five.1"],
        ),
        # a 5.1 item plays after a 7.1 one
        (
            6,
            [_sent(0, b"fold", b"seven.1", 8), _sent(1, b"fold", b"five.1", 6)],
            [(b"seven.1", 8, 6)],
            [b"converted", b"five.1"],
        ),
        # a stereo item plays: of the 5.1 item sent before it the stereo mix is played
        (
            2,
            [_sent(0, b"fold", b"five.1", 6), _sent(1, b"stereo")],
            [],
            [b"fold", b"stereo"],
        ),
    ],
)
async def test_a_layout_member_joining_after_a_change_of_layout_replays_older_audio_converted(
    monkeypatch: pytest.MonkeyPatch,
    pull_channels: int,
    history: list[_HistoryChunk],
    converted: list[tuple[bytes, int, int]],
    replayed: list[bytes],
) -> None:
    """Audio sent in another layout reaches a joining member's pipeline in the one it takes."""
    session = SendspinPlaybackSession(_player())
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _pcm(2)
    session._pull_channels = pull_channels
    session._history.extend(history)
    config = _PipelineConfig(
        True, (), input_channels=pull_channels, output_channels=6, on_layout=True
    )
    session_state._sync_member_pipeline = AsyncMock(return_value=SimpleNamespace(config=config))
    session_state._create_member_ffmpeg = lambda _config: _ChannelFifo(None, pull_channels, 6)
    conversions: list[tuple[bytes, int, int]] = []

    async def _resample(
        pcm: bytes, input_format: AudioFormat, output_format: AudioFormat
    ) -> AsyncIterator[bytes]:
        conversions.append((pcm, input_format.channels, output_format.channels))
        yield b"converted"

    monkeypatch.setattr(playback, "resample_pcm_audio", _resample)
    fed: list[bytes] = []

    async def _enqueue(_state: object, pcm: bytes) -> None:
        fed.append(pcm)

    session_state._enqueue_join_pcm = _enqueue
    session.pending_join_members.add(LAYOUT_ID)

    await session._start_join_catchup(LAYOUT_ID)
    await session_state._join_catchup[LAYOUT_ID].snapshot_task
    await session._clear_join_catchup()

    assert conversions == converted
    assert fed == replayed


def _front_left(channels: int, level: float) -> bytes:
    """Return a chunk with a constant level on its front left channel only."""
    frames = np.zeros((SAMPLE_RATE * _CHUNK_DURATION_US // 1_000_000, channels), "<f4")
    frames[:, 0] = level
    return frames.tobytes()


async def _join_that_folds(
    history: list[_HistoryChunk], pull_channels: int, fold_scale: float
) -> tuple[SendspinPlaybackSession, list[bytes]]:
    """
    Let a member join a session, and return the session and the audio its pipeline is given.

    :param history: The chunks that were sent, oldest first.
    :param pull_channels: The channel count that is pulled by now.
    :param fold_scale: The scale the pipeline of the member folds that by.
    """
    session = SendspinPlaybackSession(_player())
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _pcm(2)
    session._pull_channels = pull_channels
    session._history.extend(history)
    config = _PipelineConfig(
        True,
        (),
        input_channels=pull_channels,
        output_channels=6,
        on_layout=True,
        fold_scale=fold_scale,
    )
    session_state._sync_member_pipeline = AsyncMock(return_value=SimpleNamespace(config=config))
    session_state._create_member_ffmpeg = lambda _config: _ChannelFifo(None, pull_channels, 6)
    fed: list[bytes] = []

    async def _enqueue(_state: object, pcm: bytes) -> None:
        fed.append(pcm)

    session_state._enqueue_join_pcm = _enqueue
    session.pending_join_members.add(LAYOUT_ID)
    await session._start_join_catchup(LAYOUT_ID)
    await session_state._join_catchup[LAYOUT_ID].snapshot_task
    return session, fed


def _levels(fed: list[bytes], channels: int) -> list[float]:
    """Return the level of the front left channel halfway each piece of audio."""
    pieces = [np.frombuffer(pcm, "<f4").reshape(-1, channels) for pcm in fed]
    return [float(frames[len(frames) // 2, 0]) for frames in pieces]


@pytest.mark.parametrize("sent_channels", [(8, 8), (6, 6), (8, 6)])
async def test_a_layout_member_that_joins_is_given_sent_audio_at_the_level_of_its_mix(
    sent_channels: tuple[int, int],
) -> None:
    """Audio that was turned down ends at that level on a 5.1 member, whatever folds it."""
    pull_channels = sent_channels[-1]
    fold_scale = get_fold_scale(pull_channels, 6)
    history = [
        _sent(index, b"fold", _front_left(channels, 0.25), channels, True)
        for index, channels in enumerate(sent_channels)
    ]

    session, fed = await _join_that_folds(history, pull_channels, fold_scale)
    # audio that is sent while the member catches up
    await session._fanout_history_chunk_to_join_processors(
        replace(history[-1], start_time_us=_T0 + len(history) * _CHUNK_DURATION_US)
    )
    await session._clear_join_catchup()

    assert _levels(fed, pull_channels) == pytest.approx([0.25 / fold_scale] * 3, rel=1e-4)


@pytest.mark.parametrize(
    ("layout", "pull_channels"),
    [
        (ChannelLayout.LAYOUT_4_0, 6),
        (ChannelLayout.LAYOUT_3_0, 8),
        (ChannelLayout.LAYOUT_5_1, 8),
        (ChannelLayout.LAYOUT_5_1, 6),
    ],
)
async def test_a_member_that_folds_plays_sent_stereo_as_loud_as_the_wide_item_after_it(
    layout: ChannelLayout, pull_channels: int
) -> None:
    """A member that joins at the end of a stereo item, with a wide one next, hears no step."""
    history = [
        _sent(0, _front_left(2, 0.25)),
        _sent(1, b"fold", _front_left(pull_channels, 0.25), pull_channels, True),
    ]

    session, fed = await _join_that_folds(
        history, pull_channels, get_fold_scale(pull_channels, 6, layout)
    )
    await session._clear_join_catchup()

    played = [
        _into_layout(layout, np.frombuffer(pcm, "<f4").reshape(-1, pull_channels)).tobytes()
        for pcm in fed
    ]
    assert _levels(played, 6) == pytest.approx([0.25, 0.25], rel=1e-3)


async def test_a_member_that_folds_is_given_the_queued_audio_at_the_level_of_its_mix() -> None:
    """The chunks that wait for commit when a member is caught up are as loud as those sent."""
    fold_scale = get_fold_scale(8, 6)
    pulled = _PulledAudio(_front_left(8, 0.25), at_mix_level=True)
    session, fed = await _join_that_folds([_sent(0, b"fold", pulled.pcm, 8, True)], 8, fold_scale)
    pending, queued = (_PendingChunk(b"fold", _CHUNK_DURATION_US, pulled=pulled) for _ in range(2))

    await session._prefeed_pending_backlog_for_join(
        session._join_catchup[LAYOUT_ID], pending, deque([queued])
    )
    await session._clear_join_catchup()

    assert _levels(fed, 8) == pytest.approx([0.25 / fold_scale] * 3, rel=1e-4)


async def test_a_catch_up_that_started_across_a_change_of_layout_starts_over() -> None:
    """A catch-up whose processor started while the pulled layout changed is not kept."""
    session = SendspinPlaybackSession(_player())
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _pcm(2)
    session.pending_join_members.add(LAYOUT_ID)
    session_state._sync_member_pipeline = AsyncMock(
        side_effect=lambda _player_id: SimpleNamespace(
            config=_PipelineConfig(
                True, (), input_channels=session._pull_channels, output_channels=6, on_layout=True
            )
        )
    )
    session_state._feed_join_history = AsyncMock()
    ffmpegs: list[_ChannelFifo] = []

    async def _change_while_starting() -> None:
        if len(ffmpegs) == 1:
            session._pull_channels = 6

    def _create_ffmpeg(config: _PipelineConfig) -> _ChannelFifo:
        ffmpegs.append(_ChannelFifo(_change_while_starting, config.input_channels, 6))
        return ffmpegs[-1]

    session_state._create_member_ffmpeg = _create_ffmpeg

    await session._start_join_catchup(LAYOUT_ID)

    assert session_state._join_catchup[LAYOUT_ID].input_channels == 6
    assert [ffmpeg._closed for ffmpeg in ffmpegs] == [True, False]
    await session._clear_join_catchup()


class _WatchedProcess(_FifoFFMpeg):
    """A filter process that tells the channel count it takes and what it is written."""

    def __init__(
        self,
        input_channels: int,
        on_start: Callable[[], Awaitable[None]] | None,
        on_close: Callable[[], Awaitable[None]] | None,
    ) -> None:
        super().__init__(on_start, yielding_writes=False)
        self.input_channels = input_channels
        self.written = b""
        self._on_close = on_close

    async def write(self, data: bytes) -> None:
        self.written += data
        await super().write(data)

    async def close(self) -> None:
        await super().close()
        if self._on_close is not None:
            await self._on_close()


@pytest.mark.parametrize(
    ("member_id", "before", "after", "processes"),
    [
        # the pipeline and the catch-up of before the change, and those that take their place
        (LAYOUT_ID, 2, 6, [(2, True), (2, True), (6, False), (6, False)]),
        (LAYOUT_ID, 6, 2, [(6, True), (6, True), (2, False), (2, False)]),
        # a stereo member takes two channels whatever is pulled: one pipeline, one catch-up
        (DSP_ID, 2, 6, [(2, True), (2, False)]),
        (DSP_ID, 6, 2, [(2, True), (2, False)]),
    ],
    ids=["layout, stereo to 5.1", "layout, 5.1 to stereo", "stereo to 5.1", "5.1 to stereo"],
)
async def test_a_change_of_layout_while_the_pipeline_of_a_joining_member_starts(
    member_id: str, before: int, after: int, processes: list[tuple[int, bool]]
) -> None:
    """The catch-up of a member with a layout takes the channels that are pulled by then."""
    player = _player()
    player.mass.streams.audio.get_stereo_sources.return_value = STEREO_SOURCES_FRONT_SPEAKERS
    session = SendspinPlaybackSession(player)
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _pcm(2)
    session._pull_channels = before
    session_state._member_layout = {LAYOUT_ID: 6}.get
    session_state._get_output_plan = lambda player_id, *_args, **_kwargs: (
        _output_plan("volume=1.0") if player_id == DSP_ID else _output_plan()
    )
    session.pending_join_members.add(member_id)
    made: list[_WatchedProcess] = []
    clearing, joined = asyncio.Event(), asyncio.Event()
    changes: list[asyncio.Task[None]] = []

    async def _change_layout() -> None:
        # what a change of format does once the queued audio is committed
        async with session._state_lock:
            session._pull_channels = after
        await session._restart_member_pipelines()

    async def _change_while_starting() -> None:
        changes.append(asyncio.create_task(_change_layout()))
        await clearing.wait()

    async def _hold_the_restart() -> None:
        # the join goes on while the restart still clears the pipelines
        clearing.set()
        await joined.wait()

    def _create_ffmpeg(config: _PipelineConfig) -> _WatchedProcess:
        first = not made
        made.append(
            _WatchedProcess(
                config.input_channels,
                _change_while_starting if first else None,
                _hold_the_restart if first else None,
            )
        )
        return made[-1]

    session_state._create_member_ffmpeg = _create_ffmpeg

    await session._start_join_catchup(member_id)
    joined.set()
    await changes[0]

    takes = after if member_id == LAYOUT_ID else 2
    catch_up = session_state._join_catchup[member_id]
    assert catch_up.input_channels == takes
    assert [(process.input_channels, process._closed) for process in made] == processes
    # no pipeline is left from before the change
    assert {
        player_id: pipeline.config.input_channels
        for player_id, pipeline in session._member_pipelines.items()
    } == ({LAYOUT_ID: after} if member_id == LAYOUT_ID else {})
    # the next audio that is sent reaches the catch-up in the channels its process takes
    stereo, pulled = bytes(4800 * 2 * 4), bytes([1]) * (4800 * after * 4)
    await session._fanout_history_chunk_to_join_processors(
        _sent(0, stereo, pulled if after > 2 else None, after)
    )
    await catch_up.input_queue.put(None)
    await catch_up.writer_task
    assert made[-1].written == (pulled if takes > 2 else stereo)
    assert len(made[-1].written) == 4800 * made[-1].input_channels * 4
    await session._clear_join_catchup()
    await session._clear_member_pipelines()


@pytest.mark.parametrize(("before", "after"), [(2, 6), (6, 2)], ids=["to 5.1", "to stereo"])
async def test_a_change_of_layout_while_a_pipeline_on_a_layout_with_a_stereo_output_starts(
    before: int, after: int
) -> None:
    """The catch-up of a pipeline on a layout takes the pulled channels, whatever it gives."""
    player = _player()
    player.mass.streams.audio.get_stereo_sources.return_value = STEREO_SOURCES_FRONT_SPEAKERS
    session = SendspinPlaybackSession(player)
    session_state = cast("Any", session)
    session_state._playback_running = True
    session_state._push_stream = _FakePushStream()
    session._pcm_format = _pcm(2)
    session._pull_channels = before
    session_state._member_layout = {LAYOUT_ID: 6}.get
    session_state._get_output_plan = lambda *_args, **_kwargs: _output_plan()
    # a pipeline on the layout that gives two channels: its output does not tell its layout
    layout_config = session._read_pipeline_config
    session_state._read_pipeline_config = lambda player_id, **kwargs: replace(
        layout_config(player_id, **kwargs), output_channels=2
    )
    session.pending_join_members.add(LAYOUT_ID)
    made: list[_WatchedProcess] = []
    clearing, joined = asyncio.Event(), asyncio.Event()
    changes: list[asyncio.Task[None]] = []

    async def _change_layout() -> None:
        # what a change of format does once the queued audio is committed
        async with session._state_lock:
            session._pull_channels = after
        await session._restart_member_pipelines()

    async def _change_while_starting() -> None:
        changes.append(asyncio.create_task(_change_layout()))
        await clearing.wait()

    async def _hold_the_restart() -> None:
        # the join goes on while the restart still clears the pipelines
        clearing.set()
        await joined.wait()

    def _create_ffmpeg(config: _PipelineConfig) -> _WatchedProcess:
        first = not made
        made.append(
            _WatchedProcess(
                config.input_channels,
                _change_while_starting if first else None,
                _hold_the_restart if first else None,
            )
        )
        return made[-1]

    session_state._create_member_ffmpeg = _create_ffmpeg

    await session._start_join_catchup(LAYOUT_ID)
    joined.set()
    await changes[0]

    catch_up = session_state._join_catchup[LAYOUT_ID]
    assert catch_up.input_channels == after
    # the pipeline and the catch-up of before the change, and those that take their place
    assert [(process.input_channels, process._closed) for process in made] == [
        (before, True),
        (before, True),
        (after, False),
        (after, False),
    ]
    # the next audio that is sent reaches the catch-up in the channels its process takes
    stereo, pulled = bytes(4800 * 2 * 4), bytes([1]) * (4800 * after * 4)
    await session._fanout_history_chunk_to_join_processors(
        _sent(0, stereo, pulled if after > 2 else None, after)
    )
    await catch_up.input_queue.put(None)
    await catch_up.writer_task
    assert made[-1].written == (pulled if after > 2 else stereo)
    await session._clear_join_catchup()
    await session._clear_member_pipelines()
