"""
Tests for an announcement mixed into the audio of a Sendspin playback session.

The session runs against a real PushStream, whose PCM cache holds every committed chunk
per channel. The source is a ramp whose sample value tells its frame, so the audio at
each timestamp can be checked sample by sample.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_DUCK_LEAD_S,
    ANNOUNCEMENT_DUCK_TAIL_S,
)
from music_assistant.providers.sendspin.announce_overlay import (
    DUCK_RAMP_S,
    AnnouncementOverlay,
)
from tests.providers.sendspin.test_dsp_channel_alignment import (
    LEADER_ID,
    PCM_FORMAT,
    SAMPLE_RATE,
    SLICE_FRAMES,
    _SessionHarness,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

DUCK = 10 ** (ANNOUNCEMENT_DUCK_DB / 20)
LEAD_FRAMES = int(SAMPLE_RATE * ANNOUNCEMENT_DUCK_LEAD_S)
TAIL_FRAMES = int(SAMPLE_RATE * ANNOUNCEMENT_DUCK_TAIL_S)
RAMP_FRAMES = int(SAMPLE_RATE * DUCK_RAMP_S)
CLIP_FRAMES = int(SAMPLE_RATE * 0.3)
CLIP_LEVEL = 0.25
OVERLAY_FRAMES = LEAD_FRAMES + CLIP_FRAMES + TAIL_FRAMES + RAMP_FRAMES
# the ramp stays below full scale, so the mix never clips it
RAMP_SCALE = 2**21


def _music(first_frame: int, frames: int) -> np.ndarray:
    """Return frames of the source: the value of a sample is its frame number, scaled."""
    return (np.arange(first_frame + 1, first_frame + frames + 1) / RAMP_SCALE).astype(np.float32)


def _clip(frames: int = CLIP_FRAMES) -> bytes:
    """Return a stereo clip of one constant level."""
    return np.full(frames * 2, CLIP_LEVEL, dtype=np.float32).tobytes()


def _overlay(key: str = "clip", frames: int = CLIP_FRAMES) -> AnnouncementOverlay:
    return AnnouncementOverlay(key, _clip(frames), PCM_FORMAT)


def _left(pcm: bytes) -> np.ndarray:
    """Return the left channel of stereo float PCM."""
    return np.frombuffer(pcm, dtype="<f4")[::2]


class _MixHarness(_SessionHarness):
    """A session harness whose source stays within full scale."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, dsp_ids: set[str] | None = None) -> None:
        super().__init__(monkeypatch, dsp_ids or set())
        cast("MagicMock", self.session.player).api.group.clients = []
        self.dsp_channel: UUID | None = None
        if dsp_ids:
            # the cache of the DSP channel is what the tests read its audio from
            self.dsp_channel = uuid4()
            self.push_stream.enable_pcm_cache_for_channel(self.dsp_channel)
            self.session._preassigned_channels[LEADER_ID] = self.dsp_channel

    async def _source(self) -> AsyncIterator[bytes]:
        index = 0
        while True:
            while self._source_limit is not None and index >= self._source_limit:
                if self.source_ended:
                    return
                self._source_wakeup.clear()
                await self._source_wakeup.wait()
            yield np.repeat(_music(index * SLICE_FRAMES, SLICE_FRAMES), 2).tobytes()
            index += 1

    def timeline(self, channel_id: UUID = MAIN_CHANNEL) -> tuple[int, np.ndarray]:
        """Return when the committed audio of a channel starts, and its left channel."""
        chunks = self.push_stream.get_cached_pcm_chunks(channel_id)
        end_us = chunks[0].timestamp_us
        for chunk in chunks:
            # every chunk follows the one before: nothing is missing or sent twice
            assert chunk.timestamp_us == end_us
            end_us += chunk.duration_us
        return chunks[0].timestamp_us, np.concatenate([_left(c.pcm_data) for c in chunks])

    async def announce(self, overlay: AnnouncementOverlay, commits: int = 60) -> int:
        """Mix an announcement in and return the server-clock time it starts at."""
        assert self.session.mix_announcement(overlay)
        await self.commit(commits)
        start_us = await asyncio.wait_for(overlay.started, 1)
        assert start_us is not None
        return start_us


def _expected_mix(music: np.ndarray) -> np.ndarray:
    """Return the music of a whole overlay with the clip mixed in, computed frame by frame."""
    assert len(music) == OVERLAY_FRAMES
    gain = np.full(OVERLAY_FRAMES, DUCK)
    ramp = np.arange(RAMP_FRAMES) / RAMP_FRAMES
    gain[:RAMP_FRAMES] = 1 - (1 - DUCK) * ramp
    gain[OVERLAY_FRAMES - RAMP_FRAMES :] = DUCK + (1 - DUCK) * ramp
    clip = np.zeros(OVERLAY_FRAMES)
    clip[LEAD_FRAMES : LEAD_FRAMES + CLIP_FRAMES] = CLIP_LEVEL
    return np.asarray(music * gain + clip)


async def test_overlay_ducks_the_music_and_adds_the_clip_at_the_exact_frames() -> None:
    """The music goes down over the ramp, the clip sits after the lead-in, the music returns."""
    overlay = _overlay()
    overlay.start(1_000_000)
    music = _music(0, 4 * SAMPLE_RATE)
    pcm = np.repeat(music, 2).tobytes()

    mixed = _left(overlay.mix(pcm, 0, PCM_FORMAT))

    start = SAMPLE_RATE
    np.testing.assert_array_equal(mixed[:start], music[:start])
    np.testing.assert_allclose(
        mixed[start : start + OVERLAY_FRAMES],
        _expected_mix(music[start : start + OVERLAY_FRAMES]),
        atol=1e-6,
    )
    np.testing.assert_array_equal(mixed[start + OVERLAY_FRAMES :], music[start + OVERLAY_FRAMES :])
    # the first frame of the overlay is untouched, and the clip starts and ends on its frame
    clip_start = start + LEAD_FRAMES
    assert mixed[start] == music[start]
    assert mixed[clip_start - 1] == pytest.approx(music[clip_start - 1] * DUCK, abs=1e-6)
    assert mixed[clip_start] == pytest.approx(music[clip_start] * DUCK + CLIP_LEVEL, abs=1e-6)
    clip_end = clip_start + CLIP_FRAMES
    assert mixed[clip_end - 1] == pytest.approx(music[clip_end - 1] * DUCK + CLIP_LEVEL, abs=1e-6)
    assert mixed[clip_end] == pytest.approx(music[clip_end] * DUCK, abs=1e-6)
    assert overlay.duration_us == OVERLAY_FRAMES * 1_000_000 // SAMPLE_RATE
    assert overlay.clip_end_us == (LEAD_FRAMES + CLIP_FRAMES) * 1_000_000 // SAMPLE_RATE


async def test_overlay_mixes_the_same_whatever_the_chunks() -> None:
    """Audio that arrives in chunks of any size gets the mix of the audio as a whole."""
    overlay = _overlay()
    # a start between two frames of a chunk
    overlay.start(1_234_500)
    pcm = np.repeat(_music(0, 4 * SAMPLE_RATE), 2).tobytes()
    whole = overlay.mix(pcm, 0, PCM_FORMAT)

    pieces: list[bytes] = []
    frame = 0
    for frames in (4800, 1, 4799, 12345, 7, 480, 100_000, 69_568):
        piece = pcm[frame * 8 : (frame + frames) * 8]
        pieces.append(overlay.mix(piece, frame * 1_000_000 // SAMPLE_RATE, PCM_FORMAT))
        frame += frames

    assert frame == 4 * SAMPLE_RATE
    assert b"".join(pieces) == whole


@pytest.mark.parametrize(
    ("volume_gains", "music_gain"),
    [
        # no player changes its volume: the plain duck
        ([], DUCK),
        ([1.0], DUCK),
        # a player that plays louder for the clip gets the music turned down by as much
        ([2.0], DUCK / 2),
        # in a group, the player that changes least decides: no one hears less than the duck
        ([2.0, 1.5, 4.0], DUCK / 1.5),
        ([2.0, 1.0], DUCK),
        # a quieter announcement makes the duck shallower, but never louder than the music was
        ([0.5], DUCK * 2),
        ([0.01], 1.0),
        # a player that was silent keeps its music silent
        ([float("inf")], 0.0),
    ],
)
async def test_music_under_the_clip_makes_up_for_the_volume_change(
    volume_gains: list[float], music_gain: float
) -> None:
    """The music keeps the duck level on the player whose volume changes least."""
    overlay = _overlay()
    for volume_gain in volume_gains:
        overlay.add_volume_gain(volume_gain)
    overlay.start(0)
    music = np.full(OVERLAY_FRAMES, 0.5, dtype=np.float32)

    mixed = _left(overlay.mix(np.repeat(music, 2).tobytes(), 0, PCM_FORMAT))

    # in the tail, where only the music plays
    assert mixed[LEAD_FRAMES + CLIP_FRAMES + 100] == pytest.approx(0.5 * music_gain, abs=1e-6)


async def test_overlay_knows_its_start_and_end_from_the_audio_sent() -> None:
    """The overlay starts and ends at the server-clock time of the audio that holds it."""
    overlay = _overlay()
    overlay.start(250_000)

    overlay.on_committed(0, 5_000_000, 200_000)
    assert not overlay.started.done()
    # sent 30 ms later than back to back, so the start moves along
    overlay.on_committed(200_000, 5_230_000, 100_000)

    assert await overlay.started == 5_280_000
    end_offset_us = overlay.end_offset_us
    assert end_offset_us == 250_000 + overlay.duration_us
    overlay.on_committed(end_offset_us - 50_000, 9_000_000, 100_000)
    now_us = 9_000_000
    await asyncio.wait_for(overlay.wait_ended(lambda: now_us + 50_000), 1)


async def test_cancelled_overlay_ends_every_wait() -> None:
    """Waits on an overlay return once the audio it plays over stopped."""
    overlay = _overlay()
    waiting = asyncio.create_task(overlay.wait_until(10_000_000, lambda: 0))
    await asyncio.sleep(0)

    overlay.cancel()

    assert await asyncio.wait_for(waiting, 1) is False
    assert await overlay.started is None
    await asyncio.wait_for(overlay.wait_ended(lambda: 0), 1)
    await asyncio.wait_for(overlay.wait_placed(), 1)


async def test_announcement_is_mixed_into_audio_that_was_sent_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio sent ahead is replaced from the cut on, with nothing missing or doubled."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)

        start_us = await harness.announce(_overlay())

        # the cut is the first chunk the players can still take a replacement for
        cleared.assert_awaited_once_with(start_us)
        assert start_us >= harness.clock.now_us() + 300_000
        assert start_us - first_us <= 600_000
        _, mixed = harness.timeline()
        start = (start_us - first_us) * SAMPLE_RATE // 1_000_000
        music = _music(0, len(mixed))
        np.testing.assert_array_equal(mixed[:start], music[:start])
        np.testing.assert_array_equal(mixed[:start], before[:start])
        np.testing.assert_allclose(
            mixed[start : start + OVERLAY_FRAMES],
            _expected_mix(music[start : start + OVERLAY_FRAMES]),
            atol=1e-6,
        )
        np.testing.assert_array_equal(
            mixed[start + OVERLAY_FRAMES :], music[start + OVERLAY_FRAMES :]
        )
    finally:
        await harness.close()


async def test_live_source_starts_the_announcement_with_the_next_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing sent ahead to replace, the clip starts with the audio sent next."""
    harness = _MixHarness(monkeypatch)
    monkeypatch.setattr(harness.session, "_plays_live_audio", lambda _media: True)
    try:
        # a live source: only the first chunk is sent, the next ones arrive one by one
        await harness.start(source_limit=1)
        # the commit loop takes note of the chunk it sent and waits for the next one
        harness.release_commit_soon()
        await harness.settle()
        first_us, _ = harness.timeline()
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
        overlay = _overlay()

        assert harness.session.mix_announcement(overlay)
        harness.allow_source(None)
        await harness.commit(40)

        cleared.assert_not_awaited()
        # the audio sent before the call plays out as it was
        assert await overlay.started == first_us + 100_000
        _, mixed = harness.timeline()
        music = _music(0, len(mixed))
        np.testing.assert_array_equal(mixed[:SLICE_FRAMES], music[:SLICE_FRAMES])
        np.testing.assert_allclose(
            mixed[SLICE_FRAMES : SLICE_FRAMES + OVERLAY_FRAMES],
            _expected_mix(music[SLICE_FRAMES : SLICE_FRAMES + OVERLAY_FRAMES]),
            atol=1e-6,
        )
    finally:
        await harness.close()


async def test_refused_cut_close_to_now_starts_with_the_next_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut the stream refuses is no error while little audio was sent ahead."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(10)
        first_us, before = harness.timeline()
        monkeypatch.setattr(harness.push_stream, "clear_from", AsyncMock(return_value=False))
        sent_until_us = first_us + len(before) * 1_000_000 // SAMPLE_RATE

        start_us = await harness.announce(_overlay(), commits=40)

        assert start_us == sent_until_us
        _, mixed = harness.timeline()
        np.testing.assert_array_equal(mixed[: len(before)], before)
        np.testing.assert_allclose(
            mixed[len(before) : len(before) + OVERLAY_FRAMES],
            _expected_mix(_music(len(before), OVERLAY_FRAMES)),
            atol=1e-6,
        )
    finally:
        await harness.close()


async def test_refused_cut_with_much_audio_sent_ahead_fails_the_announcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The announcement does not wait for half a minute of audio it cannot replace."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(60)
        _, before = harness.timeline()
        monkeypatch.setattr(harness.push_stream, "clear_from", AsyncMock(return_value=False))
        overlay = _overlay()

        assert harness.session.mix_announcement(overlay)
        await harness.commit(10)

        with pytest.raises(PlayerCommandFailed, match="cannot be replaced"):
            await overlay.started
        assert harness.session.announcement is None
        # the music plays on as it was
        _, after = harness.timeline()
        np.testing.assert_array_equal(after[: len(before)], before)
        np.testing.assert_array_equal(after, _music(0, len(after)))
    finally:
        await harness.close()


async def test_member_dsp_gets_the_same_mix_as_the_main_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio a player's DSP processes holds the announcement at the same samples."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None

        start_us = await harness.announce(_overlay(), commits=80)

        main_first_us, main = harness.timeline()
        dsp_first_us, dsp = harness.timeline(harness.dsp_channel)
        assert dsp_first_us == main_first_us
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
        start = (start_us - main_first_us) * SAMPLE_RATE // 1_000_000
        np.testing.assert_allclose(
            dsp[start : start + OVERLAY_FRAMES],
            _expected_mix(_music(start, OVERLAY_FRAMES)),
            atol=1e-6,
        )
    finally:
        await harness.close()


async def test_announcement_plays_on_after_the_last_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clip that runs past the end of the music plays out over silence."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start(source_limit=20)
        await harness.commit(10)
        overlay = _overlay()

        assert harness.session.mix_announcement(overlay)
        harness.end_source()
        await harness.finish()

        first_us, mixed = harness.timeline()
        start_us = await overlay.started
        assert start_us is not None
        start = (start_us - first_us) * SAMPLE_RATE // 1_000_000
        music_frames = 20 * SLICE_FRAMES
        assert start < music_frames < start + OVERLAY_FRAMES
        # the audio goes on until the overlay is over
        assert len(mixed) == start + OVERLAY_FRAMES
        music = np.zeros(start + OVERLAY_FRAMES, dtype=np.float32)
        music[:music_frames] = _music(0, music_frames)
        np.testing.assert_allclose(mixed[start:], _expected_mix(music[start:]), atol=1e-6)
    finally:
        await harness.close()


async def test_playback_that_stops_cancels_the_announcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop, a seek or new media ends the playback, and the announcement with it."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        overlay = _overlay()
        start_us = await harness.announce(overlay, commits=5)
        waiting = asyncio.create_task(
            overlay.wait_until(start_us + 10_000_000, harness.clock.now_us)
        )
        await asyncio.sleep(0)

        await harness.session.cancel("stop command")

        assert overlay.cancelled
        assert await asyncio.wait_for(waiting, 1) is False
        assert harness.session.announcement is None
        assert not harness.session.can_mix_announcement()
    finally:
        await harness.close()


async def test_one_announcement_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session mixes in one announcement, and takes the next once that one ended."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first = _overlay("first")
        await harness.announce(first, commits=5)

        assert not harness.session.mix_announcement(_overlay("second"))
        harness.session.end_announcement(first)

        assert harness.session.mix_announcement(_overlay("second"))
    finally:
        await harness.close()
