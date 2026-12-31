"""Tests for when a Sendspin member plays the audio a DSP change starts at."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.controllers.streams.audio import LiveDspAnswer
from music_assistant.providers.sendspin import playback

from .test_dsp_channel_alignment import (
    DSP_ID,
    LEADER_ID,
    SAMPLE_RATE,
    _FifoFFMpeg,
    _first_frame,
    _SessionHarness,
)

NOW = 1000.0


async def test_a_member_that_joined_later_hears_a_change_when_the_other_members_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change that starts at the same audio is heard when the session plays that audio."""
    harness = _SessionHarness(monkeypatch, dsp_ids={LEADER_ID, DSP_ID})
    session = harness.session
    # the source frame each filter process was fed first, which its frames count from
    first_frames: dict[object, int] = {}
    write = _FifoFFMpeg.write

    async def _write(ffmpeg: _FifoFFMpeg, data: bytes) -> None:
        first_frames.setdefault(ffmpeg, _first_frame(data))
        await write(ffmpeg, data)

    monkeypatch.setattr(_FifoFFMpeg, "write", _write)
    try:
        await harness.start()
        await harness.commit(30)
        # the audio played by now leaves the history, so the joining member is not fed it
        harness.clock.advance_us(2_500_000)
        await harness.commit(1)
        await harness.add_member(DSP_ID)
        await harness.commit(30)
        assert DSP_ID not in session._join_catchup
        played_at_us, source_frame = harness.chunks(MAIN_CHANNEL)[-1]
        for player_id in (LEADER_ID, DSP_ID):
            processor = session._member_pipelines[player_id].processor
            assert processor is not None
            first_frame = first_frames[processor._ffmpeg]
            assert (first_frame > 0) == (player_id == DSP_ID)
            monkeypatch.setattr(
                processor, "hand_over", AsyncMock(return_value=source_frame - first_frame)
            )
        changed = session._read_pipeline_config
        monkeypatch.setattr(
            session,
            "_read_pipeline_config",
            lambda player_id, **_kwargs: replace(changed(player_id), filter_params=("volume=0.5",)),
        )
        cast("Any", session.player).mass.loop.time.return_value = NOW

        heard = [await session._hand_over_member(LEADER_ID)]
        heard.append(await session._hand_over_member(DSP_ID))

        ahead_us = played_at_us - harness.push_stream.now_us()
        assert ahead_us > 0
        assert heard == [LiveDspAnswer(True, NOW + ahead_us / 1_000_000)] * 2
    finally:
        await harness.close()


async def test_a_member_asked_again_for_the_chain_it_took_tells_when_it_plays_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change that names the chain a member took before is heard when that chain plays."""
    harness = _SessionHarness(monkeypatch, dsp_ids={LEADER_ID})
    session = harness.session
    clock = cast("Any", session.player).mass.loop.time
    clock.return_value = NOW
    try:
        await harness.start()
        await harness.commit(5)
        processor = session._member_pipelines[LEADER_ID].processor
        assert processor is not None
        _, source_frame = harness.chunks(MAIN_CHANNEL)[-1]
        monkeypatch.setattr(processor, "hand_over", AsyncMock(return_value=source_frame))
        changed = session._read_pipeline_config
        monkeypatch.setattr(
            session,
            "_read_pipeline_config",
            lambda player_id, **_kwargs: replace(changed(player_id), filter_params=("volume=0.5",)),
        )
        taken = await session._hand_over_member(LEADER_ID)
        assert taken is not None
        assert taken.heard_at is not None
        assert taken.heard_at > NOW

        assert await session._hand_over_member(LEADER_ID) == taken
        clock.return_value = taken.heard_at
        assert await session._hand_over_member(LEADER_ID) == LiveDspAnswer(taken=True)
    finally:
        await harness.close()


def _change_at(
    monkeypatch: pytest.MonkeyPatch, harness: _SessionHarness, frame: int
) -> asyncio.Task[LiveDspAnswer | None]:
    """Change the DSP of the leader, with a handover that reports a frame of its filter process."""
    session = harness.session
    processor = session._member_pipelines[LEADER_ID].processor
    assert processor is not None
    monkeypatch.setattr(processor, "hand_over", AsyncMock(return_value=frame))
    changed = session._read_pipeline_config
    monkeypatch.setattr(
        session,
        "_read_pipeline_config",
        lambda player_id, **_kwargs: replace(changed(player_id), filter_params=("volume=0.5",)),
    )
    return asyncio.create_task(session._hand_over_member(LEADER_ID))


def _frames_read(harness: _SessionHarness) -> int:
    """Return how many frames the session read from the filter process of the leader."""
    processor = harness.session._member_pipelines[LEADER_ID].processor
    assert processor is not None
    return processor._frames_out


@pytest.mark.parametrize("read", [True, False], ids=["read for a commit", "not read yet"])
async def test_a_change_is_told_from_the_commit_that_carries_its_frame(
    monkeypatch: pytest.MonkeyPatch, read: bool
) -> None:
    """A change is heard when the commit with its frame plays, also when that commit is late."""
    harness = _SessionHarness(monkeypatch, dsp_ids={LEADER_ID})
    cast("Any", harness.session.player).mass.loop.time.return_value = NOW
    commit_audio = harness.push_stream.commit_audio
    commit_allowed = asyncio.Event()
    commit_allowed.set()

    async def _commit_when_allowed() -> int:
        await commit_allowed.wait()
        return await commit_audio()

    monkeypatch.setattr(harness.push_stream, "commit_audio", _commit_when_allowed)
    try:
        await harness.start()
        await harness.commit(5)
        scheduled_until_us, _ = harness.chunks(MAIN_CHANNEL)[-1]
        if read:
            # the audio of the next commit is read, the commit itself waits
            commit_allowed.clear()
            harness.release_commit_soon()
            await harness.settle()
            frame = _frames_read(harness) - 10
        else:
            frame = _frames_read(harness) + 10
        handing_over = _change_at(monkeypatch, harness, frame)
        await harness.settle()
        assert not handing_over.done()

        # the session clock passes all that is scheduled, so the commit is scheduled anew
        harness.clock.advance_us(10_000_000)
        if read:
            commit_allowed.set()
        else:
            harness.release_commit_soon()
        async with asyncio.timeout(5):
            heard = await handing_over

        played_at_us, first_frame = harness.chunks(MAIN_CHANNEL)[-1]
        assert played_at_us > scheduled_until_us + 5_000_000
        assert first_frame <= frame
        ahead_us = played_at_us + (frame - first_frame) * 1_000_000 // SAMPLE_RATE
        ahead_us -= harness.push_stream.now_us()
        assert ahead_us > 0
        assert heard == LiveDspAnswer(True, NOW + ahead_us / 1_000_000)
    finally:
        await harness.close()


async def test_a_change_whose_commit_does_not_come_is_told_without_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose commits stall takes a change without holding its answer back."""
    harness = _SessionHarness(monkeypatch, dsp_ids={LEADER_ID})
    monkeypatch.setattr(playback, "_HANDOVER_LAND_TIMEOUT_SECONDS", 0)
    try:
        await harness.start()
        await harness.commit(5)

        handing_over = _change_at(monkeypatch, harness, _frames_read(harness) + 10)

        async with asyncio.timeout(5):
            assert await handing_over == LiveDspAnswer(taken=True)
    finally:
        await harness.close()


async def test_a_commit_that_returns_on_a_stopped_stream_tells_no_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit that the end of its stream overtook plays nothing, so it tells no time."""
    harness = _SessionHarness(monkeypatch, dsp_ids={LEADER_ID})
    commit_audio = harness.push_stream.commit_audio
    stopping = False

    async def _commit_as_the_stream_stops() -> int:
        start_us = await commit_audio()
        if stopping:
            harness.push_stream.stop()
        return start_us

    monkeypatch.setattr(harness.push_stream, "commit_audio", _commit_as_the_stream_stops)
    try:
        await harness.start()
        await harness.commit(5)
        handing_over = _change_at(monkeypatch, harness, _frames_read(harness) + 10)
        await harness.settle()
        stopping = True
        harness.release_commit_soon()
        await harness.settle()

        assert not handing_over.done()
    finally:
        await harness.close()
    assert await handing_over == LiveDspAnswer(taken=True)


async def test_output_dropped_to_settle_the_filters_counts_in_the_frame_of_a_change() -> None:
    """The frames of a filter process count the output dropped before the audio that plays."""

    class _ReadyFFMpeg:
        async def readexactly(self, size: int) -> bytes:
            return bytes(size)

    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=SAMPLE_RATE, bit_depth=32, channels=2
    )
    processor = playback._BufferedFfmpegProcessor(cast("Any", _ReadyFFMpeg()), pcm_format)
    processor.discard_output_us(500_000)
    await processor.read_duration_us(1_000_000)

    processor.mark_played_until(10_000_000)

    # the first frame that was handed out played a second before all of them had
    assert await processor.play_time_us(SAMPLE_RATE // 2) == 9_000_000
