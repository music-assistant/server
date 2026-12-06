"""
Tests for an announcement mixed into the audio of a Sendspin playback session.

The session runs against a real PushStream, whose PCM cache holds every committed chunk
per channel. The source is a ramp whose sample value tells its frame, so the audio at
each timestamp can be checked sample by sample.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ContentType, PlayerFeature
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import PlaybackMethod
from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_DUCK_LEAD_S,
    ANNOUNCEMENT_DUCK_TAIL_S,
)
from music_assistant.helpers.ffmpeg import FFMpeg
from music_assistant.models.player_protocol import NativeAnnouncementUnavailable
from music_assistant.providers.sendspin.announce_overlay import (
    DUCK_RAMP_S,
    AnnouncementOverlay,
)
from music_assistant.providers.sendspin.bridge_role import BridgePlayerRole
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession, _PipelineConfig
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.providers.sendspin import test_per_track_playback as per_track
from tests.providers.sendspin.test_dsp_channel_alignment import (
    LEADER_ID,
    PCM_FORMAT,
    SAMPLE_RATE,
    SLICE_FRAMES,
    _FifoFFMpeg,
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


def _overlay(
    frames: int = CLIP_FRAMES, volume_gains: tuple[float, ...] = ()
) -> AnnouncementOverlay:
    return AnnouncementOverlay(_clip(frames), PCM_FORMAT, volume_gains)


def _left(pcm: bytes) -> np.ndarray:
    """Return the left channel of stereo float PCM."""
    return np.frombuffer(pcm, dtype="<f4")[::2]


class _BoundedFFMpeg(_FifoFFMpeg):
    """Identity DSP that takes no more input while its output is not read, like a real ffmpeg."""

    def __init__(self, capacity: int) -> None:
        super().__init__(None, yielding_writes=False)
        self._capacity = capacity
        self._unread = 0
        self._room = asyncio.Event()

    async def write(self, data: bytes) -> None:
        while self._unread >= self._capacity and not self._closed:
            self._room.clear()
            await self._room.wait()
        self._unread += len(data)
        await super().write(data)

    async def read(self, n: int) -> bytes:
        return self._taken(await super().read(n))

    async def readexactly(self, n: int) -> bytes:
        return self._taken(await super().readexactly(n))

    async def close(self) -> None:
        await super().close()
        self._room.set()

    def _taken(self, data: bytes) -> bytes:
        self._unread -= len(data)
        self._room.set()
        return data


class _MixHarness(_SessionHarness):
    """A session harness whose source stays within full scale."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dsp_ids: set[str] | None = None,
        *,
        dsp_capacity_slices: int | None = None,
    ) -> None:
        super().__init__(monkeypatch, dsp_ids or set())
        cast("MagicMock", self.session.player).api.group.clients = []
        if dsp_capacity_slices is not None:
            monkeypatch.setattr(
                self.session,
                "_create_member_ffmpeg",
                lambda _params: _BoundedFFMpeg(dsp_capacity_slices * SLICE_FRAMES * 8),
            )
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
        start_us = await asyncio.wait_for(overlay.wait_started(), 1)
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
        # in a group, the player that changes most decides: the clip is clear on all of them
        ([2.0, 1.5, 4.0], DUCK / 4.0),
        ([2.0, 1.0], DUCK / 2),
        ([0.5, 1.0], DUCK),
        # a quieter announcement makes the duck shallower, but never louder than the music was
        ([0.5], DUCK * 2),
        ([0.01], 1.0),
        # a player that was silent keeps its music silent
        ([float("inf")], 0.0),
        ([float("inf"), float("inf")], 0.0),
        # but not that of the players next to it, which the largest change among them decides
        ([float("inf"), 2.0, 1.5], DUCK / 2),
        ([float("inf"), 1.0], DUCK),
    ],
)
async def test_music_under_the_clip_makes_up_for_the_volume_change(
    volume_gains: list[float], music_gain: float
) -> None:
    """The music keeps the duck level on the player whose volume goes up most."""
    overlay = _overlay(volume_gains=tuple(volume_gains))
    overlay.start(0)
    music = np.full(OVERLAY_FRAMES, 0.5, dtype=np.float32)

    mixed = _left(overlay.mix(np.repeat(music, 2).tobytes(), 0, PCM_FORMAT))

    # in the tail, where only the music plays
    assert mixed[LEAD_FRAMES + CLIP_FRAMES + 100] == pytest.approx(0.5 * music_gain, abs=1e-6)


async def test_overlay_knows_its_start_and_end_from_the_audio_sent() -> None:
    """The overlay starts and ends at the server-clock time of the audio that holds it."""
    overlay = _overlay()
    overlay.start(250_000)
    started = asyncio.create_task(overlay.wait_started())

    overlay.on_committed(0, 5_000_000, 200_000)
    await asyncio.sleep(0)
    assert not started.done()
    # sent 30 ms later than back to back, so the start moves along
    overlay.on_committed(200_000, 5_230_000, 100_000)

    assert await started == 5_280_000
    end_offset_us = overlay.end_offset_us
    assert end_offset_us == 250_000 + overlay.duration_us
    overlay.on_committed(300_000, 5_330_000, end_offset_us - 300_000)
    assert await overlay.wait_clip_ended() == 5_280_000 + overlay.clip_end_us
    now_us = 5_280_000 + overlay.duration_us
    await asyncio.wait_for(overlay.wait_ended(lambda: now_us), 1)


async def test_overlay_of_a_source_that_stalls_ends_with_the_audio_that_was_sent() -> None:
    """A source that stalls after the lead-in does not end the overlay before its clip."""
    overlay = _overlay()
    overlay.start(0)
    now_us = 1_000_000
    overlay.on_committed(0, now_us, 100_000)
    assert await overlay.wait_started() == 1_000_000
    clip_ended = asyncio.create_task(overlay.wait_clip_ended())
    ended = asyncio.create_task(overlay.wait_ended(lambda: now_us))

    # the clock passes where the overlay would have ended, while no more audio was sent
    now_us = 1_000_000 + overlay.duration_us + 5_000_000
    await asyncio.sleep(0.05)
    assert not clip_ended.done()
    assert not ended.done()

    # the source is back: the rest is sent, 7 s later than back to back
    now_us = 8_000_000 + overlay.duration_us - 50_000
    overlay.on_committed(100_000, 8_100_000, overlay.duration_us - 100_000)
    assert await clip_ended == 8_000_000 + overlay.clip_end_us
    await asyncio.sleep(0)
    # it ends when the clock reaches the end of the audio as it was sent
    assert not ended.done()
    now_us = 8_000_000 + overlay.duration_us
    await asyncio.wait_for(ended, 1)


async def test_cancelled_overlay_ends_every_wait() -> None:
    """Waits on an overlay return once the audio it plays over stopped."""
    overlay = _overlay()
    waiting = asyncio.create_task(overlay.wait_until(10_000_000, lambda: 0))
    await asyncio.sleep(0)

    overlay.cancel()

    assert await asyncio.wait_for(waiting, 1) is False
    assert await overlay.wait_started() is None
    assert await overlay.wait_clip_ended() is None
    await asyncio.wait_for(overlay.wait_ended(lambda: 0), 1)
    await asyncio.wait_for(overlay.wait_placed(), 1)


async def test_a_cancelled_wait_leaves_the_other_waits_alone() -> None:
    """A caller that is cancelled while it waits does not end the wait of another caller."""
    overlay = _overlay()
    overlay.start(0)
    cancelled = asyncio.create_task(overlay.wait_started())
    waiting = asyncio.create_task(overlay.wait_started())
    await asyncio.sleep(0)

    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    overlay.on_committed(0, 2_000_000, 100_000)

    assert await asyncio.wait_for(waiting, 1) == 2_000_000


async def test_audio_around_the_overlay_keeps_its_headroom() -> None:
    """Only the mixed range is limited to full scale, not the audio before and after it."""
    overlay = _overlay()
    overlay.start(100_000)
    frames = 4 * SAMPLE_RATE
    loud = np.full(frames, 1.5, dtype=np.float32)

    mixed = _left(overlay.mix(np.repeat(loud, 2).tobytes(), 0, PCM_FORMAT))

    start = SAMPLE_RATE // 10
    assert mixed[start - 1] == 1.5
    assert mixed[start + OVERLAY_FRAMES] == 1.5
    assert mixed[start : start + OVERLAY_FRAMES].max() <= 1.0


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


def test_audio_sent_to_a_bridged_player_is_replaced_no_closer_than_its_replace_lead() -> None:
    """The lead for a cut covers the audio the player of a bridge was sent already."""
    role = BridgePlayerRole(client=MagicMock())
    role.setup_audio_requirements()
    role.set_timing(required_lead_time_ms=2500, min_buffer_ms=1000)
    role.take_timed_clears(MagicMock(), lambda: 3300)
    client = SimpleNamespace(active_roles=[role])
    session = SimpleNamespace(
        player=SimpleNamespace(api=SimpleNamespace(group=SimpleNamespace(clients=[client])))
    )

    assert SendspinPlaybackSession._announcement_lead_us(cast("Any", session)) == 3_300_000

    # the lead of its start, where that is the longer one
    role.set_timing(required_lead_time_ms=4500, min_buffer_ms=1000)
    assert SendspinPlaybackSession._announcement_lead_us(cast("Any", session)) == 4_500_000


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
        assert await overlay.wait_started() == first_us + 100_000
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

        with pytest.raises(NativeAnnouncementUnavailable, match="cannot be replaced"):
            await overlay.wait_started()
        assert harness.session._announcement is None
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


# a filter with a memory: what it makes of a sample depends on the audio before it
EQ_FILTER = "equalizer=f=300:t=q:w=1:g=6"


def _eq_ffmpeg() -> FFMpeg:
    return FFMpeg(
        audio_input="-",
        input_format=PCM_FORMAT,
        output_format=PCM_FORMAT,
        filter_params=[EQ_FILTER],
    )


async def _filtered_in_one_go(mono: np.ndarray) -> np.ndarray:
    """Return what the filter makes of the audio when it takes all of it without a stop."""
    ffmpeg = _eq_ffmpeg()
    await ffmpeg.start()
    try:
        filtered, _ = await ffmpeg.communicate(np.repeat(mono, 2).tobytes())
    finally:
        await ffmpeg.close()
    return _left(filtered)


async def test_member_dsp_that_starts_over_at_the_cut_does_not_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filter that starts over for an announcement sounds as if it never stopped."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    monkeypatch.setattr(harness.session, "_create_member_ffmpeg", lambda _params: _eq_ffmpeg())
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None

        start_us = await harness.announce(_overlay(), commits=30)

        main_first_us, main = harness.timeline()
        dsp_first_us, dsp = harness.timeline(harness.dsp_channel)
        assert dsp_first_us == main_first_us
        start = (start_us - main_first_us) * SAMPLE_RATE // 1_000_000
        # the announcement starts in audio that was sent before, so the filter started over
        assert SLICE_FRAMES < start < len(main) - OVERLAY_FRAMES
        expected = await _filtered_in_one_go(main)
        around_the_cut = slice(start - 2 * SLICE_FRAMES, start + 2 * SLICE_FRAMES)
        np.testing.assert_allclose(dsp[around_the_cut], expected[around_the_cut], atol=1e-5)
    finally:
        await harness.close()


async def test_member_dsp_that_starts_over_first_takes_the_audio_before_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process that starts over settles on the audio sent last, which is not sent again."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None
        # the cut is made in audio the players still wait for: 2.5 s into what was sent
        harness.clock.advance_us(2_500_000)
        written: list[bytes] = []
        create_ffmpeg = harness.session._create_member_ffmpeg

        def recording_ffmpeg(params: tuple[str, ...]) -> _FifoFFMpeg:
            ffmpeg = cast("_FifoFFMpeg", create_ffmpeg(params))
            write = ffmpeg.write

            async def record(data: bytes) -> None:
                written.append(data)
                await write(data)

            monkeypatch.setattr(ffmpeg, "write", record)
            return ffmpeg

        monkeypatch.setattr(harness.session, "_create_member_ffmpeg", recording_ffmpeg)

        start_us = await harness.announce(_overlay(), commits=30)

        main_first_us, main = harness.timeline()
        start = (start_us - main_first_us) * SAMPLE_RATE // 1_000_000
        # the frame of the source the cut is made at: a sample of the source is its number
        cut_frame = round(float(main[0]) * RAMP_SCALE) - 1 + start
        fed = _left(b"".join(written))
        # the second of audio before the cut, then the audio from the cut on
        np.testing.assert_array_equal(
            fed[:SAMPLE_RATE], _music(cut_frame - SAMPLE_RATE, SAMPLE_RATE)
        )
        np.testing.assert_array_equal(
            fed[SAMPLE_RATE : SAMPLE_RATE + SLICE_FRAMES], main[start : start + SLICE_FRAMES]
        )
        # and the players get none of that second again
        dsp_first_us, dsp = harness.timeline(harness.dsp_channel)
        assert dsp_first_us == main_first_us
        np.testing.assert_array_equal(dsp, main[: len(dsp)])
    finally:
        await harness.close()


async def test_member_dsp_that_was_flushed_takes_the_audio_that_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player with DSP also gets an announcement that comes when its DSP was flushed."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    session = harness.session
    slices = 40
    try:
        await harness.start(source_limit=slices)
        for _ in range(200):
            if len(harness.timeline()[1]) == slices * SLICE_FRAMES:
                break
            harness.commit_permits.release()
            await harness.settle()
        assert harness.dsp_channel is not None
        # As the producer leaves the member DSP when nothing follows the last item: all
        # of its audio went out, and its processes are gone until more audio is queued.
        await session._restart_member_pipelines()
        assert not session._member_pipelines
        overlay = _overlay()

        assert session.mix_announcement(overlay)
        started = asyncio.ensure_future(overlay.wait_started())
        for _ in range(200):
            harness.commit_permits.release()
            await harness.settle()
            # until the audio from the cut on went out again
            if started.done() and len(harness.timeline()[1]) == slices * SLICE_FRAMES:
                break

        start_us = await asyncio.wait_for(started, 1)
        assert start_us is not None
        first_us, main = harness.timeline()
        _, dsp = harness.timeline(harness.dsp_channel)
        start = (start_us - first_us) * SAMPLE_RATE // 1_000_000
        np.testing.assert_allclose(
            main[start : start + OVERLAY_FRAMES],
            _expected_mix(_music(start, OVERLAY_FRAMES)),
            atol=1e-6,
        )
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
    finally:
        await harness.close()


async def test_dsp_channel_keeps_its_audio_for_a_cut_whatever_the_playback_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio a player with DSP was sent can be replaced, also in a continuous stream."""
    media = per_track._media("item-1")
    player = per_track._player()
    # what a player has while legacy clients are allowed, which is the default
    player.playback_methods = {PlaybackMethod.CONTINUOUS}
    player._attr_current_media = media
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: per_track._chunks(3)
    session, push_stream = per_track._session(monkeypatch, player)
    monkeypatch.setattr(
        session,
        "_read_pipeline_config",
        lambda _player_id: _PipelineConfig(requires_transform=True, filter_params=("volume=1.0",)),
    )
    monkeypatch.setattr(
        session, "_create_member_ffmpeg", lambda _params: _FifoFFMpeg(None, yielding_writes=False)
    )

    await asyncio.wait_for(session._run_playback(media), 5)

    dsp_channels = {channel_id for channel_id, _rate in push_stream.prepared} - {MAIN_CHANNEL}
    assert len(dsp_channels) == 1
    assert push_stream.pcm_cached_channels == dsp_channels


async def test_member_dsp_settles_on_a_second_of_audio_in_the_format_it_runs_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audio the session sent in another format is nothing for the processes to settle on."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    session = harness.session
    try:
        await harness.start()
        await harness.commit(30)
        history = list(session._history)

        warm_up = session._dsp_warm_up_chunks()

        assert sum(chunk.duration_us for chunk in warm_up) == 1_000_000
        assert [chunk.pcm for chunk in warm_up] == [chunk.pcm for chunk in history[-10:]]

        history[-4].pcm_format = AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
        )
        assert [chunk.pcm for chunk in session._dsp_warm_up_chunks()] == [
            chunk.pcm for chunk in history[-3:]
        ]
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
        start_us = await overlay.wait_started()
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
        assert harness.session._announcement is None
        assert not harness.session.can_mix_announcement()
    finally:
        await harness.close()


async def test_one_announcement_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session mixes in one announcement, and takes the next once that one ended."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first = _overlay()
        await harness.announce(first, commits=5)

        assert not harness.session.mix_announcement(_overlay())
        harness.session.end_announcement(first)

        assert harness.session.mix_announcement(_overlay())
    finally:
        await harness.close()


async def test_chunk_queued_while_the_member_dsp_starts_over_is_not_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk the producer queues just before the member DSP starts over reaches it too."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID})
    try:
        await harness.start(source_limit=40)
        await harness.commit(30)
        assert harness.dsp_channel is not None
        take_lock = harness.session._take_dsp_feed_lock

        async def take_lock_after_the_producer_queued_a_chunk() -> None:
            harness.allow_source(41)
            await harness.settle()
            await take_lock()

        monkeypatch.setattr(
            harness.session, "_take_dsp_feed_lock", take_lock_after_the_producer_queued_a_chunk
        )

        assert harness.session.mix_announcement(_overlay())
        await harness.commit(3)
        harness.allow_source(None)
        await harness.commit(60)

        _, main = harness.timeline()
        _, dsp = harness.timeline(harness.dsp_channel)
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
    finally:
        await harness.close()


async def test_member_dsp_that_waits_for_its_output_to_be_read_starts_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A producer held up by a DSP process that takes no more input does not block the mix."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID}, dsp_capacity_slices=10)
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None

        await harness.announce(_overlay(), commits=80)

        _, main = harness.timeline()
        _, dsp = harness.timeline(harness.dsp_channel)
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
    finally:
        await harness.close()


async def test_next_item_replaced_while_the_member_dsp_starts_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping the item sent ahead does not wait for the DSP to take the dropped audio."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID}, dsp_capacity_slices=10)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(60)
        assert harness.dsp_channel is not None
        # a second item was sent ahead, which starts 4 s into the session audio
        item_offset_us = 4_000_000
        session._item_starts.append((item_offset_us, MagicMock()))
        cast("MagicMock", session.player).mass.streams.audio.fade_pending.return_value = False
        assert session.mix_announcement(_overlay())
        # the audio is sent again, and the DSP takes it as fast as its output is read
        await harness.commit(3)
        assert session._dsp_refeed_task is not None
        assert not session._dsp_refeed_task.done()

        assert await session.replace_next_media(MagicMock())
        for _ in range(200):
            if session._replacement is None:
                break
            harness.commit_permits.release()
            await harness.settle()

        assert session._replacement is None, "the cut waits for audio that was dropped"
        _, main = harness.timeline()
        _, dsp = harness.timeline(harness.dsp_channel)
        # the audio before the dropped item went out on both channels, the same on each
        assert len(main) == item_offset_us * SAMPLE_RATE // 1_000_000
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
    finally:
        await harness.close()


async def test_cut_refused_before_the_next_item_is_made_at_that_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that changes format with an item that starts soon is cut at that item."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        # the next item starts within the time an announcement may wait
        item_offset_us = 2_500_000
        harness.session._item_starts.append((item_offset_us, MagicMock()))
        item_start_us = first_us + item_offset_us
        clear_from = harness.push_stream.clear_from
        asked: list[int] = []

        async def refuse_before_the_item(timestamp_us: int) -> bool:
            asked.append(timestamp_us)
            return timestamp_us >= item_start_us and await clear_from(timestamp_us)

        monkeypatch.setattr(harness.push_stream, "clear_from", refuse_before_the_item)

        start_us = await harness.announce(_overlay())

        assert start_us == item_start_us
        # the earliest cut first, then the start of the item: nothing in between
        assert len(asked) == 2
        assert asked[0] < item_start_us == asked[1]
        _, mixed = harness.timeline()
        start = item_offset_us * SAMPLE_RATE // 1_000_000
        np.testing.assert_array_equal(mixed[:start], before[:start])
        np.testing.assert_allclose(
            mixed[start : start + OVERLAY_FRAMES],
            _expected_mix(_music(start, OVERLAY_FRAMES)),
            atol=1e-6,
        )
    finally:
        await harness.close()


async def test_cut_refused_long_before_the_next_item_fails_the_announcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An announcement does not wait for an item that starts seconds from now."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(60)
        first_us, before = harness.timeline()
        item_offset_us = 4_500_000
        harness.session._item_starts.append((item_offset_us, MagicMock()))
        item_start_us = first_us + item_offset_us
        clear_from = harness.push_stream.clear_from
        asked: list[int] = []

        async def refuse_before_the_item(timestamp_us: int) -> bool:
            asked.append(timestamp_us)
            return timestamp_us >= item_start_us and await clear_from(timestamp_us)

        monkeypatch.setattr(harness.push_stream, "clear_from", refuse_before_the_item)
        overlay = _overlay()

        assert harness.session.mix_announcement(overlay)
        await harness.commit(10)

        with pytest.raises(NativeAnnouncementUnavailable, match="cannot be replaced"):
            await overlay.wait_started()
        # only the earliest cut was asked for: the item starts too late to wait for
        assert len(asked) == 1
        assert asked[0] < item_start_us
        _, after = harness.timeline()
        np.testing.assert_array_equal(after[: len(before)], before)
    finally:
        await harness.close()


@pytest.mark.parametrize("changes_format", ["session", "member"])
async def test_announcement_is_not_offered_while_it_would_start_late(
    monkeypatch: pytest.MonkeyPatch, changes_format: str
) -> None:
    """Audio that cannot be sent again for seconds to come leaves the announcement to others."""
    harness = _MixHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(60)
        first_us, _ = harness.timeline()
        # the session, or a member, changed format with an item 4.5 s into the session audio
        switch_offset_us = 4_500_000
        if changes_format == "member":
            session._member_format_offset_us = switch_offset_us
        else:
            earlier_format = AudioFormat(
                content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
            )
            for chunk in session._history:
                if chunk.start_time_us - chunk.timeline_start_us < switch_offset_us:
                    chunk.pcm_format = earlier_format

        assert not session.can_mix_announcement()
        assert session.earliest_announcement_us() is None
        assert not session.mix_announcement(_overlay())

        # 1.5 s later the item is close enough to start the announcement with
        harness.clock.advance_us(1_500_000)
        assert session.can_mix_announcement()
        assert session.earliest_announcement_us() == first_us + switch_offset_us
    finally:
        await harness.close()


async def test_audio_in_an_earlier_format_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a format switch the announcement starts with the audio in the new format."""
    harness = _MixHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        earlier_format = AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
        )
        # the audio in the new format starts within the time an announcement may wait
        switch_offset_us = 2_500_000
        for chunk in session._history:
            if chunk.start_time_us - chunk.timeline_start_us < switch_offset_us:
                chunk.pcm_format = earlier_format
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)

        assert session.can_mix_announcement()
        start_us = await harness.announce(_overlay())

        assert start_us == first_us + switch_offset_us
        cleared.assert_awaited_once_with(start_us)
        _, mixed = harness.timeline()
        start = switch_offset_us * SAMPLE_RATE // 1_000_000
        np.testing.assert_array_equal(mixed[:start], before[:start])
        # right after a switch, when no audio in the new format was sent yet, nothing of
        # the audio sent far ahead can be sent again
        session._history[-1].pcm_format = earlier_format
        assert not session.can_mix_announcement()
    finally:
        await harness.close()


async def test_announcement_withdrawn_before_it_was_placed_lets_the_audio_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An announcement nobody plays any more does not keep the end of the audio waiting."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start(source_limit=20)
        await harness.commit(10)
        overlay = _overlay()
        assert harness.session.mix_announcement(overlay)
        # the source ends: the producer waits for the announcement to be placed
        harness.end_source()
        await harness.settle()

        harness.session.end_announcement(overlay)
        await harness.finish()

        assert not overlay.pending
        assert await overlay.wait_started() is None
        _, audio = harness.timeline()
        np.testing.assert_array_equal(audio, _music(0, 20 * SLICE_FRAMES))
    finally:
        await harness.close()


async def test_session_without_member_dsp_restarts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a member DSP process there is nothing to start over for an announcement."""
    harness = _MixHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        restart = AsyncMock(wraps=harness.session._restart_member_pipelines)
        monkeypatch.setattr(harness.session, "_restart_member_pipelines", restart)

        await harness.announce(_overlay())

        restart.assert_not_awaited()
    finally:
        await harness.close()


async def test_audio_a_member_got_in_another_format_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that changed format with an item takes the announcement from that item on."""
    harness = _MixHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        # the item starts within the time an announcement may wait
        item_offset_us = 2_500_000
        session._member_format_offset_us = item_offset_us
        cleared = AsyncMock(wraps=harness.push_stream.clear_from)
        monkeypatch.setattr(harness.push_stream, "clear_from", cleared)

        start_us = await harness.announce(_overlay())

        assert start_us == first_us + item_offset_us
        cleared.assert_awaited_once_with(start_us)
        _, mixed = harness.timeline()
        start = item_offset_us * SAMPLE_RATE // 1_000_000
        np.testing.assert_array_equal(mixed[:start], before[:start])
    finally:
        await harness.close()


@pytest.mark.parametrize("changes_format", [True, False])
async def test_item_a_member_changes_format_with_is_where_its_new_audio_starts(
    monkeypatch: pytest.MonkeyPatch, changes_format: bool
) -> None:
    """The session notes the item a member changes format with, and no other item."""
    first, second = per_track._media("item-1"), per_track._media("item-2")
    player = per_track._player()
    player._attr_current_media = first
    player.api.group.clients = [MagicMock(client_id="leader")]
    player.mass.player_queues.get_next_item.side_effect = per_track._next_item_in(
        ["item-1", "item-2"]
    )
    sources = {"item-1": 3, "item-2": 2}
    player.mass.streams.get_stream.side_effect = lambda media, *_args, **_kwargs: per_track._chunks(
        sources[media.queue_item_id]
    )
    session, _ = per_track._session(monkeypatch, player)
    member_format = PCM_FORMAT
    later_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
    )

    async def follow(_client_ids: list[str], *, later_item: bool = False) -> None:
        nonlocal member_format
        if later_item and changes_format:
            member_format = later_format

    monkeypatch.setattr(session, "_follow_session_sample_rate", follow)
    monkeypatch.setattr(session, "_get_member_preferred_format", lambda _id: member_format)
    # the session itself keeps its format: only the member changes
    monkeypatch.setattr(
        session, "_later_item_sample_rate", AsyncMock(return_value=per_track._SAMPLE_RATE)
    )
    noted: list[int] = []

    async def note_at_the_end(_self: SendspinPlaybackSession) -> None:
        noted.append(_self._member_format_offset_us)

    monkeypatch.setattr(SendspinPlaybackSession, "_wait_for_buffer_drain", note_at_the_end)
    assert session.set_next_media(second)

    await session._run_playback(first)

    # the second item starts after the three chunks of the first
    assert noted == [3 * per_track._CHUNK_DURATION_US if changes_format else 0]


async def test_stopped_playback_keeps_none_of_the_audio_its_dsp_still_had_to_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audio the member DSP did not take yet when the playback stops is let go."""
    harness = _MixHarness(monkeypatch, dsp_ids={LEADER_ID}, dsp_capacity_slices=10)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(60)
        assert session.mix_announcement(_overlay())
        # the audio is sent again, and the DSP takes it as fast as its output is read
        await harness.commit(3)
        assert len(session._dsp_refeed_chunks) > 10

        await session.cancel("stop command")

        assert not session._dsp_refeed_chunks
        assert session._dsp_refeed_task is None
    finally:
        await harness.close()


class _ChannelResolvingRole:
    """A player role, which asks the session for its channel when its audio needs are read."""

    def __init__(self, session: SendspinPlaybackSession) -> None:
        self._session = session

    def get_audio_requirements(self) -> object:
        return self._session._resolve_channel_for_player(LEADER_ID)

    def supports_timestamped_clear(self) -> bool:
        return True

    def get_min_buffer_us(self) -> int:
        return 500_000

    def get_required_lead_time_us(self) -> int:
        return 150_000

    def get_output_delay_us(self) -> int:
        return 0


def _real_leader(
    monkeypatch: pytest.MonkeyPatch, player: MagicMock, session: SendspinPlaybackSession
) -> SendspinPlayer:
    """Have a real Sendspin player answer for the features of the player a session plays for."""
    leader = SendspinPlayer.__new__(SendspinPlayer)
    leader._protocol_id = LEADER_ID
    leader._cache = {}
    leader._attr_supported_features = {PlayerFeature.ENQUEUE}
    leader._player = cast(
        "Any", SimpleNamespace(active_group=None, volume_control="native", volume_level=30)
    )
    leader.playback_session = session
    # it plays alone in its session
    monkeypatch.setattr(leader, "session_players", lambda: [leader], raising=False)
    role = _ChannelResolvingRole(session)
    client = SimpleNamespace(
        client_id=LEADER_ID,
        negotiated_role_ids=["player@v1"],
        active_roles=[role],
        roles_by_family=lambda family: [role] if family == "player" else [],
    )
    leader.api = cast("Any", SimpleNamespace(group=SimpleNamespace(clients=[client])))
    player.api.group.clients = [client]
    # the session reads the playback methods of its player, which follow from its features
    type(player).playback_methods = property(lambda _self: leader.playback_methods)
    return leader


async def test_features_are_read_while_the_session_has_no_dsp_pipelines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The features of a playing player are read without asking its session for a channel.

    The session reads them back to resolve a channel while it has no pipeline for the
    player, as after its DSP pipelines started over.
    """
    media = per_track._media("item-1")
    player = per_track._player()
    player._attr_current_media = media
    player.mass.player_queues.get_next_item.return_value = None
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: per_track._chunks(10)
    session, push_stream = per_track._session(monkeypatch, player)
    leader = _real_leader(monkeypatch, player, session)
    push_stream.hold_commits_after = 3
    playback = asyncio.create_task(session._run_playback(media))
    try:
        while push_stream._commits < 3 and not playback.done():
            await per_track._real_sleep(0)
        await session._restart_member_pipelines()
        assert session.plays_audio

        assert PlayerFeature.PLAY_ANNOUNCEMENT in leader.supported_features
        assert leader.announcement_features
        # the full check is what resolves the channel, once the announcement is there
        assert session.can_mix_announcement()
    finally:
        push_stream.commits_released.set()
        await asyncio.wait_for(playback, 5)


async def test_track_plays_to_its_end_on_a_player_that_offers_announcements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track of 8 seconds plays all of its audio, with the features read along the way."""
    media = per_track._media("item-1")
    player = per_track._player()
    player._attr_current_media = media
    player.mass.player_queues.get_next_item.return_value = None
    player.mass.streams.get_stream.side_effect = lambda *_args, **_kwargs: per_track._chunks(80)
    session, push_stream = per_track._session(monkeypatch, player)
    leader = _real_leader(monkeypatch, player, session)
    offered: list[bool] = []
    commit_audio = push_stream.commit_audio

    async def commit_and_read_features() -> int:
        # as every state update of the player does
        offered.append(PlayerFeature.PLAY_ANNOUNCEMENT in leader.supported_features)
        return await commit_audio()

    monkeypatch.setattr(push_stream, "commit_audio", commit_and_read_features)

    # a playback whose commits fail never ends
    await asyncio.wait_for(session._run_playback(media), 10)

    assert push_stream._commits == 80
    assert any(offered)
    # nothing is left to mix into once the audio came to its end
    assert PlayerFeature.PLAY_ANNOUNCEMENT not in leader.supported_features
