"""Tests for a Sendspin member switching to a changed DSP chain while the session plays."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.errors import AudioError

from music_assistant.controllers.streams.audio import LiveDspAnswer
from music_assistant.providers.sendspin.playback import (
    _PRODUCER_SLICE_US,
    SendspinPlaybackSession,
    _BufferedFfmpegProcessor,
    _JoinCatchupState,
    _MemberPipeline,
    _PipelineConfig,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant.helpers.dsp import ComplexFilter

RATE = 48000
SLICE_FRAMES = RATE * _PRODUCER_SLICE_US // 1_000_000
# more audio than is fed, at 10 ms a slice, in the time a handover has to start and to land
AUDIO_SLICES = 1000
# the slices played on after a handover, which tell the chain it ended on
SLICES_AFTER = 10


def _config(player_id: str, gain: float) -> _PipelineConfig:
    return _PipelineConfig(
        requires_transform=True,
        filter_params=(f"volume={gain}",),
        dsp_config_id=player_id,
    )


def _switching_session() -> SendspinPlaybackSession:
    """Return a session that started while a member's DSP was live."""
    session = SendspinPlaybackSession(MagicMock(protocol_id="leader"))
    session._switching = session._short_buffer = True
    return session


def _tone() -> np.ndarray:
    t = np.arange(SLICE_FRAMES * AUDIO_SLICES) / RATE
    mono = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    return np.column_stack([mono, mono])


def _slice(audio: np.ndarray, index: int) -> bytes:
    assert index < AUDIO_SLICES, "the handover did not end within the audio"
    return audio[index * SLICE_FRAMES : (index + 1) * SLICE_FRAMES].tobytes()


def _assert_ends_on(result: np.ndarray, audio: np.ndarray, slices: int, gain: float) -> None:
    """Assert that every frame of the played slices came out, the last slice with a gain."""
    assert len(result) == slices * SLICE_FRAMES
    last = audio[len(result) - SLICE_FRAMES : len(result)]
    np.testing.assert_allclose(result[-SLICE_FRAMES:], gain * last, atol=1e-6)


class _PlayingMembers:
    """Members that play a tone through their pipelines, as the session feeds and reads them."""

    def __init__(self, session: SendspinPlaybackSession, pipelines: list[_MemberPipeline]) -> None:
        self.session = session
        self.pipelines = pipelines
        self.audio = _tone()
        self.played = 0
        self._outputs = {pipeline.player_id: bytearray() for pipeline in pipelines}
        self._pushed: asyncio.Queue[bool] = asyncio.Queue()
        self._reader = asyncio.create_task(self._read_pushed())

    async def play(self, slices: int = 1) -> None:
        """Push slices of the tone to every member at a pace they are read at."""
        for _ in range(slices):
            pcm = _slice(self.audio, self.played)
            for pipeline in self.pipelines:
                await self.session._transform_member_chunk(pipeline, pcm)
            self.played += 1
            await self._pushed.put(True)
            await asyncio.sleep(0.01)

    async def play_until(self, done: Callable[[], bool]) -> None:
        """Play until `done` holds, and some slices more."""
        while not done():
            await self.play()
        await self.play(SLICES_AFTER)

    async def finish(self) -> dict[str, np.ndarray]:
        """End the audio and return all that each member played."""
        for pipeline in self.pipelines:
            assert pipeline.processor is not None
            await pipeline.processor.write_eof()
        await self._pushed.put(False)
        await self._reader
        await self.session._clear_member_pipelines()
        return {
            player_id: np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
            for player_id, output in self._outputs.items()
        }

    async def _read_pushed(self) -> None:
        while await self._pushed.get():
            for pipeline in self.pipelines:
                chunk = await self.session._read_member_chunk(pipeline, _PRODUCER_SLICE_US)
                self._outputs[pipeline.player_id].extend(chunk or b"")


class _JoiningMember:
    """A member whose join catch-up processor was started with the chain it joined with."""

    def __init__(self, session: SendspinPlaybackSession, pipeline: _MemberPipeline) -> None:
        self.session = session
        self.pipeline = pipeline
        self.processor = _BufferedFfmpegProcessor(
            session._create_member_ffmpeg(pipeline.config), session._pcm_format
        )
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.audio = _tone()
        self.played = 0
        self.output = bytearray()
        # set once the audio queued for the catch-up is written
        self.flushing = asyncio.Event()
        # holds the end of the promotion back until set
        self.flushed = asyncio.Event()
        self.flushed.set()
        self._reader: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the catch-up as the session does when a member joins, with audio queued."""
        await self.processor.start()
        self.session._join_catchup[self.pipeline.player_id] = _JoinCatchupState(
            processor=self.processor,
            input_queue=self.queue,
            writer_task=asyncio.create_task(self._write_queued()),
            drainer_task=asyncio.create_task(asyncio.sleep(3600)),
            filter_params=self.pipeline.config.filter_params,
        )
        self._reader = asyncio.create_task(self._read_all())
        await self.queue.put(_slice(self.audio, self.played))
        self.played += 1

    async def promote(self) -> None:
        """Make the catch-up processor the one the member plays."""
        await self.session._promote_join_catchup_processor(
            self.pipeline.player_id, self.pipeline, 0
        )

    async def play(self, slices: int = 1) -> None:
        """Push slices of the tone to the processor at a pace it is read at."""
        for _ in range(slices):
            await self.processor.push(_slice(self.audio, self.played))
            self.played += 1
            await asyncio.sleep(0.01)

    async def play_until(self, done: Callable[[], bool]) -> None:
        """Play until `done` holds, and some slices more."""
        while not done():
            await self.play()
        await self.play(SLICES_AFTER)

    async def finish(self) -> np.ndarray:
        """End the audio and return all the member played."""
        await self.processor.write_eof()
        assert self._reader is not None
        await self._reader
        await asyncio.gather(*self.session._join_handovers)
        await self.session._clear_member_pipelines()
        return np.frombuffer(bytes(self.output), dtype=np.float32).reshape(-1, 2)

    async def _write_queued(self) -> None:
        while (chunk := await self.queue.get()) is not None:
            await self.processor.push(chunk)
        self.flushing.set()
        await self.flushed.wait()

    async def _read_all(self) -> None:
        while data := await self.processor._ffmpeg.read(65536):
            self.output.extend(data)


async def test_member_chain_change_hands_over_and_leaves_the_other_member_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member's new chain plays without a lost frame, the other member keeps its processor."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5), "other": _config("other", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    for player_id in configs:
        await session._sync_member_pipeline(player_id)
    pipelines = dict(session._member_pipelines)
    processors = {player_id: pipeline.processor for player_id, pipeline in pipelines.items()}
    playing = _PlayingMembers(session, list(pipelines.values()))
    await playing.play(10)

    configs["changed"] = _config("changed", 0.25)
    handing_over = asyncio.create_task(session._hand_over_dsp("changed"))
    await playing.play_until(handing_over.done)
    played = await playing.finish()

    assert handing_over.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(played["changed"], playing.audio, playing.played, 0.25)
    np.testing.assert_allclose(
        played["other"], 0.5 * playing.audio[: len(played["other"])], atol=1e-6
    )
    assert len(played["other"]) == len(played["changed"])
    assert pipelines["changed"].processor is processors["changed"]
    assert pipelines["other"].processor is processors["other"]
    assert pipelines["other"].config.filter_params == ("volume=0.5",)


async def test_a_change_undone_before_it_landed_ends_on_the_chain_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member plays its newest config, also when that is the one it played before a change."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("changed")
    assert pipeline.processor is not None
    handing_over = asyncio.Event()
    hand_over = pipeline.processor.hand_over

    async def _hand_over(filter_params: tuple[str, ...]) -> None:
        handing_over.set()
        await hand_over(filter_params)

    monkeypatch.setattr(pipeline.processor, "hand_over", _hand_over)
    playing = _PlayingMembers(session, [pipeline])
    await playing.play(10)

    configs["changed"] = _config("changed", 0.25)
    changing = asyncio.create_task(session._hand_over_dsp("changed"))
    await handing_over.wait()
    configs["changed"] = _config("changed", 0.5)
    undoing = asyncio.create_task(session._hand_over_dsp("changed"))
    await playing.play_until(lambda: changing.done() and undoing.done())
    played = await playing.finish()

    assert changing.result() == LiveDspAnswer(taken=True)
    assert undoing.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(played["changed"], playing.audio, playing.played, 0.5)
    assert pipeline.config == configs["changed"]
    assert session._pipeline_config_cache["changed"] == configs["changed"]


async def test_member_chain_that_cannot_run_keeps_the_config_it_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed handover leaves the member's config on the chain that still plays."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("changed")
    await session._transform_member_chunk(pipeline, _slice(_tone(), 0))
    configs["changed"] = replace(configs["changed"], filter_params=("no_such_filter",))

    handed_over = await session._hand_over_dsp("changed")
    await session._clear_member_pipelines()

    assert handed_over == LiveDspAnswer(taken=False)
    assert pipeline.config.filter_params == ("volume=0.5",)


@pytest.mark.parametrize("taken", [True, False], ids=["taken", "failed"])
async def test_a_member_shows_a_changed_chain_once_it_plays_it(
    monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    """The playback details get the plan of a changed config only when the member took its chain."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    published: list[tuple[str | ComplexFilter, ...]] = []

    def _read(player_id: str, *, publish: bool = True) -> _PipelineConfig:
        if publish:
            published.append(configs[player_id].filter_params)
        return configs[player_id]

    monkeypatch.setattr(session, "_read_pipeline_config", _read)
    pipeline = await session._sync_member_pipeline("changed")
    assert pipeline.processor is not None
    failure = None if taken else AudioError("The new filter chain did not start")
    monkeypatch.setattr(pipeline.processor, "hand_over", AsyncMock(side_effect=failure))
    configs["changed"] = _config("changed", 0.25)

    handed_over = await session._hand_over_dsp("changed")
    await session._clear_member_pipelines()

    assert handed_over == LiveDspAnswer(taken=taken)
    assert published == [("volume=0.5",), *([("volume=0.25",)] if taken else [])]


async def test_a_handover_that_outlives_its_pipeline_records_no_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose pipeline restarts during a handover reads its config again after it."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("changed")
    assert pipeline.processor is not None
    handing_over = asyncio.Event()
    release = asyncio.Event()
    hand_over = pipeline.processor.hand_over

    async def _hand_over_late(filter_params: tuple[str, ...]) -> None:
        handing_over.set()
        await release.wait()
        await hand_over(filter_params)

    monkeypatch.setattr(pipeline.processor, "hand_over", _hand_over_late)
    configs["changed"] = _config("changed", 0.25)

    changing = asyncio.create_task(session._hand_over_dsp("changed"))
    await handing_over.wait()
    await session._restart_member_pipelines()
    release.set()

    assert await changing is None
    assert "changed" not in session._pipeline_config_cache


async def test_a_member_without_a_pipeline_yet_starts_on_the_changed_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A joining member whose config was read before a change does not start on the old chain."""
    session = _switching_session()
    configs = {"playing": _config("shared", 0.5), "joining": _config("shared", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    await session._sync_member_pipeline("playing")
    # read as for the channel of a member that joins, ahead of its pipeline
    session._get_pipeline_config_cached("joining")
    configs = {"playing": _config("shared", 0.25), "joining": _config("shared", 0.25)}

    handed_over = await session._hand_over_dsp("shared")
    pipeline = await session._sync_member_pipeline("joining")
    await session._clear_member_pipelines()

    assert handed_over == LiveDspAnswer(taken=True)
    assert pipeline.config.filter_params == ("volume=0.25",)


async def test_a_member_that_leaves_while_its_handover_fails_restarts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change that the remaining members took counts as taken when a member that left failed."""
    session = _switching_session()
    configs = {"staying": _config("shared", 0.5), "leaving": _config("shared", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    await session._sync_member_pipeline("staying")
    leaving = await session._sync_member_pipeline("leaving")
    assert leaving.processor is not None
    handing_over = asyncio.Event()
    release = asyncio.Event()

    async def _fail_late(_filter_params: tuple[str, ...]) -> None:
        handing_over.set()
        await release.wait()
        raise AudioError("The filter process is closed")

    monkeypatch.setattr(leaving.processor, "hand_over", _fail_late)
    configs = {"staying": _config("shared", 0.25), "leaving": _config("shared", 0.25)}

    changing = asyncio.create_task(session._hand_over_dsp("shared"))
    await handing_over.wait()
    await session._release_player_channel("leaving")
    release.set()
    handed_over = await changing
    await session._clear_member_pipelines()

    assert handed_over == LiveDspAnswer(taken=True)


async def test_a_handover_that_ends_while_the_pipelines_restart_records_no_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config handed over while the pipelines restart is read again for the next pipeline."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    await session._sync_member_pipeline("changed")
    clearing_joins = asyncio.Event()
    release = asyncio.Event()

    async def _clear_join_catchup_late() -> None:
        clearing_joins.set()
        await release.wait()

    monkeypatch.setattr(session, "_clear_join_catchup", _clear_join_catchup_late)
    configs["changed"] = _config("changed", 0.25)

    restarting = asyncio.create_task(session._restart_member_pipelines())
    await clearing_joins.wait()
    assert await session._hand_over_dsp("changed") == LiveDspAnswer(taken=True)
    release.set()
    await restarting

    assert "changed" not in session._pipeline_config_cache


async def test_member_that_joins_during_a_chain_change_plays_the_new_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A join catch-up started with the old chain switches to the new one once promoted."""
    session = _switching_session()
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    joining = _JoiningMember(session, await session._sync_member_pipeline("joining"))
    await joining.start()
    configs["joining"] = _config("joining", 0.25)

    assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=True)
    await joining.promote()
    await joining.play_until(lambda: not session._join_handovers)
    result = await joining.finish()

    _assert_ends_on(result, joining.audio, joining.played, 0.25)


async def test_a_member_that_follows_its_volume_takes_a_volume_step_in_a_long_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose loudness follows its volume joins a long buffer session and follows it."""
    session = SendspinPlaybackSession(MagicMock(protocol_id="leader"))
    session._playback_running = True
    session._push_stream = MagicMock(**{"now_us.return_value": 0})
    session.pending_join_members.add("joining")
    configs = {"joining": replace(_config("joining", 0.5), follows_volume=True)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("joining")
    await session._start_join_catchup("joining")
    await session._promote_join_catchup_processor("joining", pipeline, 0)
    read_chunk = session._read_member_chunk

    async def _read_and_commit(pipeline: _MemberPipeline, duration_us: int) -> bytes | None:
        chunk = await read_chunk(pipeline, duration_us)
        assert pipeline.processor is not None
        pipeline.processor.mark_played_until(0)
        return chunk

    monkeypatch.setattr(session, "_read_member_chunk", _read_and_commit)
    playing = _PlayingMembers(session, [pipeline])
    await playing.play(10)
    configs["joining"] = replace(_config("joining", 0.25), follows_volume=True)

    handing_over = asyncio.create_task(session._hand_over_dsp("joining", heard_late=True))
    await playing.play_until(handing_over.done)
    played = await playing.finish()

    # a time would be told from a commit, which a volume step does not wait for
    assert handing_over.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(played["joining"], playing.audio, playing.played, 0.25)


async def test_a_dsp_save_of_a_member_that_follows_its_volume_restarts_a_long_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save is heard soon only after a restart, also for a member that can switch its chain."""
    session = SendspinPlaybackSession(MagicMock(protocol_id="leader"))
    configs = {"changed": replace(_config("changed", 0.5), follows_volume=True)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    await session._sync_member_pipeline("changed")
    configs["changed"] = replace(_config("changed", 0.25), follows_volume=True)

    try:
        assert await session._hand_over_dsp("changed") == LiveDspAnswer(taken=False)
    finally:
        await session._clear_member_pipelines()


async def test_a_change_made_while_a_join_catch_up_starts_is_played(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that joins plays a chain that was saved while its catch-up processor started."""
    session = _switching_session()
    session._playback_running = True
    session._push_stream = MagicMock()
    session.pending_join_members.add("joining")
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("joining")
    create_ffmpeg = session._create_member_ffmpeg

    def _create_ffmpeg_with_a_change_at_its_start(config: _PipelineConfig) -> object:
        ffmpeg = create_ffmpeg(config)
        start = ffmpeg.start

        async def _start() -> None:
            await start()
            configs["joining"] = _config("joining", 0.25)
            assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=True)

        monkeypatch.setattr(ffmpeg, "start", _start)
        return ffmpeg

    monkeypatch.setattr(session, "_create_member_ffmpeg", _create_ffmpeg_with_a_change_at_its_start)

    await session._start_join_catchup("joining")
    await session._promote_join_catchup_processor("joining", pipeline, 0)
    playing = _PlayingMembers(session, [pipeline])
    await playing.play_until(lambda: not session._join_handovers)
    played = await playing.finish()

    _assert_ends_on(played["joining"], playing.audio, playing.played, 0.25)


async def test_member_promoted_during_a_chain_change_plays_the_new_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catch-up promoted while the old processor hands over still switches to the new chain."""
    session = _switching_session()
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("joining")
    old = pipeline.processor
    assert old is not None
    handing_over_old = asyncio.Event()
    release = asyncio.Event()
    hand_over_old = old.hand_over

    async def _hand_over_late(filter_params: tuple[str, ...]) -> None:
        handing_over_old.set()
        await release.wait()
        await hand_over_old(filter_params)

    monkeypatch.setattr(old, "hand_over", _hand_over_late)
    joining = _JoiningMember(session, pipeline)
    await joining.start()
    configs["joining"] = _config("joining", 0.25)

    handing_over = asyncio.create_task(session._hand_over_dsp("joining"))
    await handing_over_old.wait()
    await joining.promote()
    release.set()
    await joining.play_until(handing_over.done)
    result = await joining.finish()

    assert handing_over.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(result, joining.audio, joining.played, 0.25)


async def test_a_session_with_the_long_buffer_restarts_on_a_dsp_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change would be heard only after the long buffer played, so it asks for a restart."""
    player = MagicMock(protocol_id="leader")
    player.mass.streams.audio.is_dsp_live.return_value = True
    session = SendspinPlaybackSession(player)
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    pipeline = await session._sync_member_pipeline("changed")
    assert pipeline.processor is not None
    # a processor that could take the chain, so that only the buffer keeps the session from it
    hand_over = AsyncMock()
    monkeypatch.setattr(pipeline.processor, "hand_over", hand_over)
    configs["changed"] = _config("changed", 0.25)

    handed_over = await session._hand_over_dsp("changed")
    await session._clear_member_pipelines()

    assert handed_over == LiveDspAnswer(taken=False)
    hand_over.assert_not_awaited()
    assert pipeline.config.filter_params == ("volume=0.5",)


async def test_a_change_made_while_a_joining_member_flushes_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The promotion of a join catch-up does not replay a chain that a later change replaced."""
    session = _switching_session()
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    joining = _JoiningMember(session, await session._sync_member_pipeline("joining"))
    joining.flushed.clear()
    await joining.start()
    configs["joining"] = _config("joining", 0.25)
    assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=True)
    promoting = asyncio.create_task(joining.promote())
    await joining.flushing.wait()

    configs["joining"] = _config("joining", 0.125)
    handing_over = asyncio.create_task(session._hand_over_dsp("joining"))
    while not handing_over.done():
        await joining.play()
    joining.flushed.set()
    await promoting
    await joining.play_until(lambda: not session._join_handovers)
    result = await joining.finish()

    assert handing_over.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(result, joining.audio, joining.played, 0.125)


async def test_a_change_that_lands_after_the_promotion_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change still handing over when a join catch-up is promoted is not replaced by an older one."""
    session = _switching_session()
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    joining = _JoiningMember(session, await session._sync_member_pipeline("joining"))
    joining.flushed.clear()
    await joining.start()
    configs["joining"] = _config("joining", 0.25)
    assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=True)
    promoting = asyncio.create_task(joining.promote())
    await joining.flushing.wait()
    handing_over_newest = asyncio.Event()
    hand_over = joining.processor.hand_over

    async def _hand_over(filter_params: tuple[str, ...]) -> None:
        handing_over_newest.set()
        await hand_over(filter_params)

    monkeypatch.setattr(joining.processor, "hand_over", _hand_over)

    configs["joining"] = _config("joining", 0.125)
    handing_over = asyncio.create_task(session._hand_over_dsp("joining"))
    await handing_over_newest.wait()
    joining.flushed.set()
    await promoting
    await joining.play_until(lambda: handing_over.done() and not session._join_handovers)
    result = await joining.finish()

    assert handing_over.result() == LiveDspAnswer(taken=True)
    _assert_ends_on(result, joining.audio, joining.played, 0.125)


async def test_a_chain_that_cannot_run_after_a_join_restarts_on_the_next_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A joining member keeps its chain when the new one cannot run, and the next change restarts."""
    session = _switching_session()
    configs = {"joining": _config("joining", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    joining = _JoiningMember(session, await session._sync_member_pipeline("joining"))
    await joining.start()
    configs["joining"] = replace(configs["joining"], filter_params=("no_such_filter",))
    assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=True)

    await joining.promote()
    await asyncio.gather(*session._join_handovers)

    assert joining.pipeline.config.filter_params == ("volume=0.5",)
    # the member keeps the processor that plays when its mapping is read again
    assert (await session._sync_member_pipeline("joining")).processor is joining.processor
    assert await session._hand_over_dsp("joining") == LiveDspAnswer(taken=False)
    await joining.finish()


async def test_a_session_tells_which_dsp_config_its_members_follow_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member with a pipeline follows its DSP config live, unless the session buffers far ahead."""
    session = _switching_session()
    configs = {"changed": _config("changed", 0.5)}
    monkeypatch.setattr(session, "_read_pipeline_config", lambda player_id, **_: configs[player_id])
    joining = session._takes_dsp_changes("changed")
    await session._sync_member_pipeline("changed")
    switching = (session._takes_dsp_changes("changed"), session._takes_dsp_changes("other"))
    session._short_buffer = False
    buffering = session._takes_dsp_changes("changed")
    await session._clear_member_pipelines()

    assert (joining, switching, buffering) == (False, (True, False), False)
