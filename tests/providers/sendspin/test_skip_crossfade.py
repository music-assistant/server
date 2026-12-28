"""
Tests for the crossfade of a Sendspin player that skips to another item of its queue.

The session runs against a real PushStream, as in test_announcement_mix.py. Each item is a ramp
whose sample value tells its frame, with a sign or scale of its own, so the audio at each
timestamp can be checked sample by sample.
"""

from __future__ import annotations

import asyncio
from itertools import pairwise
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.server.push_stream import MAIN_CHANNEL
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import PlaybackMethod
from music_assistant.providers.sendspin import playback
from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.sendspin.skip_crossfade import SKIP_CROSSFADE_S, SkipCrossfade
from tests.providers.sendspin.test_announcement_mix import _left, _MixHarness, _music, _overlay
from tests.providers.sendspin.test_dsp_channel_alignment import (
    LEADER_ID,
    PCM_FORMAT,
    SAMPLE_RATE,
    SLICE_FRAMES,
)
from tests.providers.sendspin.test_pause_fade import _bridge_client, _smooth_transitions_off
from tests.providers.sendspin.test_play_media_progress import _media, _play_media, _player

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from aiosendspin.server.push_stream import CachedPCMChunk

    from music_assistant.providers.sendspin.playback import SendspinPlaybackSession

CROSSFADE_FRAMES = int(SAMPLE_RATE * SKIP_CROSSFADE_S)
CROSSFADE_US = int(SKIP_CROSSFADE_S * 1_000_000)
# the sign and scale of the ramp of each item, so the audio tells which item it is from
ITEM_SCALES = {"item-1": 1.0, "item-2": -1.0, "item-3": -0.5}


def _item_audio(item: int, first_frame: int, frames: int) -> np.ndarray:
    """Return frames of the audio of a queue item."""
    return (_music(first_frame, frames) * ITEM_SCALES[f"item-{item}"]).astype(np.float32)


def _fade_out(frames: int) -> np.ndarray:
    """Return the gain the item that played fades out with, over a crossfade of `frames`."""
    return np.asarray(0.5 + 0.5 * np.cos(np.pi * np.arange(frames) / frames))


def _crossfaded(old: np.ndarray, new: np.ndarray) -> np.ndarray:
    """Return the crossfade from `old` into `new`, computed frame by frame."""
    gain = _fade_out(len(old))
    return np.asarray(old * gain + new[: len(old)] * (1 - gain))


def _stereo(mono: np.ndarray) -> bytes:
    return np.repeat(mono.astype(np.float32), 2).tobytes()


class _SkipHarness(_MixHarness):
    """A session harness that plays item 1 of a queue, and the items it skips to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, dsp_ids: set[str] | None = None) -> None:
        super().__init__(monkeypatch, dsp_ids)
        player = cast("MagicMock", self.session.player)
        player.playback_method = PlaybackMethod.PLAYER_QUEUE
        player.mass.streams.audio.fade_pending.return_value = False
        player.mass.streams.audio.fade_into_pending.return_value = False
        player.mass.streams.get_stream.side_effect = lambda media, *_a, **_k: self._item_source(
            media
        )
        # item 2 sends its first audio once this is set
        self.target_ready = asyncio.Event()
        self.target_ready.set()
        # how many slices item 2 has, None for no end
        self.target_slices: int | None = None
        self.target_fails = False

    async def start(self, source_limit: int | None = None) -> None:
        """Start playing item 1 and wait until the first commit is done."""
        self.allow_source(source_limit)
        await self.session.start(_media(1))
        await self._until(self._parked)
        await self.settle()

    async def skip(self, media: PlayerMedia) -> bool:
        """Skip to an item, committing until the session took the skip or turned it down."""
        skipping = asyncio.create_task(self.session.skip_to(media))
        for _ in range(1000):
            if skipping.done():
                return skipping.result()
            self.released += 1
            self.commit_permits.release()
            await self.settle()
        raise AssertionError("the skip did not get there")

    async def until(self, condition: Callable[[], bool]) -> None:
        """Commit, in real time, until a condition holds."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while not condition():
            if loop.time() > deadline:
                raise AssertionError("the session did not get there")
            self.released += 1
            self.commit_permits.release()
            await self.settle()
            await asyncio.sleep(0.01)

    def cut_offset_us(self) -> int:
        """Return where the first audio the players can take anew starts in the session audio."""
        push_stream = self.session._push_stream
        assert push_stream is not None
        _, _, resend = self.session._replaceable_audio(push_stream)
        return resend[0].start_time_us - resend[0].timeline_start_us

    async def _item_source(self, media: PlayerMedia) -> AsyncIterator[bytes]:
        if media.queue_item_id == "item-1":
            async for chunk in self._source():
                yield chunk
            return
        scale = ITEM_SCALES[cast("str", media.queue_item_id)]
        slices = None
        if media.queue_item_id == "item-2":
            await self.target_ready.wait()
            if self.target_fails:
                raise MediaNotFoundError("gone")
            slices = self.target_slices
        index = 0
        while slices is None or index < slices:
            yield _stereo(_music(index * SLICE_FRAMES, SLICE_FRAMES) * scale)
            index += 1


def _record_clears(harness: _MixHarness, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    cleared = AsyncMock(wraps=harness.push_stream.clear_from)
    monkeypatch.setattr(harness.push_stream, "clear_from", cleared)
    return cleared


def _cut_us(cleared: AsyncMock) -> int:
    """Return the server-clock time of the one cut that was made."""
    cleared.assert_awaited_once()
    return cast("int", cleared.await_args_list[0].args[0])


def _frame(offset_us: int) -> int:
    return offset_us * SAMPLE_RATE // 1_000_000


# -- The crossfade itself ------------------------------------------------------


async def test_crossfade_gains_add_up_to_the_full_level() -> None:
    """The item that played fades out over a cosine, and the new item fades in by as much."""
    level = np.full(CROSSFADE_FRAMES, 0.9, dtype=np.float32)
    steady = SkipCrossfade(PCM_FORMAT)
    steady.start(0, _stereo(level))
    # the same level in both items: the mix stays on it, so it never clips
    np.testing.assert_allclose(_left(steady.mix(_stereo(level), 0, PCM_FORMAT)), level, atol=1e-6)

    old = _item_audio(1, 0, CROSSFADE_FRAMES)
    new = _item_audio(2, 0, CROSSFADE_FRAMES)
    crossfade = SkipCrossfade(PCM_FORMAT)
    crossfade.start(0, _stereo(old))
    mixed = _left(crossfade.mix(_stereo(new), 0, PCM_FORMAT))

    np.testing.assert_allclose(mixed, _crossfaded(old, new), atol=1e-7)
    # it starts on the item that played and ends on the new item
    assert mixed[0] == old[0]
    assert mixed[-1] == pytest.approx(new[-1], abs=1e-9)


async def test_crossfade_leaves_the_audio_around_it_alone() -> None:
    """Only the audio from the start of the crossfade to its end gets the item that played."""
    new = _item_audio(2, 0, 4 * CROSSFADE_FRAMES)
    # not placed yet: nothing to mix in
    unplaced = SkipCrossfade(PCM_FORMAT)
    assert unplaced.mix(_stereo(new), 0, PCM_FORMAT) == _stereo(new)
    assert unplaced.end_offset_us is None

    crossfade = SkipCrossfade(PCM_FORMAT)
    crossfade.start(CROSSFADE_US, _stereo(_item_audio(1, 0, CROSSFADE_FRAMES)))
    mixed = _left(crossfade.mix(_stereo(new), 0, PCM_FORMAT))

    assert crossfade.end_offset_us == 2 * CROSSFADE_US
    np.testing.assert_array_equal(mixed[:CROSSFADE_FRAMES], new[:CROSSFADE_FRAMES])
    np.testing.assert_array_equal(mixed[2 * CROSSFADE_FRAMES :], new[2 * CROSSFADE_FRAMES :])
    assert not np.array_equal(
        mixed[CROSSFADE_FRAMES : 2 * CROSSFADE_FRAMES], new[CROSSFADE_FRAMES : 2 * CROSSFADE_FRAMES]
    )
    # audio in another format than the crossfade's is not its audio
    other_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
    )
    assert crossfade.mix(_stereo(new), CROSSFADE_US, other_format) == _stereo(new)


async def test_crossfade_mixes_the_same_whatever_the_chunks() -> None:
    """Audio that arrives in chunks of any size gets the mix of the audio as a whole."""
    crossfade = SkipCrossfade(PCM_FORMAT)
    # a start between two frames of a chunk
    crossfade.start(123_450, _stereo(_item_audio(1, 0, CROSSFADE_FRAMES)))
    pcm = _stereo(_item_audio(2, 0, SAMPLE_RATE))
    whole = crossfade.mix(pcm, 0, PCM_FORMAT)

    pieces: list[bytes] = []
    frame = 0
    for frames in (4800, 1, 4799, 12345, 7, 480, 25_568):
        piece = pcm[frame * 8 : (frame + frames) * 8]
        pieces.append(crossfade.mix(piece, frame * 1_000_000 // SAMPLE_RATE, PCM_FORMAT))
        frame += frames

    assert frame == SAMPLE_RATE
    assert b"".join(pieces) == whole


async def test_crossfade_follows_the_session_to_another_sample_rate() -> None:
    """A skip into an item at another rate crossfades in that rate, over as long."""
    crossfade = SkipCrossfade(PCM_FORMAT)
    crossfade.start(0, _stereo(np.full(CROSSFADE_FRAMES, 0.5, dtype=np.float32)))
    other_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
    )

    await crossfade.convert(other_format)

    assert crossfade.pcm_format == other_format
    end_offset_us = crossfade.end_offset_us
    assert end_offset_us is not None
    assert abs(end_offset_us - CROSSFADE_US) <= 1_000
    silence = np.zeros(44100, dtype=np.float32)
    mixed = _left(crossfade.mix(_stereo(silence), 0, other_format))
    assert mixed[1000] > 0.4
    assert not mixed[end_offset_us * 44100 // 1_000_000 + 10 :].any()


async def test_cancelled_crossfade_ends_its_wait() -> None:
    """A wait for the crossfade to be placed returns once the audio it plays over stopped."""
    crossfade = SkipCrossfade(PCM_FORMAT)
    waiting = asyncio.create_task(crossfade.wait_placed())
    await asyncio.sleep(0)

    crossfade.cancel()

    await asyncio.wait_for(waiting, 1)
    assert crossfade.cancelled


# -- A skip in a playing session -----------------------------------------------


async def test_skip_crossfades_into_the_item_from_the_first_audio_the_players_take_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The item that played fades out over the start of the new item, on the same stream."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        cleared = _record_clears(harness, monkeypatch)
        hard_clear = MagicMock(wraps=harness.push_stream.clear)
        monkeypatch.setattr(harness.push_stream, "clear", hard_clear)
        task = session.playback_task
        target = _media(2)
        # the first chunk the players can still take a replacement for
        replaceable_us = next(
            chunk.start_time_us
            for chunk in session._history
            if chunk.start_time_us >= harness.clock.now_us() + 300_000
        )

        assert await harness.skip(target)
        await harness.commit(30)

        cleared.assert_awaited_once_with(replaceable_us)
        cut_us = replaceable_us
        start = _frame(cut_us - first_us)
        _, heard = harness.timeline()
        np.testing.assert_array_equal(heard[:start], before[:start])
        np.testing.assert_allclose(
            heard[start : start + CROSSFADE_FRAMES],
            _crossfaded(
                _item_audio(1, start, CROSSFADE_FRAMES), _item_audio(2, 0, CROSSFADE_FRAMES)
            ),
            atol=1e-6,
        )
        rest = len(heard) - start - CROSSFADE_FRAMES
        assert rest > SAMPLE_RATE
        np.testing.assert_array_equal(
            heard[start + CROSSFADE_FRAMES :], _item_audio(2, CROSSFADE_FRAMES, rest)
        )
        # the players keep their stream: nothing is dropped at once, no new playback starts
        hard_clear.assert_not_called()
        cast("MagicMock", session._stop_push_stream).assert_not_called()
        assert session.playback_task is task
        assert task is not None
        assert not task.done()
        assert session._announcement is None
        assert [media for _, media in session._item_starts][-1] is target
        assert session._item_starts[-1][0] == cut_us - first_us
        # the session keeps the audio as the players have it, on the timeline they play it on
        history = list(session._history)
        assert {chunk.timeline_start_us for chunk in history} == {first_us}
        assert all(
            chunk.start_time_us + chunk.duration_us == after.start_time_us
            for chunk, after in pairwise(history)
        )
    finally:
        await harness.close()


async def test_member_dsp_gets_the_same_crossfade_as_the_main_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The players of a group take the crossfade from one cut, at the same samples."""
    harness = _SkipHarness(monkeypatch, dsp_ids={LEADER_ID})
    try:
        await harness.start()
        await harness.commit(50)
        assert harness.dsp_channel is not None
        cleared = _record_clears(harness, monkeypatch)

        assert await harness.skip(_media(2))
        await harness.commit(40)

        cleared.assert_awaited_once()
        main_first_us, main = harness.timeline()
        dsp_first_us, dsp = harness.timeline(harness.dsp_channel)
        assert dsp_first_us == main_first_us
        assert len(dsp) == len(main)
        np.testing.assert_array_equal(dsp, main)
        start = _frame(_cut_us(cleared) - main_first_us)
        np.testing.assert_allclose(
            dsp[start : start + CROSSFADE_FRAMES],
            _crossfaded(
                _item_audio(1, start, CROSSFADE_FRAMES), _item_audio(2, 0, CROSSFADE_FRAMES)
            ),
            atol=1e-6,
        )
    finally:
        await harness.close()


async def test_crossfade_ends_at_the_start_of_an_item_sent_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item that ends shortly after the cut fades out over what is left of it."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, _ = harness.timeline()
        # the queue handed over an item that starts 0.1 s after the cut
        next_offset_us = harness.cut_offset_us() + 100_000
        session._item_starts.append((next_offset_us, _media(5)))
        cleared = _record_clears(harness, monkeypatch)

        assert await harness.skip(_media(2))
        await harness.commit(30)

        start = _frame(_cut_us(cleared) - first_us)
        tail = _frame(100_000)
        _, heard = harness.timeline()
        np.testing.assert_allclose(
            heard[start : start + tail],
            _crossfaded(_item_audio(1, start, tail), _item_audio(2, 0, tail)),
            atol=1e-6,
        )
        # the item handed over is gone: the new item plays on in full
        np.testing.assert_array_equal(
            heard[start + tail :], _item_audio(2, tail, len(heard) - start - tail)
        )
        assert [media.queue_item_id for _, media in session._item_starts] == ["item-1", "item-2"]
    finally:
        await harness.close()


async def test_skip_cut_at_the_start_of_an_item_sent_ahead_plays_the_new_item_from_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut at the start of the next item leaves nothing to fade out: the item before it ended."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        # a player that changes format with the next item takes a cut only from that item on
        item_offset_us = 1_500_000
        session._item_starts.append((item_offset_us, _media(5)))
        item_start_us = first_us + item_offset_us
        clear_from = harness.push_stream.clear_from

        async def refuse_before_the_item(timestamp_us: int) -> bool:
            return timestamp_us >= item_start_us and await clear_from(timestamp_us)

        monkeypatch.setattr(harness.push_stream, "clear_from", refuse_before_the_item)

        assert await harness.skip(_media(2))
        await harness.commit(30)

        start = _frame(item_offset_us)
        _, heard = harness.timeline()
        np.testing.assert_array_equal(heard[:start], before[:start])
        np.testing.assert_array_equal(heard[start:], _item_audio(2, 0, len(heard) - start))
        assert session._announcement is None
    finally:
        await harness.close()


async def test_skip_the_players_take_a_cut_for_only_seconds_from_now_is_not_crossfaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skip does not wait for an item that starts more than 2 seconds from now."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        item_offset_us = 2_750_000
        session._item_starts.append((item_offset_us, _media(5)))
        item_start_us = first_us + item_offset_us
        clear_from = harness.push_stream.clear_from
        asked: list[int] = []

        async def refuse_before_the_item(timestamp_us: int) -> bool:
            asked.append(timestamp_us)
            return timestamp_us >= item_start_us and await clear_from(timestamp_us)

        monkeypatch.setattr(harness.push_stream, "clear_from", refuse_before_the_item)

        assert not await harness.skip(_media(2))

        assert len(asked) == 1
        assert asked[0] < item_start_us
        assert session._announcement is None
        _, after = harness.timeline()
        np.testing.assert_array_equal(after[: len(before)], before)
    finally:
        await harness.close()


async def test_crossfade_is_as_long_as_the_audio_produced_beyond_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that has no more audio after the cut fades out over the audio it had."""
    harness = _SkipHarness(monkeypatch)
    slices = 50
    try:
        # the source sends 5 s and then waits: nothing was produced beyond what was sent
        await harness.start(source_limit=slices)
        await harness.until(lambda: len(harness.timeline()[1]) == slices * SLICE_FRAMES)
        first_us, before = harness.timeline()
        sent_until_us = first_us + slices * SLICE_FRAMES * 1_000_000 // SAMPLE_RATE
        # 0.45 s of it is left to play: only its last chunk can be taken anew
        harness.clock.advance_us(sent_until_us - 450_000 - harness.clock.now_us())
        cleared = _record_clears(harness, monkeypatch)

        assert await harness.skip(_media(2))
        await harness.until(lambda: len(harness.timeline()[1]) > len(before) + SAMPLE_RATE)

        cut_us = _cut_us(cleared)
        assert cut_us == sent_until_us - 100_000
        cut = _frame(cut_us - first_us)
        tail = len(before) - cut
        # the audio that played is no longer kept, once the clock moved on
        heard_first_us, heard = harness.timeline()
        start = _frame(cut_us - heard_first_us)
        np.testing.assert_array_equal(heard[:start], before[cut - start : cut])
        np.testing.assert_allclose(
            heard[start : start + tail],
            _crossfaded(_item_audio(1, cut, tail), _item_audio(2, 0, tail)),
            atol=1e-6,
        )
        np.testing.assert_array_equal(
            heard[start + tail :], _item_audio(2, tail, len(heard) - start - tail)
        )
    finally:
        await harness.close()


async def test_crossfade_takes_the_audio_produced_beyond_what_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The item that played fades out over its full length also with little audio sent ahead."""
    harness = _SkipHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(5)
        first_us, before = harness.timeline()
        sent_until_us = first_us + len(before) * 1_000_000 // SAMPLE_RATE
        # 0.45 s of it is left to play: only its last chunk can be taken anew, while the source
        # produced seconds more
        harness.clock.advance_us(sent_until_us - 450_000 - harness.clock.now_us())
        cleared = _record_clears(harness, monkeypatch)

        assert await harness.skip(_media(2))
        await harness.commit(30)

        cut_us = _cut_us(cleared)
        assert cut_us == sent_until_us - 100_000
        cut = _frame(cut_us - first_us)
        heard_first_us, heard = harness.timeline()
        start = _frame(cut_us - heard_first_us)
        np.testing.assert_allclose(
            heard[start : start + CROSSFADE_FRAMES],
            _crossfaded(_item_audio(1, cut, CROSSFADE_FRAMES), _item_audio(2, 0, CROSSFADE_FRAMES)),
            atol=1e-6,
        )
        np.testing.assert_array_equal(
            heard[start + CROSSFADE_FRAMES :],
            _item_audio(2, CROSSFADE_FRAMES, len(heard) - start - CROSSFADE_FRAMES),
        )
    finally:
        await harness.close()


async def test_skip_with_no_audio_left_to_take_anew_plays_the_item_after_the_audio_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the players play all audio they were sent, the new item follows it as it is."""
    harness = _SkipHarness(monkeypatch)
    slices = 50
    try:
        await harness.start(source_limit=slices)
        await harness.until(lambda: len(harness.timeline()[1]) == slices * SLICE_FRAMES)
        first_us, before = harness.timeline()
        sent_until_us = first_us + slices * SLICE_FRAMES * 1_000_000 // SAMPLE_RATE
        # 0.2 s of it is left to play, which is too close to take anew
        harness.clock.advance_us(sent_until_us - 200_000 - harness.clock.now_us())
        cleared = _record_clears(harness, monkeypatch)

        def new_chunks() -> list[CachedPCMChunk]:
            return [
                chunk
                for chunk in harness.push_stream.get_cached_pcm_chunks(MAIN_CHANNEL)
                if chunk.timestamp_us >= sent_until_us
            ]

        assert await harness.skip(_media(2))
        await harness.until(lambda: len(new_chunks()) > 10)

        cleared.assert_not_awaited()
        # the audio that was sent plays out as it was
        sent = [
            chunk
            for chunk in harness.push_stream.get_cached_pcm_chunks(MAIN_CHANNEL)
            if chunk.timestamp_us < sent_until_us
        ]
        assert sent[-1].timestamp_us + sent[-1].duration_us == sent_until_us
        kept = np.concatenate([_left(chunk.pcm_data) for chunk in sent])
        np.testing.assert_array_equal(kept, before[len(before) - len(kept) :])
        # the new item from its first frame on, once the players can take it: a source this
        # late leaves the players a short gap, whatever item it plays
        assert new_chunks()[0].timestamp_us - sent_until_us < 100_000
        new = np.concatenate([_left(chunk.pcm_data) for chunk in new_chunks()])
        np.testing.assert_array_equal(new, _item_audio(2, 0, len(new)))
        assert harness.session._item_starts[-1][0] == sent_until_us - first_us
    finally:
        await harness.close()


async def test_item_late_with_its_audio_starts_at_the_end_of_the_fade_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the new item has no audio by the cut, the item that played fades out to silence."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        first_us, before = harness.timeline()
        cleared = _record_clears(harness, monkeypatch)
        harness.target_ready.clear()
        target = _media(2)

        assert await harness.skip(target)
        cut_offset_us = _cut_us(cleared) - first_us
        # the cut is less than half a second away, so the source is late after that
        await harness.until(lambda: session._item_starts[-1][0] != cut_offset_us)
        harness.target_ready.set()
        await harness.commit(30)

        assert session._item_starts[-1] == (cut_offset_us + CROSSFADE_US, target)
        assert cut_offset_us not in session._item_pulls
        assert session._item_pulls[cut_offset_us + CROSSFADE_US] == 2
        start = _frame(cut_offset_us)
        _, heard = harness.timeline()
        np.testing.assert_array_equal(heard[:start], before[:start])
        np.testing.assert_allclose(
            heard[start : start + CROSSFADE_FRAMES],
            _item_audio(1, start, CROSSFADE_FRAMES) * _fade_out(CROSSFADE_FRAMES),
            atol=1e-6,
        )
        # the new item from its first frame on, right after the fade out
        np.testing.assert_array_equal(
            heard[start + CROSSFADE_FRAMES :],
            _item_audio(2, 0, len(heard) - start - CROSSFADE_FRAMES),
        )
    finally:
        await harness.close()


@pytest.mark.parametrize("follows", [False, True])
@pytest.mark.parametrize("fails", [False, True])
async def test_item_without_audio_lets_the_item_before_it_fade_out(
    monkeypatch: pytest.MonkeyPatch, *, fails: bool, follows: bool
) -> None:
    """
    An item that ends or fails without audio still gets the fade out, and the queue moves on.

    :param fails: Whether the item fails, else it ends without audio.
    :param follows: Whether the queue hands over an item to play after it.
    """
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    player = cast("MagicMock", session.player)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, _ = harness.timeline()
        cleared = _record_clears(harness, monkeypatch)
        harness.target_slices = 0
        harness.target_fails = fails
        target = _media(2)
        target.queue_session_id = "session-2"
        player.playback_methods = {PlaybackMethod.PLAYER_QUEUE}
        player.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            session_id="session-2", queue=SimpleNamespace(flow_mode=False)
        )
        player.mass.player_queues.get_next_item.return_value = (
            SimpleNamespace(queue_item_id="item-3") if follows else None
        )

        assert await harness.skip(target)
        if follows:
            _hand_over(session, _media(3))
            await harness.commit(30)
        else:
            await harness.finish()

        start = _frame(_cut_us(cleared) - first_us)
        _, heard = harness.timeline()
        np.testing.assert_allclose(
            heard[start : start + CROSSFADE_FRAMES],
            _item_audio(1, start, CROSSFADE_FRAMES) * _fade_out(CROSSFADE_FRAMES),
            atol=1e-6,
        )
        rest = len(heard) - start - CROSSFADE_FRAMES
        if follows:
            # the item after it starts at the end of the fade out
            np.testing.assert_array_equal(
                heard[start + CROSSFADE_FRAMES :], _item_audio(3, 0, rest)
            )
        else:
            assert rest == 0
        player.mass.player_queues.track_loaded_in_buffer.assert_called_once_with(
            "queue-1", "item-2"
        )
    finally:
        await harness.close()


def _hand_over(session: SendspinPlaybackSession, media: PlayerMedia) -> None:
    """Hand over the item to follow the item that plays, as the queue does."""
    session._next_media = media
    session._next_media_ready.set()


async def test_skip_takes_over_the_queue_session_of_its_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue hands over the items after the new item to the session that plays on."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    player = cast("MagicMock", session.player)
    try:
        await harness.start()
        await harness.commit(50)
        _hand_over(session, _media(9))
        target = _media(2)
        target.queue_session_id = "session-2"
        player.playback_methods = {PlaybackMethod.PLAYER_QUEUE}
        player.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            session_id="session-2", queue=SimpleNamespace(flow_mode=False)
        )
        assert not session._takes_handovers(target)

        assert await harness.skip(target)

        assert session._queue_session_id == "session-2"
        assert session._takes_handovers(target)
        assert session._next_media is None
        assert not session._next_media_ready.is_set()
    finally:
        await harness.close()


async def _skip_after_the_queue_moved_on(
    monkeypatch: pytest.MonkeyPatch, new_session_id: str | None
) -> tuple[SendspinPlaybackSession, bool, bool]:
    """
    Play item 1, have the queue move on from its session and end the stream of item 1, then skip.

    The streams controller ends the stream of an item at its next chunk once the queue opened
    another session, which the queue does before it loads the item it skips to.

    :return: The session, whether its producer was still running before the skip, and whether
        the skip crossfaded.
    """
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    player = cast("MagicMock", session.player)
    player.playback_methods = {PlaybackMethod.PLAYER_QUEUE}
    queue_data = SimpleNamespace(session_id="session-1", queue=SimpleNamespace(flow_mode=False))
    player.mass.player_queues.queue_data_or_none.return_value = queue_data
    try:
        first = _media(1)
        first.queue_session_id = "session-1"
        harness.allow_source(80)
        await session.start(first)
        await harness.commit(50)
        queue_data.session_id = new_session_id
        harness.end_source()
        await harness.settle()
        producer = session._producer_task
        producing = producer is not None and not producer.done()
        target = _media(2)
        target.queue_session_id = new_session_id
        return session, producing, await harness.skip(target)
    finally:
        await harness.close()


async def test_skip_the_queue_opened_a_session_for_still_crossfades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream the session read ends as the queue opens a new session, the skip still fades."""
    _session, producing, crossfaded = await _skip_after_the_queue_moved_on(monkeypatch, "session-2")

    assert producing
    assert crossfaded


async def test_session_of_a_queue_that_stopped_ends_with_its_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue that stopped plays nothing more, so the session ends with the stream it read."""
    session, producing, crossfaded = await _skip_after_the_queue_moved_on(monkeypatch, None)

    assert not producing
    assert session._audio_ended
    assert not crossfaded


async def test_item_cut_off_before_its_audio_by_another_queue_session_is_not_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item sent ahead whose stream ends without audio as the queue moves on is not loaded."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    player = cast("MagicMock", session.player)
    player.playback_methods = {PlaybackMethod.PLAYER_QUEUE}
    queue_data = SimpleNamespace(session_id="session-1", queue=SimpleNamespace(flow_mode=False))
    player.mass.player_queues.queue_data_or_none.return_value = queue_data
    player.mass.player_queues.get_next_item.return_value = SimpleNamespace(queue_item_id="item-2")
    try:
        first = _media(1)
        first.queue_session_id = "session-1"
        harness.allow_source(80)
        await session.start(first)
        await harness.commit(20)
        sent_ahead = _media(2)
        sent_ahead.queue_session_id = "session-1"
        harness.target_ready.clear()
        harness.target_slices = 0
        _hand_over(session, sent_ahead)
        harness.end_source()
        await harness.until(lambda: len(session._item_starts) == 2)
        queue_data.session_id = "session-2"
        harness.target_ready.set()
        await harness.settle()

        player.mass.player_queues.track_loaded_in_buffer.assert_not_called()
    finally:
        await harness.close()


async def test_new_item_publishes_its_position_from_where_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new item shows no position of the item that played, and counts from its start."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    player = cast("MagicMock", session.player)
    try:
        await harness.start()
        await harness.commit(50)
        first_us, _ = harness.timeline()
        # past the first seconds of the item that played
        harness.clock.advance_us(first_us + 3_000_000 - harness.clock.now_us())
        await harness.commit(5)
        cleared = _record_clears(harness, monkeypatch)
        target = _media(2)
        # as play_media does before the skip
        player.current_media = target
        player._attr_elapsed_time = None
        player.update_state.reset_mock()
        # a second on, the audio the cut commits first would publish a position of 0:04
        harness.clock.advance_us(1_000_000)

        assert await harness.skip(target)
        await harness.commit(20)

        assert player._attr_elapsed_time is None
        player.update_state.assert_not_called()
        cut_us = _cut_us(cleared)
        item_start = next(
            call
            for call in reversed(player.mass.call_later.call_args_list)
            if call.kwargs["task_id"].startswith("sendspin_item_start_")
        )
        # due when the new item starts to play
        assert item_start.args[0] == pytest.approx((cut_us - harness.clock.now_us()) / 1_000_000)
        harness.clock.advance_us(cut_us + 250_000 - harness.clock.now_us())
        await item_start.args[1]()

        assert player._attr_elapsed_time == pytest.approx(0.25)
        player.update_state.assert_called_once()
    finally:
        await harness.close()


class _PublishingPlayer:
    """
    A Sendspin player that publishes the item its queue shows, on the timeline of a session.

    Its metadata and visualizer roles record what the clients get. The queue shows an item the
    moment it is pressed for and counts its position from then, as for a Next.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, harness: _SkipHarness) -> None:
        self.harness = harness
        self.metadata_role = MagicMock()
        self.visualizer_role = MagicMock()
        self.shown: PlayerMedia | None = None
        self.pressed_us = 0
        # where each metadata update puts position 0 of the item, on the server clock
        self.progress_anchors: list[int] = []
        self.tasks: list[asyncio.Task[Any]] = []
        clock = SimpleNamespace(now_us=harness.clock.now_us)
        properties: dict[str, Callable[[SendspinPlayer], object]] = {
            "provider": lambda _self: SimpleNamespace(server_api=SimpleNamespace(clock=clock)),
            "protocol_id": lambda _self: "sendspin-1",
            "synced_to": lambda _self: None,
            "available": lambda _self: True,
            "playback_methods": lambda _self: {PlaybackMethod.PLAYER_QUEUE},
            "corrected_elapsed_time": lambda _self: (clock.now_us() - self.pressed_us) / 1e6,
            "_player_media": lambda _self: self.shown,
            "_player_playing": lambda _self: True,
            "_metadata_role": lambda _self: self.metadata_role,
            "_visualizer_role": lambda _self: self.visualizer_role,
            "_controller_role": lambda _self: None,
            "_color_role": lambda _self: None,
        }
        for name, getter in properties.items():
            monkeypatch.setattr(SendspinPlayer, name, property(getter), raising=False)
        monkeypatch.setattr(SendspinPlayer, "_send_album_artwork", AsyncMock())
        monkeypatch.setattr(SendspinPlayer, "_send_artist_artwork", AsyncMock())
        monkeypatch.setattr(SendspinPlayer, "_album_artist", AsyncMock(return_value=None))
        monkeypatch.setattr(SendspinPlayer, "on_upcoming_item_changed", MagicMock())
        player = self.player = SendspinPlayer.__new__(SendspinPlayer)
        player._published_item = None
        player._published_metadata = None
        player._published_effective_us = None
        player._published_held_queue_id = None
        player._scheduled_item = None
        player._metadata_generation = 0
        player._content_takeover_pending = False
        player._metadata_lock = asyncio.Lock()
        player._last_beat_queue_item_id = None
        player._last_beat_anchor_us = None
        player._beat_retry_task = None
        player._beat_retry_queue_item_id = None
        player.playback_session = harness.session
        self.queue_items = {
            f"item-{item}": SimpleNamespace(
                queue_item_id=f"item-{item}",
                media_item=None,
                extra_attributes={},
                streamdetails=SimpleNamespace(
                    seek_position=0,
                    stream_metadata=None,
                    item_id=f"track-{item}",
                    provider="test",
                    media_type=MediaType.TRACK,
                ),
            )
            for item in range(1, 4)
        }
        self.queue = SimpleNamespace(
            queue_id="queue-1",
            flow_mode=False,
            extra_attributes={},
            current_item=None,
            repeat_mode=None,
            shuffle_enabled=False,
        )
        mass = player.mass = MagicMock()
        mass.create_task.side_effect = self._create_task
        mass.player_queues.get.return_value = self.queue
        mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: self.queue_items[
            item_id
        ]
        mass.player_queues.current_play_start.return_value = 0
        mass.get_providers.return_value = [SimpleNamespace(available=True, domain="smart_fades")]
        mass.streams.audio_analysis.get_audio_analysis = AsyncMock(
            return_value=SimpleNamespace(beats=[float(beat) for beat in range(600)], downbeats=[])
        )
        self.metadata_role.set_metadata.side_effect = self._record_metadata
        # the session tells the player this protocol is attached to
        session_player = cast("MagicMock", harness.session.player)
        session_player.on_flow_timeline_changed.side_effect = player.on_flow_timeline_changed

    @property
    def beat_anchor_us(self) -> int | None:
        """Return where the beats published last put position 0 of the item, on the server clock."""
        return self.player._last_beat_anchor_us

    def press(self, item: int) -> None:
        """Show an item of the queue from now on, as the queue does when it is pressed for."""
        self.shown = _media(item)
        self.queue.current_item = self.queue_items[f"item-{item}"]
        self.pressed_us = self.harness.clock.now_us()

    async def publish(self) -> None:
        """Publish the item shown, as the player does a second after the queue shows it."""
        await self.player.send_current_media_metadata()
        await self.settle()

    async def settle(self) -> None:
        """Wait until every publish that was started is done."""
        while pending := [task for task in self.tasks if not task.done()]:
            await asyncio.gather(*pending)

    def _create_task(self, coro: Any, *_args: object, **_kwargs: object) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    def _record_metadata(self, metadata: Any, *, timestamp_us: int | None = None) -> None:
        effective_us = self.harness.clock.now_us() if timestamp_us is None else timestamp_us
        self.progress_anchors.append(effective_us - metadata.track_progress * 1000)


async def _skip_published_before(
    harness: _SkipHarness, publisher: _PublishingPlayer, item: int
) -> None:
    """
    Skip to an item a second after it was pressed for, once the player published it.

    The queue takes another 0.2 s to load the item before it hands it to the player.
    """
    publisher.press(item)
    harness.clock.advance_us(1_000_000)
    await publisher.publish()
    harness.clock.advance_us(200_000)
    assert await harness.skip(_media(item))


@pytest.mark.parametrize("late", [False, True])
async def test_item_published_before_the_skip_is_published_again_from_where_it_starts(
    monkeypatch: pytest.MonkeyPatch, *, late: bool
) -> None:
    """
    An item published before its start was known gets its position and beats from that start.

    :param late: Whether the item's audio comes too late for the cut, so it starts at the end of
        the fade out.
    """
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    publisher = _PublishingPlayer(monkeypatch, harness)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = _record_clears(harness, monkeypatch)
        if late:
            harness.target_ready.clear()

        await _skip_published_before(harness, publisher, 2)
        start_us = _cut_us(cleared)
        if late:
            start_us += CROSSFADE_US
            await harness.until(lambda: session.item_start_us("item-2", 0) == start_us)
            harness.target_ready.set()
        await harness.until(lambda: session._opening_item is None)
        await publisher.settle()

        # what went out a second after the press counted from the press
        assert publisher.progress_anchors[0] == publisher.pressed_us
        assert publisher.progress_anchors[-1] == pytest.approx(start_us, abs=1_000)
        assert publisher.beat_anchor_us == start_us
        beats = publisher.visualizer_role.append_beat_schedule.call_args.args[0]
        assert beats[0].timestamp_us == start_us
    finally:
        await harness.close()


async def test_quick_next_published_before_its_skip_is_published_again_from_where_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Next soon after another one is published from the press, and again once the item starts.

    The queue shows its item at once and plays it when no further Next came for a second.
    """
    harness = _SkipHarness(monkeypatch)
    publisher = _PublishingPlayer(monkeypatch, harness)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = _record_clears(harness, monkeypatch)
        await _skip_published_before(harness, publisher, 2)
        await harness.commit(20)
        await publisher.settle()

        await _skip_published_before(harness, publisher, 3)
        await harness.commit(20)
        await publisher.settle()

        start_us = cleared.await_args_list[1].args[0]
        # what went out a second after the press counted from the press
        assert publisher.pressed_us in publisher.progress_anchors
        assert publisher.progress_anchors[-1] == pytest.approx(start_us, abs=1_000)
        assert publisher.beat_anchor_us == start_us
    finally:
        await harness.close()


async def test_skip_back_to_an_item_that_played_is_published_from_where_it_starts_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Previous back to an item that played before counts its position and beats anew."""
    harness = _SkipHarness(monkeypatch)
    publisher = _PublishingPlayer(monkeypatch, harness)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = _record_clears(harness, monkeypatch)
        await _skip_published_before(harness, publisher, 2)
        await harness.commit(20)
        await publisher.settle()

        await _skip_published_before(harness, publisher, 1)
        await harness.commit(20)
        await publisher.settle()

        start_us = cleared.await_args_list[1].args[0]
        assert publisher.progress_anchors[-1] == pytest.approx(start_us, abs=1_000)
        assert publisher.beat_anchor_us == start_us
        beats = publisher.visualizer_role.append_beat_schedule.call_args.args[0]
        assert beats[0].timestamp_us == start_us
    finally:
        await harness.close()


async def test_skip_during_the_crossfade_is_left_to_a_new_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second skip while the first one is cut or fades out is not crossfaded."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        harness.target_ready.clear()
        # the new item counts as late only long after the test
        monkeypatch.setattr(playback, "_SKIP_COMMIT_SLACK_US", -60_000_000)
        skipping = asyncio.create_task(session.skip_to(_media(2)))
        await harness.settle()
        # the cut waits for the audio queued for commit
        assert session._skip is not None
        assert not await asyncio.wait_for(session.skip_to(_media(3)), 1)

        await harness.until(skipping.done)
        assert skipping.result()
        # the new item has no audio yet, so its fade out is still to be queued
        assert isinstance(session._announcement, SkipCrossfade)
        assert not await asyncio.wait_for(session.skip_to(_media(3)), 1)
    finally:
        await harness.close()


async def test_skip_after_a_crossfade_crossfades_out_of_the_item_skipped_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Next a second after another one crossfades again, out of the item it skipped to."""
    harness = _SkipHarness(monkeypatch)
    try:
        await harness.start()
        await harness.commit(50)
        cleared = _record_clears(harness, monkeypatch)
        assert await harness.skip(_media(2))
        await harness.commit(20)
        # the queue plays a Next soon after another one when no further one came for a second
        harness.clock.advance_us(1_000_000)

        assert await harness.skip(_media(3))
        await harness.commit(30)

        first_cut_us, second_cut_us = (args.args[0] for args in cleared.await_args_list)
        assert second_cut_us > first_cut_us + CROSSFADE_US
        played = _frame(second_cut_us - first_cut_us)
        # the audio that played is no longer kept, once the clock moved on
        heard_first_us, heard = harness.timeline()
        second = _frame(second_cut_us - heard_first_us)
        # item 2 plays in full up to the second cut
        np.testing.assert_array_equal(
            heard[second - SLICE_FRAMES : second],
            _item_audio(2, played - SLICE_FRAMES, SLICE_FRAMES),
        )
        np.testing.assert_allclose(
            heard[second : second + CROSSFADE_FRAMES],
            _crossfaded(
                _item_audio(2, played, CROSSFADE_FRAMES), _item_audio(3, 0, CROSSFADE_FRAMES)
            ),
            atol=1e-6,
        )
        np.testing.assert_array_equal(
            heard[second + CROSSFADE_FRAMES :],
            _item_audio(3, CROSSFADE_FRAMES, len(heard) - second - CROSSFADE_FRAMES),
        )
    finally:
        await harness.close()


async def test_skip_the_players_take_no_cut_for_is_left_to_a_new_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skip whose cut the stream refuses ends the crossfade, so the caller cuts the audio."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        monkeypatch.setattr(harness.push_stream, "clear_from", AsyncMock(return_value=False))

        async def skip_to_and_look() -> tuple[bool, object]:
            skipped = await session.skip_to(_media(2))
            # what the caller finds when it goes on to cut the audio
            return skipped, session._announcement

        skipping = asyncio.create_task(skip_to_and_look())
        await harness.settle()
        crossfade = session._announcement
        assert isinstance(crossfade, SkipCrossfade)

        await harness.until(skipping.done)

        assert skipping.result() == (False, None)
        assert crossfade.cancelled
        assert session._skip is None
    finally:
        await harness.close()


async def test_skip_that_a_new_playback_takes_over_is_turned_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop or another play while the skip is cut ends the skip, without playing its item."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        skipping = asyncio.create_task(session.skip_to(_media(2)))
        await harness.settle()
        # the cut waits for the audio queued for commit
        assert isinstance(session._announcement, SkipCrossfade)

        await asyncio.wait_for(session.cancel("new media requested", keep_stream=True), 1)

        assert not await asyncio.wait_for(skipping, 1)
        assert session._skip is None
        assert session.playback_task is None
    finally:
        await harness.close()


async def test_session_that_plays_nothing_skips_nowhere() -> None:
    """Without a running playback there is no audio to crossfade out of."""
    session = playback.SendspinPlaybackSession(MagicMock())

    assert not await asyncio.wait_for(session.skip_to(_media(2)), 1)
    assert session._announcement is None


def _player_client(
    *, lead_us: int = 0, timed_clears: bool = True, old_wire: bool = False
) -> SimpleNamespace:
    """Return a client whose player is not a bridge."""
    role = SimpleNamespace(
        get_audio_requirements=object,
        supports_timestamped_clear=lambda: timed_clears,
        get_min_buffer_us=lambda: 0,
        get_required_lead_time_us=lambda: lead_us,
        get_output_delay_us=lambda: 0,
    )
    connection = SimpleNamespace(uses_pre_spec_177_wire=True) if old_wire else None
    return SimpleNamespace(active_roles=[role], connection=connection)


def _clients(*clients: SimpleNamespace) -> Callable[[SendspinPlaybackSession], None]:
    def setup(session: SendspinPlaybackSession) -> None:
        cast("MagicMock", session.player).api.group.clients = list(clients)

    return setup


def _continuous_stream(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).playback_method = PlaybackMethod.CONTINUOUS


def _live_item_playing(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session._is_live_source).side_effect = lambda media: (
        media.queue_item_id == "item-1"
    )


def _live_item_skipped_to(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session._is_live_source).side_effect = lambda media: (
        media.queue_item_id == "item-2"
    )


def _fade_into_the_item_pending(session: SendspinPlaybackSession) -> None:
    cast("MagicMock", session.player).mass.streams.audio.fade_pending.return_value = True


def _multichannel_session(session: SendspinPlaybackSession) -> None:
    # the item that plays is pulled in 5.1, the item skipped to in stereo
    session._pull_channels = 6
    for chunk in session._history:
        chunk.pull_channels = 6


def _multichannel_item(session: SendspinPlaybackSession) -> None:
    cast("Any", session)._item_pull = lambda _media: (6, None)


def _member_changes_format_far_ahead(session: SendspinPlaybackSession) -> None:
    # nothing before an item 4.5 s into the session audio can be sent again
    session._member_format_offset_us = 4_500_000


def _announcement_playing(session: SendspinPlaybackSession) -> None:
    assert session.mix_announcement(_overlay())


def _next_item_being_replaced(session: SendspinPlaybackSession) -> None:
    session._replacement = playback._ItemReplacement(
        _media(5), 4_000_000, asyncio.get_running_loop().create_future()
    )


@pytest.mark.parametrize(
    ("setup", "media"),
    [
        (_smooth_transitions_off, _media(2)),
        (_continuous_stream, _media(2)),
        (_clients(_bridge_client(timed_clears=True)), _media(2)),
        (_clients(_player_client(timed_clears=False)), _media(2)),
        (_clients(_player_client(old_wire=True)), _media(2)),
        # its audio is placed more than 2 s from now
        (_clients(_player_client(lead_us=2_500_000)), _media(2)),
        (_live_item_playing, _media(2)),
        (_live_item_skipped_to, _media(2)),
        (_fade_into_the_item_pending, _media(2)),
        (_multichannel_session, _media(2)),
        (_multichannel_item, _media(2)),
        (_member_changes_format_far_ahead, _media(2)),
        (_announcement_playing, _media(2)),
        (_next_item_being_replaced, _media(2)),
        # not an item of the queue the session plays
        (
            None,
            PlayerMedia(
                uri="track-2",
                media_type=MediaType.TRACK,
                source_id="queue-2",
                queue_item_id="item-2",
            ),
        ),
        (None, PlayerMedia(uri="track-2", media_type=MediaType.TRACK, source_id="queue-1")),
    ],
)
async def test_skip_that_does_not_crossfade_leaves_the_audio_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[SendspinPlaybackSession], None] | None,
    media: PlayerMedia,
) -> None:
    """A skip that is not crossfaded is left to a new playback, which cuts the audio."""
    harness = _SkipHarness(monkeypatch)
    session = harness.session
    try:
        await harness.start()
        await harness.commit(50)
        _, before = harness.timeline()
        cleared = _record_clears(harness, monkeypatch)
        if setup is not None:
            setup(session)
        announcement = session._announcement

        assert not await asyncio.wait_for(session.skip_to(media), 1)

        cleared.assert_not_awaited()
        assert session._announcement is announcement
        assert session._skip is None
        task = session.playback_task
        assert task is not None
        assert not task.done()
        _, after = harness.timeline()
        np.testing.assert_array_equal(after, before)
    finally:
        await harness.close()


# -- The player ----------------------------------------------------------------


async def test_player_that_crossfades_shows_the_new_item_at_once() -> None:
    """A skip the playback crossfades needs no new playback, and the player shows its item."""
    player, _create_task, _send_metadata, session = _player(
        media_before=_media(1), media_after=_media(2)
    )
    player._attr_current_media = _media(1)
    session.skip_to = AsyncMock(return_value=True)

    await _play_media(player, _media(2), synced_to=None)

    session.skip_to.assert_awaited_once_with(_media(2))
    session.cancel.assert_not_awaited()
    session.start.assert_not_awaited()
    assert player._attr_current_media == _media(2)
    player.update_state.assert_called_once()  # type: ignore[attr-defined]


async def test_skip_that_is_not_crossfaded_starts_a_new_playback() -> None:
    """A skip the running playback turns down cuts the audio and plays the item anew."""
    player, _create_task, _send_metadata, session = _player(
        media_before=_media(1), media_after=_media(2)
    )
    player._attr_current_media = _media(1)
    session.skip_to = AsyncMock(return_value=False)

    await _play_media(player, _media(2), synced_to=None)

    session.cancel.assert_awaited_once_with("new media requested", keep_stream=True)
    session.start.assert_awaited_once_with(_media(2))


async def test_skip_replaced_while_it_was_tried_leaves_the_audio_to_its_successor() -> None:
    """A stop or another play during the skip is what plays on, not the item of the skip."""
    player, _create_task, _send_metadata, session = _player(
        media_before=_media(1), media_after=_media(3)
    )
    player._attr_current_media = _media(1)

    async def replaced_meanwhile(_media: PlayerMedia) -> bool:
        player._play_generation += 1
        return False

    session.skip_to = AsyncMock(side_effect=replaced_meanwhile)

    await _play_media(player, _media(2), synced_to=None)

    session.cancel.assert_not_awaited()
    session.start.assert_not_awaited()


@pytest.mark.parametrize(
    "before",
    [
        # a seek, or a previous that starts the item over
        _media(2),
        PlayerMedia(
            uri="track-1", media_type=MediaType.TRACK, source_id="queue-2", queue_item_id="item-1"
        ),
        PlayerMedia(uri="radio", media_type=MediaType.RADIO),
        None,
    ],
)
async def test_only_a_skip_to_another_item_of_the_queue_is_offered_to_the_playback(
    before: PlayerMedia | None,
) -> None:
    """
    The player cuts the audio for anything but another item of the queue it plays.

    :param before: What the player plays when the item comes.
    """
    player, _create_task, _send_metadata, session = _player(
        media_before=before, media_after=_media(2)
    )
    player._attr_current_media = before
    session.skip_to = AsyncMock(return_value=True)

    await _play_media(player, _media(2), synced_to=None)

    session.skip_to.assert_not_awaited()
    session.cancel.assert_awaited_once_with("new media requested", keep_stream=True)
    session.start.assert_awaited_once_with(_media(2))
