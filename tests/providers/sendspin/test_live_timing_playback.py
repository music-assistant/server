"""Tests for Sendspin playing a live source at the play times the source provides."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import numpy as np
import pytest
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.dsp import DSPConfig
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.helpers.announcements import ANNOUNCEMENT_DUCK_LEAD_S
from music_assistant.helpers.live_timeline import MAX_DEVIATION_US
from music_assistant.helpers.live_timing import LiveTiming
from music_assistant.helpers.timeline_clock import TimelineClock
from music_assistant.models.player import PlayerMedia
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.sendspin.announce_overlay import AnnouncementOverlay
from music_assistant.providers.sendspin.playback import (
    _START_LOG_COMMITS,
    SendspinPlaybackSession,
    _JoinCatchupState,
    _MemberPipeline,
    _PipelineConfig,
    _players_live_lead_us,
    _TimelineMoveWarnings,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from aiosendspin.server.roles import Role

_SAMPLE_RATE = 48_000
_FRAME_SIZE = 4 * 2
_CHUNK_FRAMES = 4800  # one 100 ms producer slice
_CHUNK = b"\x00" * (_CHUNK_FRAMES * _FRAME_SIZE)
_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=_SAMPLE_RATE, bit_depth=32, channels=2
)
_SENDSPIN_PCM_FORMAT = SendspinAudioFormat(
    sample_rate=_SAMPLE_RATE, bit_depth=32, channels=2, sample_type="float"
)
_NOW_US = 50_000_000
_PLAY_US = _NOW_US + 1_000_000
_PLAY_NS = _PLAY_US * 1000
# frames a new anchor's resampler holds back
_HELD = 240
_CLIP_LEVEL = 0.25
_CLIP_FRAMES = 3 * _CHUNK_FRAMES


class _FakePushStream:
    """Stands in for aiosendspin's PushStream and records what gets committed."""

    def __init__(self) -> None:
        # explicit start (None in auto mode), start used and frames of each commit
        self.commits: list[tuple[int | None, int, int]] = []
        # main channel audio of each commit
        self.audio: list[bytes] = []
        # audio of the players with a stream of their own, and its format
        self.member_audio: list[tuple[bytes, SendspinAudioFormat]] = []
        # start time of the audio sent to a player that joined, for each part of it
        self.historical_starts: list[int | None] = []
        self.clears = 0
        # the roles whose stream ended with the last clear
        self.ended_roles: set[Role] = set()
        # the session that plays on this stream
        self.session: SendspinPlaybackSession
        self.is_stopped = False
        self.committed = asyncio.Event()
        # the lead the players need, which an auto mode commit is moved to
        self.players_lead_us = 0
        # how far the clock moves while a commit waits for the buffer to drain
        self.commit_wait_us = 0
        # when set, each commit stays in flight until the event is set
        self.commit_gate: asyncio.Event | None = None
        self.commit_started = asyncio.Event()
        self._now_us = _NOW_US
        self._pcm = b""
        self._cursor_us = float(_NOW_US)

    def set_live_source(self, _live: bool) -> None:
        pass

    def prepare_audio(
        self, pcm: bytes, audio_format: SendspinAudioFormat, *, channel_id: UUID
    ) -> None:
        if channel_id == MAIN_CHANNEL:
            self._pcm = pcm
        else:
            self.member_audio.append((pcm, audio_format))

    def prepare_historical_audio(
        self, *_args: object, start_time_us: int | None, **_: UUID
    ) -> None:
        self.historical_starts.append(start_time_us)

    async def commit_audio(self, *, play_start_us: int | None = None) -> int:
        # an explicit start moves the cursor, auto mode continues it
        if play_start_us is not None:
            self._cursor_us = play_start_us
        elif self.players_lead_us:
            self._cursor_us = max(self._cursor_us, self._now_us + self.players_lead_us)
        start_us = int(self._cursor_us)
        frames = len(self._pcm) // _FRAME_SIZE
        self._cursor_us += frames * 1e6 / _SAMPLE_RATE
        self.commits.append((play_start_us, start_us, frames))
        self.audio.append(self._pcm)
        self.commit_started.set()
        if self.commit_gate is not None:
            await self.commit_gate.wait()
        self.committed.set()
        return start_us

    @property
    def explicit_starts(self) -> list[int | None]:
        return [explicit for explicit, _, _ in self.commits]

    async def wait_for_commits(self, count: int) -> None:
        async with asyncio.timeout(2):
            while len(self.commits) < count:
                await asyncio.sleep(0)

    def heard_clip(self) -> list[tuple[int, int]]:
        """Return the start time and frames of each uninterrupted part of the clip."""
        parts: list[tuple[int, int]] = []
        for (_, start_us, _), pcm in zip(self.commits, self.audio, strict=True):
            audible = np.flatnonzero(np.frombuffer(pcm, np.float32)[::2] > _CLIP_LEVEL / 2)
            if not len(audible):
                continue
            clip_us = start_us + round(int(audible[0]) * 1e6 / _SAMPLE_RATE)
            if parts and abs(parts[-1][0] + parts[-1][1] * 1e6 / _SAMPLE_RATE - clip_us) < 1_000:
                parts[-1] = (parts[-1][0], parts[-1][1] + len(audible))
            else:
                parts.append((clip_us, len(audible)))
        return parts

    async def sleep_to_limit_buffer(self, _limit_us: int) -> None:
        self._now_us += self.commit_wait_us

    def now_us(self) -> int:
        return self._now_us

    def stop(self, *, keep_stream: bool = False) -> None:
        self.is_stopped = True

    def clear(self, *, end_roles: set[Role]) -> None:
        self.clears += 1
        self.ended_roles = end_roles


async def _play(
    monkeypatch: pytest.MonkeyPatch,
    timing: LiveTiming,
    source: Callable[[_FakePushStream], AsyncIterator[bytes]],
    untimed_chunks: int = 0,
    media_type: MediaType = MediaType.AUDIO_SOURCE,
    push_stream: _FakePushStream | None = None,
    clients: list[MagicMock] | None = None,
    pull_channels: int = 2,
) -> tuple[_FakePushStream, MagicMock]:
    """
    Run one playback session of a live source that provides the given timing.

    :param untimed_chunks: Chunks committed before the source knows its timing.
    :param media_type: Media type the session plays.
    :param push_stream: Push stream to use, for tests that set it up beforehand.
    :param clients: The clients of the group, a list the test can change during playback.
    :param pull_channels: Channels of the audio the source provides.
    """
    player = MagicMock()
    player.player_id = "leader"
    player.mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    player.mass.config.get_raw_player_config_value.return_value = "stereo"
    player.api.group.stop = AsyncMock()
    player.api.group.clients = clients if clients is not None else []
    player.provider.server_api.clients = player.api.group.clients
    # without a rate correction, the timeline is the raw clock the play times are on
    player.mass.timeline_clock = TimelineClock()
    provider = MagicMock(spec=PluginProvider)
    provider.get_audio_source_timing.side_effect = [None] * untimed_chunks + [timing] * 100
    player.mass.get_provider.return_value = provider
    push_stream = push_stream or _FakePushStream()
    audio = source(push_stream)
    # a line-in is opened first, and streamed through what the streams controller returns
    source_stream = MagicMock()
    source_stream.stream.return_value = audio
    source_stream.aclose = AsyncMock()
    player.mass.streams.open_audio_source_stream = AsyncMock(return_value=source_stream)
    player.mass.streams.get_stream.return_value = audio
    player.mass.streams.audio.pulled_level_offset.return_value = None

    session = SendspinPlaybackSession(player)
    monkeypatch.setattr(
        session, "_select_session_pcm_formats", lambda: (_PCM_FORMAT, _SENDSPIN_PCM_FORMAT)
    )
    push_stream.session = session
    monkeypatch.setattr(session, "_pull_channels_for", MagicMock(return_value=pull_channels))
    monkeypatch.setattr(session, "_create_push_stream", lambda: push_stream)
    monkeypatch.setattr(session, "_wait_for_buffer_drain", AsyncMock())
    monkeypatch.setattr(
        "music_assistant.providers.sendspin.playback.import_module_in_thread", AsyncMock()
    )
    await session._run_playback(
        PlayerMedia(
            uri="airplay://source",
            media_type=media_type,
            source_id="leader",
            queue_item_id="item",
        )
    )
    return push_stream, provider


async def _play_chunks(
    monkeypatch: pytest.MonkeyPatch, timing: LiveTiming, chunks: int
) -> _FakePushStream:
    async def _source(_push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for _ in range(chunks):
            yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source)
    return push_stream


def _client(min_buffer_us: int, output_delay_us: int = 0) -> MagicMock:
    role = MagicMock()
    role.get_min_buffer_us.return_value = min_buffer_us
    role.get_required_lead_time_us.return_value = min_buffer_us
    role.get_output_delay_us.return_value = output_delay_us
    client = MagicMock(active_roles=[role])
    client.connection.uses_pre_spec_177_wire = False
    return client


def _join_processor(
    monkeypatch: pytest.MonkeyPatch, session: SendspinPlaybackSession, **attributes: object
) -> list[MagicMock]:
    """
    Have a player with DSP in the group, and return the DSP processors that get started for it.

    :param attributes: Attributes for each of those processors.
    """
    processors: list[MagicMock] = []

    async def _start() -> None:
        # as slow as the commit loop needs to get at its next chunk
        for _ in range(50):
            await asyncio.sleep(0)

    async def _never(_duration_us: int) -> bytes:
        await asyncio.Event().wait()
        return b""

    def _processor(*_args: object) -> MagicMock:
        processor = MagicMock(
            start=AsyncMock(side_effect=_start),
            push=AsyncMock(),
            drain_forever=AsyncMock(),
            close=AsyncMock(),
            read_duration_us=_never,
            produced_output_us=0,
        )
        processor.configure_mock(**attributes)
        processors.append(processor)
        return processor

    monkeypatch.setattr(
        "music_assistant.providers.sendspin.playback._BufferedFfmpegProcessor", _processor
    )
    config = _PipelineConfig(requires_transform=True, filter_params=())
    # until the player caught up, its own processor has nothing to read
    pipeline = _MemberPipeline("joining", uuid4(), config, processor=_processor())
    processors.clear()
    monkeypatch.setattr(session, "_sync_member_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(session, "_create_member_ffmpeg", MagicMock())
    session._member_pipelines["joining"] = pipeline
    return processors


def _overlay() -> AnnouncementOverlay:
    clip = np.full(_CLIP_FRAMES * 2, _CLIP_LEVEL, dtype=np.float32).tobytes()
    return AnnouncementOverlay(clip, _PCM_FORMAT)


async def test_commits_at_the_sources_play_times(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence is dropped, the audio anchors at its play time and then continues in auto mode."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_silence(0, _CHUNK_FRAMES)
    for i in range(3):
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000)

    push_stream = await _play_chunks(monkeypatch, timing, 4)

    assert push_stream.explicit_starts == [_PLAY_US, None, None]
    assert push_stream.commits[0][2] == _CHUNK_FRAMES - _HELD


@pytest.mark.parametrize(
    ("jump_us", "explicit_starts", "second_frames"),
    [
        pytest.param(1_500, [_PLAY_US, None], _CHUNK_FRAMES, id="offset_is_steered"),
        pytest.param(30_000, [_PLAY_US, _PLAY_US + 130_000], _CHUNK_FRAMES - _HELD, id="gap"),
        # the 240 frames the resampler holds back are already part of the timeline
        pytest.param(-30_000, [_PLAY_US, None], _CHUNK_FRAMES - 1440, id="overlap_is_skipped"),
    ],
)
async def test_breaks_in_the_play_times(
    monkeypatch: pytest.MonkeyPatch,
    jump_us: int,
    explicit_starts: list[int | None],
    second_frames: int,
) -> None:
    """Only a jump forward is committed at an explicit time, never one into committed audio."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
    timing.add_audio(_CHUNK_FRAMES, (_PLAY_US + 100_000 + jump_us) * 1000)

    push_stream = await _play_chunks(monkeypatch, timing, 2)

    assert push_stream.explicit_starts == explicit_starts
    assert push_stream.commits[1][2] == pytest.approx(second_frames, abs=1)


async def test_player_with_a_layout_gets_the_same_part_of_the_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5.1 player in the group gets its own channels, cut and resampled like the stereo audio."""
    timing = LiveTiming(_SAMPLE_RATE)
    levels = np.arange(1, 7, dtype=np.float32) / 10

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        processor = MagicMock(
            push=AsyncMock(),
            close=AsyncMock(),
            write_eof=AsyncMock(),
            read_duration_us=AsyncMock(return_value=np.tile(levels, _CHUNK_FRAMES).tobytes()),
        )
        config = _PipelineConfig(requires_transform=True, filter_params=(), output_channels=6)
        pipeline = _MemberPipeline("surround", uuid4(), config, processor=processor)
        session = push_stream.session
        session._members.add("surround")
        session._member_pipelines["surround"] = pipeline
        monkeypatch.setattr(session, "_sync_member_pipeline", AsyncMock(return_value=pipeline))
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        yield _CHUNK
        # repeats 30 ms of the audio before it, which is cut off
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 70_000_000)
        yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source)

    frames = [len(pcm) // (6 * 4) for pcm, _ in push_stream.member_audio]
    assert frames == [frames for _, _, frames in push_stream.commits]
    assert frames[1] == pytest.approx(_CHUNK_FRAMES - 1440, abs=1)
    for pcm, audio_format in push_stream.member_audio:
        assert audio_format.channels == 6
        middle = np.frombuffer(pcm, np.float32).reshape(-1, 6)[len(pcm) // 48]
        assert middle == pytest.approx(levels, abs=0.01)


async def test_history_keeps_all_channels_of_a_multichannel_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that joins or starts over gets all channels, cut and resampled like the stereo."""
    timing = LiveTiming(_SAMPLE_RATE)
    levels = np.arange(1, 7, dtype=np.float32) / 10
    chunk = np.tile(levels, _CHUNK_FRAMES).tobytes()
    history = []

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        yield chunk
        # repeats 30 ms of the audio before it, which is cut off
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 70_000_000)
        yield chunk
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 170_000_000)
        yield chunk
        await push_stream.wait_for_commits(3)
        history.extend(list(push_stream.session._history)[:2])

    push_stream, _ = await _play(monkeypatch, timing, _source, pull_channels=6)

    assert len(history) == 2
    for sent, (_, _, frames) in zip(history, push_stream.commits, strict=False):
        assert sent.pulled is not None
        pulled = np.frombuffer(sent.pulled.pcm, np.float32).reshape(-1, 6)
        assert len(pulled) == frames
        assert pulled[frames // 2] == pytest.approx(levels, abs=0.01)


async def test_late_audio_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audio due before it can reach the clients is dropped, later audio anchors anew."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, (_NOW_US - 500_000) * 1000)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)

    push_stream = await _play_chunks(monkeypatch, timing, 2)

    assert push_stream.explicit_starts == [_PLAY_US]


async def test_players_catch_up_when_one_that_needs_a_long_lead_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What one player had the whole group wait for is won back once it left the group."""
    chunks = 40
    timing = LiveTiming(_SAMPLE_RATE)
    for i in range(chunks):
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000)
    clients = [_client(min_buffer_us=1_500_000), _client(min_buffer_us=200_000)]
    push_stream = _FakePushStream()
    push_stream.players_lead_us = 1_500_000

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for i in range(chunks):
            if i == chunks // 2:
                await push_stream.wait_for_commits(i)
                del clients[0]
                push_stream.players_lead_us = 200_000
            yield _CHUNK
            # by then the players catch up, and the audio skipped for that is not committed
            if i <= chunks - 10:
                await push_stream.wait_for_commits(i)
            if i <= chunks - 9:
                push_stream._now_us += 100_000

    await _play(monkeypatch, timing, _source, push_stream=push_stream, clients=clients)

    _, start_us, _ = push_stream.commits[5]
    assert start_us - (_PLAY_US + 500_000) >= 500_000
    # caught up in one cut: the audio the resampler holds back comes first
    _, start_us, _ = push_stream.commits[-1]
    held_us = _HELD * 1_000_000 // _SAMPLE_RATE
    assert start_us == pytest.approx(_PLAY_US + (chunks - 1) * 100_000 - held_us, abs=1_000)


@pytest.mark.parametrize(
    ("max_lead", "later_us"),
    [
        pytest.param(None, 0, id="unknown"),
        pytest.param(0.0, 950_000, id="handed_over_when_it_is_due"),
        pytest.param(0.5, 450_000, id="handed_over_too_late"),
        pytest.param(2.0, 0, id="handed_over_early_enough"),
    ],
)
async def test_a_source_that_hands_its_audio_over_late_plays_later(
    monkeypatch: pytest.MonkeyPatch, max_lead: float | None, later_us: int
) -> None:
    """The audio plays as much later as the players need, instead of being moved again and again."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.max_lead = max_lead
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)

    async def _source(_push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        yield _CHUNK

    clients = [_client(min_buffer_us=700_000), _client(min_buffer_us=300_000)]
    push_stream, _ = await _play(monkeypatch, timing, _source, clients=clients)

    assert push_stream.explicit_starts == [_PLAY_US + later_us]


@pytest.mark.parametrize(
    ("players", "lead_us"),
    [
        pytest.param([], 0, id="no_players"),
        pytest.param([(200_000, 0), (1_500_000, 0)], 1_500_000, id="longest_buffer"),
        pytest.param([(200_000, 100_000), (250_000, 0)], 300_000, id="output_delay"),
        pytest.param([(0, 100_000)], 150_000, id="least_lead_of_aiosendspin"),
    ],
)
def test_lead_the_players_need_for_live_audio(players: list[tuple[int, int]], lead_us: int) -> None:
    """The player that needs its audio soonest decides for the group."""
    assert _players_live_lead_us([_client(*player) for player in players]) == lead_us


async def test_flush_clears_the_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """A flush clears what the clients hold and drops audio from before it."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 100_000_000)

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        yield _CHUNK
        await asyncio.wait_for(push_stream.committed.wait(), 2)
        timing.new_epoch()
        await asyncio.sleep(0)
        yield _CHUNK

    old_client = _client(500_000)
    old_client.connection.uses_pre_spec_177_wire = True

    push_stream, _ = await _play(
        monkeypatch, timing, _source, clients=[_client(500_000), old_client]
    )

    assert push_stream.explicit_starts == [_PLAY_US]
    assert push_stream.clears == 1
    # an old client only plays on after a clear once its stream starts again
    assert push_stream.ended_roles == set(old_client.active_roles)


@pytest.mark.parametrize("sent", ["audio", "audio_on_its_way", "silence"])
async def test_joining_player_with_dsp_starts_over_with_audio_that_is_dropped(
    monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    """
    A player still joining takes the new audio at its play time, not after what was dropped.

    The group plays on meanwhile.
    """
    timing = LiveTiming(_SAMPLE_RATE)
    new_us = _PLAY_US + 150_000
    processors: list[MagicMock] = []
    joining: list[_JoinCatchupState] = []

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        session = push_stream.session
        processors_started = _join_processor(monkeypatch, session)
        if sent == "silence":
            # the server's silence, sent while the source has no play times yet
            timing.add_silence(0, _CHUNK_FRAMES)
        else:
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        yield _CHUNK
        await push_stream.wait_for_commits(1)
        await asyncio.sleep(0)
        await session.add_member("joining")
        if sent == "audio_on_its_way":
            push_stream.commit_gate = asyncio.Event()
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 100_000_000)
            yield _CHUNK
            await push_stream.wait_for_commits(2)
        if sent != "silence":
            timing.new_epoch()
        if push_stream.commit_gate is not None:
            async with asyncio.timeout(2):
                while not push_stream.clears:
                    await asyncio.sleep(0)
            push_stream.commit_gate.set()
        commits = len(push_stream.commits)
        for i in range(3):
            timing.add_audio(_CHUNK_FRAMES, new_us * 1000 + i * 100_000_000)
            yield b"\x01" * len(_CHUNK)
        await push_stream.wait_for_commits(commits + 3)
        async with asyncio.timeout(2):
            while not processors_started[-1].push.await_count:
                await asyncio.sleep(0)
        processors.extend(processors_started)
        joining.append(session._join_catchup["joining"])

    push_stream, _ = await _play(
        monkeypatch, timing, _source, untimed_chunks=1 if sent == "silence" else 0
    )

    assert push_stream.clears == 1
    assert joining[0].first_history_start_us == new_us
    # nothing of what was dropped
    assert all(any(call.args[0]) for call in processors[-1].push.await_args_list)
    # the first catch-up was stopped
    assert len(processors) == 2
    processors[0].close.assert_awaited_once()


async def test_player_with_dsp_gets_no_dropped_audio_when_it_joins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flush that comes while a player is let in leaves it with the audio from there on only."""
    timing = LiveTiming(_SAMPLE_RATE)
    new_us = _PLAY_US + 150_000
    reads: list[int] = []

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        async def _push(pcm: bytes) -> None:
            if any(pcm):
                # the chunk after the join: the player caught up and is let in
                timing.new_epoch()
                while not push_stream.clears:
                    await asyncio.sleep(0)

        async def _read(duration_us: int) -> bytes:
            reads.append(duration_us)
            return bytes(duration_us * _SAMPLE_RATE // 1_000_000 * _FRAME_SIZE)

        _join_processor(
            monkeypatch,
            push_stream.session,
            push=_push,
            read_duration_us=_read,
            produced_output_us=10**9,
        )
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        yield _CHUNK
        await push_stream.wait_for_commits(1)
        await asyncio.sleep(0)
        await push_stream.session.add_member("joining")
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 100_000_000)
        yield b"\x01" * len(_CHUNK)
        while not push_stream.clears:
            await asyncio.sleep(0)
        for i in range(3):
            timing.add_audio(_CHUNK_FRAMES, new_us * 1000 + i * 100_000_000)
            yield _CHUNK
        await push_stream.wait_for_commits(4)

    async with asyncio.timeout(5):
        push_stream, _ = await _play(monkeypatch, timing, _source)

    assert push_stream.explicit_starts == [_PLAY_US, new_us, None, None]
    assert push_stream.historical_starts == []
    # all that was sent before the flush, then chunk by chunk with the group
    assert reads == pytest.approx([95_000, *[100_000] * 4], abs=1_000)


async def test_flush_after_the_stream_was_replaced_leaves_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flush arriving once the next playback stopped this stream doesn't clear anything."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 100_000_000)

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        yield _CHUNK
        await asyncio.wait_for(push_stream.committed.wait(), 2)
        # the next playback stopped this stream; its clients and history aren't ours anymore
        push_stream.is_stopped = True
        timing.new_epoch()
        await asyncio.sleep(0)
        yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source)

    assert push_stream.clears == 0


async def test_timing_found_after_the_first_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence sent before the source knows its timing does not keep the session untimed."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_silence(0, _CHUNK_FRAMES)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)

    async def _source(_push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for _ in range(2):
            yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source, untimed_chunks=1)

    assert push_stream.explicit_starts == [None, _PLAY_US]
    # the silence went out on Sendspin's own timeline, and must not overlap the play times
    assert push_stream.clears == 1


async def test_queue_track_does_not_look_for_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only live AudioSources can carry play times, so other media skip the lookup."""

    async def _source(_push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for _ in range(3):
            yield _CHUNK

    push_stream, provider = await _play(
        monkeypatch, LiveTiming(_SAMPLE_RATE), _source, media_type=MediaType.TRACK
    )

    provider.get_audio_source_timing.assert_not_called()
    # all of it continues Sendspin's own timeline (the start of a track may go out as one commit)
    assert set(push_stream.explicit_starts) == {None}
    assert sum(frames for _, _, frames in push_stream.commits) == 3 * _CHUNK_FRAMES


async def test_flush_during_the_first_commit_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    """A flush while the first timed commit is still in flight clears the clients."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
    push_stream = _FakePushStream()
    push_stream.commit_gate = asyncio.Event()

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        yield _CHUNK
        await asyncio.wait_for(push_stream.commit_started.wait(), 2)
        timing.new_epoch()
        await asyncio.sleep(0)
        assert push_stream.commit_gate is not None
        push_stream.commit_gate.set()

    push_stream, _ = await _play(monkeypatch, timing, _source, push_stream=push_stream)

    assert push_stream.explicit_starts == [_PLAY_US]
    assert push_stream.clears == 1


async def test_flush_anchors_the_next_audio_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a flush the next audio plays at its own time, even before the old timeline end."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        yield _CHUNK
        await asyncio.wait_for(push_stream.committed.wait(), 2)
        timing.new_epoch()
        await asyncio.sleep(0)
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + 50_000_000)
        yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source)

    assert push_stream.explicit_starts == [_PLAY_US, _PLAY_US + 50_000]
    assert push_stream.clears == 1


@pytest.mark.parametrize("jump_ms", [30, -30])
async def test_following_the_play_times_is_no_gap(
    monkeypatch: pytest.MonkeyPatch, jump_ms: int
) -> None:
    """A new anchor and skipped audio move the timeline on purpose, not as a gap."""
    moves: list[int] = []
    monkeypatch.setattr(
        _TimelineMoveWarnings,
        "add",
        lambda _self, moved_us, _lead_us, _now_us: moves.append(moved_us),
    )
    chunks = _START_LOG_COMMITS + 5
    jump_at = _START_LOG_COMMITS + 2
    timing = LiveTiming(_SAMPLE_RATE)
    for i in range(chunks):
        jump_ns = jump_ms * 1_000_000 if i >= jump_at else 0
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000 + jump_ns)

    push_stream = await _play_chunks(monkeypatch, timing, chunks)

    anchored = push_stream.explicit_starts[jump_at] is not None
    assert anchored == (jump_ms > 0)
    assert moves == []


@pytest.mark.parametrize("dropped", ["silence", "flushed", "flushed_on_its_way", "late"])
async def test_announcement_after_dropped_audio_is_heard_whole(
    monkeypatch: pytest.MonkeyPatch, dropped: str
) -> None:
    """Audio that was left out before an announcement takes nothing off the start of its clip."""
    timing = LiveTiming(_SAMPLE_RATE)
    overlay = _overlay()

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        if dropped == "flushed_on_its_way":
            push_stream.commit_gate = asyncio.Event()
        yield _CHUNK
        await push_stream.wait_for_commits(1)
        if push_stream.commit_gate is not None:
            await asyncio.sleep(0)
            timing.new_epoch()
            async with asyncio.timeout(2):
                while not push_stream.clears:
                    await asyncio.sleep(0)
            push_stream.commit_gate.set()
        for i in range(1, 11):
            if dropped in ("silence", "flushed_on_its_way"):
                timing.add_silence(_CHUNK_FRAMES, _CHUNK_FRAMES)
            else:
                play_ns = _PLAY_NS if dropped == "flushed" else (_NOW_US - 5_000_000) * 1000
                timing.add_audio(_CHUNK_FRAMES, play_ns + i * 100_000_000)
        if dropped == "flushed":
            timing.new_epoch()
        for _ in range(10):
            yield _CHUNK
        for i in range(25):
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + (11 + i) * 100_000_000)
            yield _CHUNK
            await push_stream.wait_for_commits(2 + i)
            if i == 0:
                assert push_stream.session.mix_announcement(overlay)

    push_stream, _ = await _play(monkeypatch, timing, _source)

    # it starts with the audio that follows what was sent when it was asked for
    start_us = await overlay.wait_started()
    assert start_us == pytest.approx(_PLAY_US + 1_200_000, abs=6_000)
    assert start_us is not None
    heard = push_stream.heard_clip()
    assert [frames for _, frames in heard] == pytest.approx([_CLIP_FRAMES], abs=10)
    assert heard[0][0] == pytest.approx(start_us + ANNOUNCEMENT_DUCK_LEAD_S * 1_000_000, abs=6_000)


async def test_announcement_is_planned_after_the_audio_that_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start offered to a group is the one the session makes: timed audio plays out."""
    timing = LiveTiming(_SAMPLE_RATE)
    offered: list[int | None] = []

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for i in range(8):
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000)
            yield _CHUNK
            await push_stream.wait_for_commits(1 + i)
        offered.append(push_stream.session.earliest_announcement_us())

    await _play(monkeypatch, timing, _source)

    assert offered == [pytest.approx(_PLAY_US + 800_000, abs=6_000)]


async def test_announcement_to_a_group_starts_on_time_after_a_long_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence that was left out doesn't delay an announcement that waits for the group's start."""
    timing = LiveTiming(_SAMPLE_RATE)
    overlay = _overlay()
    push_stream = _FakePushStream()
    push_stream.players_lead_us = 300_000

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
        yield _CHUNK
        await push_stream.wait_for_commits(1)
        for i in range(60):
            timing.add_silence(_CHUNK_FRAMES, _CHUNK_FRAMES)
            yield _CHUNK
            for _ in range(20):
                await asyncio.sleep(0)
            push_stream._now_us += 100_000
            if i == 30:
                overlay.not_before_us = push_stream.session.earliest_announcement_us()
                assert push_stream.session.mix_announcement(overlay)

    await _play(monkeypatch, timing, _source, push_stream=push_stream)

    start_us = await overlay.wait_started()
    assert start_us is not None
    assert overlay.not_before_us is not None
    # with the audio that is sent next
    assert 0 <= start_us - overlay.not_before_us <= 100_000


async def test_track_skip_during_an_announcement_leaves_it_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clip plays on over a flush and the silence after it, then the play times apply again."""
    timing = LiveTiming(_SAMPLE_RATE)
    overlay = _overlay()
    next_track_us = _PLAY_US + 1_500_000

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        for i in range(7):
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000)
            yield _CHUNK
            await push_stream.wait_for_commits(1 + i)
            if i == 0:
                assert push_stream.session.mix_announcement(overlay)
        # the skip comes with the first third of the clip sent and none of it heard
        sent = [frames for _, frames in push_stream.heard_clip()]
        assert sent == pytest.approx([_CHUNK_FRAMES - _HELD], abs=10)
        timing.new_epoch()
        for _ in range(4):
            timing.add_silence(7 * _CHUNK_FRAMES, _CHUNK_FRAMES)
            yield _CHUNK
        # the silence is committed, or left out
        for _ in range(50):
            await asyncio.sleep(0)
        push_stream.session.end_announcement(overlay)
        timing.add_audio(_CHUNK_FRAMES, next_track_us * 1000)
        yield _CHUNK

    push_stream, _ = await _play(monkeypatch, timing, _source)

    assert [frames for _, frames in push_stream.heard_clip()] == pytest.approx(
        [_CLIP_FRAMES], abs=10
    )
    assert push_stream.clears == 0
    assert push_stream.explicit_starts == [_PLAY_US, *[None] * 10, next_track_us]


@pytest.mark.parametrize("flush", [True, False], ids=["track_skip", "pause"])
async def test_players_are_in_time_again_after_an_announcement(
    monkeypatch: pytest.MonkeyPatch, flush: bool
) -> None:
    """A break in the source during an announcement leaves no delay, however tight its lead is."""
    timing = LiveTiming(_SAMPLE_RATE)
    overlay = _overlay()
    push_stream = _FakePushStream()
    # 10 ms less than the source sends ahead
    push_stream.players_lead_us = 990_000
    frames = 0

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        nonlocal frames
        for i in range(5):
            timing.add_audio(_CHUNK_FRAMES, _PLAY_NS + i * 100_000_000)
            frames += _CHUNK_FRAMES
            yield _CHUNK
            await push_stream.wait_for_commits(1 + i)
            push_stream._now_us += 100_000
            if i == 0:
                assert push_stream.session.mix_announcement(overlay)
        if flush:
            timing.new_epoch()
        # the server fills the break with silence, from 300 ms after the last audio on
        push_stream._now_us += 300_000
        for i in range(4):
            timing.add_silence(frames, _CHUNK_FRAMES)
            yield _CHUNK
            await push_stream.wait_for_commits(6 + i)
            push_stream._now_us += 100_000
        push_stream.session.end_announcement(overlay)
        for _ in range(10):
            timing.add_audio(_CHUNK_FRAMES, (push_stream.now_us() + 1_000_000) * 1000)
            yield _CHUNK
            for _ in range(50):
                await asyncio.sleep(0)
            push_stream._now_us += 100_000

    await _play(monkeypatch, timing, _source, push_stream=push_stream)

    _, start_us, _ = push_stream.commits[-1]
    # an offset this small is steered away
    assert start_us == pytest.approx(push_stream.now_us() + 900_000, abs=MAX_DEVIATION_US)


async def test_failing_flush_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A flush that cannot clear the clients is reported when it happens."""
    timing = LiveTiming(_SAMPLE_RATE)
    timing.add_audio(_CHUNK_FRAMES, _PLAY_NS)
    push_stream = _FakePushStream()
    monkeypatch.setattr(push_stream, "clear", MagicMock(side_effect=RuntimeError("no clear")))

    async def _source(push_stream: _FakePushStream) -> AsyncIterator[bytes]:
        push_stream.session.player.logger = logging.getLogger("sendspin")
        yield _CHUNK
        await asyncio.wait_for(push_stream.committed.wait(), 2)
        timing.new_epoch()
        for _ in range(10):
            await asyncio.sleep(0)
        assert "Background task failed: clear_on_new_epoch" in caplog.text
        assert "no clear" in caplog.text

    await _play(monkeypatch, timing, _source, push_stream=push_stream)
