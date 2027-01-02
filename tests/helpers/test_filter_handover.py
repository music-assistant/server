"""Tests for handing a filtered PCM stream over to another filter chain while it plays."""

from __future__ import annotations

import asyncio
import itertools
from contextlib import suppress
from typing import TYPE_CHECKING, Literal
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.helpers import filter_handover
from music_assistant.helpers.dsp import VirtualBass, virtual_bass_params
from music_assistant.helpers.filter_handover import (
    HANDOVER_CROSSFADE_SECONDS,
    FilterHandover,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.helpers.dsp import ComplexFilter

RATE = 48000
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=2
)
CHUNK_FRAMES = 4800


def _tone(seconds: float, rate: int = RATE) -> np.ndarray:
    """Return a stereo 440 Hz tone at half scale."""
    t = np.arange(int(seconds * rate)) / rate
    mono = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    return np.column_stack([mono, mono])


def _produces_audio(process: filter_handover._FilterProcess | None) -> bool:
    """Return whether a filter process runs and has put audio out."""
    return process is not None and process.produced_audio


async def _read_all(handover: FilterHandover, into: bytearray) -> None:
    while data := await handover.read(65536):
        into.extend(data)


@pytest.mark.parametrize("rate", [48000, 44100])
async def test_handover_keeps_every_frame_and_lands_at_one_frame(rate: int) -> None:
    """The output is as long as the input, the old chain up to one frame, the new one after the fade."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=rate, bit_depth=32, channels=2
    )
    chunk_frames = rate // 10
    tone = _tone(30, rate)
    handover = FilterHandover(pcm_format, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    change: asyncio.Task[int | None] | None = None
    written, landed = 0, None
    # the input goes on until 10 chunks after the new chain landed, however slow it starts
    while landed is None or written < landed + 10 * chunk_frames:
        assert written < len(tone)
        if written == 10 * chunk_frames:
            change = asyncio.create_task(handover.hand_over(["volume=0.25"]))
        await handover.write(tone[written : written + chunk_frames].tobytes())
        written += chunk_frames
        await asyncio.sleep(0.01)
        if landed is None and handover._playing_chain == ["volume=0.25"]:
            landed = written
    assert change is not None
    reported = await change
    # the chain that plays by now tells the same frame when asked for again
    assert await handover.hand_over(["volume=0.25"]) == reported
    await handover.write_eof()
    await reader
    await handover.close()

    audio = tone[:written]
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    assert result.shape == audio.shape
    lands = int(np.argmax(np.abs(result[:, 0] - 0.5 * audio[:, 0]) > 1e-6))
    # where the tone crosses zero, the first frames of the fade stay within the tolerance
    assert reported is not None
    assert reported <= lands <= reported + 2
    # the fade lasts as long at every sample rate, 960 frames at 48 kHz and 882 at 44.1 kHz
    crossfade_frames = round(HANDOVER_CROSSFADE_SECONDS * rate)
    assert 0 < lands < len(audio) - crossfade_frames
    np.testing.assert_allclose(result[:lands], 0.5 * audio[:lands], atol=1e-6)
    after = lands + crossfade_frames
    np.testing.assert_allclose(result[after:], 0.25 * audio[after:], atol=1e-6)
    assert not np.allclose(result[after - 8 : after], 0.25 * audio[after - 8 : after], atol=1e-6)
    # no step larger than the tone's own, where a hard cut jumps by up to an eighth of full scale
    assert np.max(np.abs(np.diff(result[:, 0]))) <= np.max(np.abs(np.diff(audio[:, 0]))) * 0.5


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, VirtualBass(120.0)),
        (VirtualBass(120.0), None),
        (VirtualBass(120.0), VirtualBass(80.0)),
    ],
    ids=["on", "off", "cutoff"],
)
async def test_a_virtual_bass_change_leaves_no_delay_behind(
    before: VirtualBass | None, after: VirtualBass | None
) -> None:
    """From the frame it lands at on, a changed chain plays what it plays on its own."""
    t = np.arange(4 * RATE) / RATE
    # a bass note that swells, so that audio at a wrong time shows as a wrong level too
    mono = 0.3 * np.sin(2 * np.pi * 55 * t) * np.sin(2 * np.pi * 0.7 * t)
    mono += 0.1 * np.sin(2 * np.pi * 440 * t)
    audio = np.column_stack([mono, mono]).astype(np.float32)
    old, new = (virtual_bass_params(vb, RATE, 2) if vb else [] for vb in (before, after))

    async def _chunks() -> AsyncGenerator[bytes]:
        for start in range(0, len(audio), CHUNK_FRAMES):
            yield audio[start : start + CHUNK_FRAMES].tobytes()

    async def _alone(chain: list[str | ComplexFilter]) -> np.ndarray:
        alone = FilterHandover(PCM_FORMAT, chain)
        await alone.start()
        played = b"".join([data async for data in alone.iter_stream(_chunks())])
        return np.frombuffer(played, np.float32).reshape(-1, 2)

    handover = FilterHandover(PCM_FORMAT, old)
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    change: asyncio.Task[int | None] | None = None
    async for chunk in _chunks():
        await handover.write(chunk)
        if handover._in_frames == 2 * RATE:
            change = asyncio.create_task(handover.hand_over(new))
        if change is not None and not change.done():
            await asyncio.wait([change], timeout=0.05)
    assert change is not None
    landed = await change
    await handover.write_eof()
    await reader
    await handover.close()

    result = np.frombuffer(bytes(output), np.float32).reshape(-1, 2)
    assert landed is not None
    assert result.shape == audio.shape
    faded = landed + round(HANDOVER_CROSSFADE_SECONDS * RATE)
    np.testing.assert_allclose(result[:landed], (await _alone(old))[:landed], atol=1e-4)
    np.testing.assert_allclose(result[faded:], (await _alone(new))[faded:], atol=1e-4)


async def test_handover_closes_the_old_process_while_the_stream_plays() -> None:
    """Once the new chain plays, the old filter process is gone, not kept until the stream ends."""
    audio = _tone(6)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    old = handover._active.ffmpeg
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    await handover.write(audio[:CHUNK_FRAMES].tobytes())
    change = asyncio.create_task(handover.hand_over(["volume=0.25"]))
    starts = itertools.cycle(range(0, len(audio), CHUNK_FRAMES))
    async with asyncio.timeout(10):
        while old.returncode is None:
            start = next(starts)
            await handover.write(audio[start : start + CHUNK_FRAMES].tobytes())
            await asyncio.sleep(0.01)
    await change
    await handover.write_eof()
    await reader
    await handover.close()

    assert old.returncode is not None


async def test_chain_that_cannot_run_leaves_the_old_one_playing() -> None:
    """A new chain that stops without audio raises, and the stream plays on."""
    audio = _tone(2)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    half = len(audio) // 2

    await handover.write(audio[:half].tobytes())
    with pytest.raises(AudioError):
        await handover.hand_over(["no_such_filter"])
    await handover.write(audio[half:].tobytes())
    await handover.write_eof()
    await reader
    await handover.close()

    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result, 0.5 * audio, atol=1e-6)


async def test_chain_that_dies_at_start_fails_also_when_a_read_drops_it_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new chain that a read drops for having ended before the handover sees it still fails."""

    class _ProducedAfterTheRead(asyncio.Event):
        def __init__(self, process: filter_handover._FilterProcess) -> None:
            super().__init__()
            self._process = process

        async def wait(self) -> Literal[True]:
            await super().wait()
            while not self._process.retired:
                await asyncio.sleep(0.01)
            return True

    read_ahead = filter_handover._FilterProcess.read_ahead

    def _read_ahead(process: filter_handover._FilterProcess) -> None:
        # the handover only sees that the new chain ended once a read has dropped it
        produced = _ProducedAfterTheRead(process)
        if process.produced.is_set():
            produced.set()
        process.produced = produced
        read_ahead(process)

    monkeypatch.setattr(filter_handover._FilterProcess, "read_ahead", _read_ahead)
    audio = _tone(4)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    await handover.write(audio[:CHUNK_FRAMES].tobytes())
    change = asyncio.create_task(handover.hand_over(["no_such_filter"]))
    written = CHUNK_FRAMES
    async with asyncio.timeout(10):
        while not change.done():
            assert written < len(audio)
            await handover.write(audio[written : written + CHUNK_FRAMES].tobytes())
            written += CHUNK_FRAMES
            await asyncio.sleep(0.01)
    await handover.write(audio[written:].tobytes())
    await handover.write_eof()
    await reader
    await handover.close()

    assert isinstance(change.exception(), AudioError)
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result, 0.5 * audio, atol=1e-6)


async def test_filter_process_that_dies_ends_the_stream_with_an_error() -> None:
    """A stream whose filter process dies fails at once instead of waiting forever."""
    audio = _tone(1)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])

    async def _endless() -> AsyncGenerator[bytes]:
        while True:
            yield audio[:CHUNK_FRAMES].tobytes()
            await asyncio.sleep(0.01)

    async def _play_and_kill() -> None:
        async for _ in handover.iter_stream(_endless()):
            handover._active.ffmpeg.proc.kill()  # type: ignore[union-attr]

    await handover.start()
    async with asyncio.timeout(10):
        with pytest.raises(AudioError):
            await _play_and_kill()


async def test_writes_after_the_filter_process_died_keep_no_input() -> None:
    """Input written after the filter process died is refused, and none of it is kept."""
    chunk = _tone(1)[:CHUNK_FRAMES].tobytes()
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(chunk)
    handover._active.ffmpeg.proc.kill()  # type: ignore[union-attr]
    async with asyncio.timeout(10):
        while not handover._active.input_closed:
            with suppress(AudioError):
                await handover.write(chunk)
            await asyncio.sleep(0.01)
    kept = sum(len(pcm) for pcm in handover._history)

    for _ in range(100):
        with pytest.raises(AudioError):
            await handover.write(chunk)

    assert sum(len(pcm) for pcm in handover._history) == kept
    assert handover._active._queue.qsize() <= 1
    await handover.close()


async def test_cancelled_reads_lose_no_output() -> None:
    """A cancelled read keeps every frame for the read of an exact size that follows it."""
    tone = _tone(30)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    exact_sizes: list[int] = []

    async def _read_impatiently() -> None:
        while True:
            try:
                data = await asyncio.wait_for(handover.read(4096), 0.001)
            except TimeoutError:
                data = await handover.readexactly(4096)
                exact_sizes.append(len(data))
            if not data:
                return
            output.extend(data)

    reader = asyncio.create_task(_read_impatiently())
    change: asyncio.Task[int | None] | None = None
    written, landed = 0, None
    # the input goes on until 10 chunks after the new chain landed, however slow it starts
    while landed is None or written < landed + 10 * CHUNK_FRAMES:
        assert written < len(tone)
        if written == 10 * CHUNK_FRAMES:
            change = asyncio.create_task(handover.hand_over(["volume=0.25"]))
        await handover.write(tone[written : written + CHUNK_FRAMES].tobytes())
        written += CHUNK_FRAMES
        await asyncio.sleep(0.01)
        if landed is None and handover._playing_chain == ["volume=0.25"]:
            landed = written
    assert change is not None
    await change
    await handover.write_eof()
    await reader
    await handover.close()

    audio = tone[:written]
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    # every read that was cancelled is followed by an exact one, short only at the end
    assert len(exact_sizes) > 1
    assert min(exact_sizes[:-1]) >= 4096
    assert result.shape == audio.shape
    lands = int(np.argmax(np.abs(result[:, 0] - 0.5 * audio[:, 0]) > 1e-6))
    np.testing.assert_allclose(result[:lands], 0.5 * audio[:lands], atol=1e-6)
    after = lands + round(HANDOVER_CROSSFADE_SECONDS * RATE)
    np.testing.assert_allclose(result[after:], 0.25 * audio[after:], atol=1e-6)


async def test_changes_waiting_on_a_handover_start_only_the_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changes made while a handover runs collapse, the ones in between start no process."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_LAND_WAIT_SECONDS", 10.0)
    tone = _tone(30)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    started: list[list[str]] = []
    new_process = handover._process

    def _record(filter_params: list[str]) -> filter_handover._FilterProcess:
        started.append(list(filter_params))
        return new_process(filter_params)

    monkeypatch.setattr(handover, "_process", _record)
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    changes: list[asyncio.Task[int | None]] = []
    written, landed = 0, None
    # the input goes on until 10 chunks after the newest chain landed, however slow it starts
    while landed is None or written < landed + 10 * CHUNK_FRAMES:
        assert written < len(tone)
        if written == 10 * CHUNK_FRAMES:
            changes = [
                asyncio.create_task(handover.hand_over([f"volume={volume}"]))
                for volume in (0.4, 0.3, 0.25)
            ]
        await handover.write(tone[written : written + CHUNK_FRAMES].tobytes())
        written += CHUNK_FRAMES
        await asyncio.sleep(0.01)
        if landed is None and handover._playing_chain == ["volume=0.25"]:
            landed = written
    await asyncio.gather(*changes)
    await handover.write_eof()
    await reader
    await handover.close()

    audio = tone[:written]
    assert started == [["volume=0.4"], ["volume=0.25"]]
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result[-RATE:], 0.25 * audio[-RATE:], atol=1e-6)
    assert np.any(
        np.isclose(result[:, 0], 0.4 * audio[:, 0], atol=1e-7) & (np.abs(audio[:, 0]) > 0.1)
    )


async def test_handover_to_the_chain_that_plays_starts_no_process() -> None:
    """Asking for the chain that already plays keeps it, without a new filter process."""
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(_tone(1).tobytes())

    await handover.hand_over(("volume=0.5",))
    upcoming = handover._next
    await handover.close()

    assert upcoming is None


async def test_a_cancelled_close_still_stops_the_filter_process() -> None:
    """A close whose caller is cancelled leaves no filter process running."""
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    ffmpeg = handover._active.ffmpeg
    closer = asyncio.create_task(handover.close())
    await asyncio.sleep(0)

    closer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer
    async with asyncio.timeout(10):
        while handover._closing:
            await asyncio.sleep(0.01)

    assert ffmpeg.returncode is not None


async def test_a_failed_filter_process_raises_instead_of_padding_silence() -> None:
    """A stream whose filter process failed ends with an error, not with silence of its length."""
    handover = FilterHandover(PCM_FORMAT, ["no_such_filter"])

    async def _short() -> AsyncGenerator[bytes]:
        yield _tone(0.1).tobytes()

    async def _play(into: bytearray) -> None:
        async for chunk in handover.iter_stream(_short()):
            into.extend(chunk)

    await handover.start()
    output = bytearray()
    async with asyncio.timeout(10):
        with pytest.raises(AudioError):
            await _play(output)

    assert not output


async def test_chain_that_stays_behind_fails_and_leaves_the_old_one_playing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new chain that puts audio out but holds it back too long to land fails the handover."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_LAND_TIMEOUT_SECONDS", 1.5)
    tone = _tone(60)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    await handover.write(tone[:CHUNK_FRAMES].tobytes())
    written = CHUNK_FRAMES
    # the new chain puts its output out in blocks of 16 seconds, so none follows its first in time
    change = asyncio.create_task(handover.hand_over([f"asetnsamples=n={16 * RATE}:p=0"]))
    while not change.done():
        assert written < len(tone)
        await handover.write(tone[written : written + CHUNK_FRAMES].tobytes())
        written += CHUNK_FRAMES
        await asyncio.sleep(0.01)
    upcoming = handover._next
    await handover.write_eof()
    await reader
    await handover.close()

    assert isinstance(change.exception(), AudioError)
    assert upcoming is None
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result, 0.5 * tone[:written], atol=1e-6)


async def test_chain_with_more_latency_lands_on_input_at_playback_pace() -> None:
    """A new chain that holds audio back lands also when no audio is buffered ahead of it."""
    # each limiter holds 80 ms back to look ahead, and passes audio below full scale as it is
    limiter = "alimiter=limit=1:level=false:attack=80:latency=true"
    tone = _tone(30)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    loop = asyncio.get_running_loop()
    start = loop.time()
    change: asyncio.Task[int | None] | None = None
    written = 0
    while change is None or not change.done():
        # the audio comes in chunks of a second, as a radio stream does
        due = int(loop.time() - start + 1) * RATE
        assert due < len(tone)
        await handover.write(tone[written:due].tobytes())
        written = due
        if change is None and written >= 2 * RATE:
            change = asyncio.create_task(handover.hand_over(["volume=0.25", limiter, limiter]))
        await asyncio.sleep(0.01)
    await handover.write(tone[written : written + RATE].tobytes())
    written += RATE
    await handover.write_eof()
    await reader
    await handover.close()

    assert change.exception() is None
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    assert len(result) == written
    np.testing.assert_allclose(result[-RATE:], 0.25 * tone[written - RATE : written], atol=1e-4)


async def test_handover_before_any_input_plays_the_new_chain_from_the_first_frame() -> None:
    """A chain handed over to before audio was written plays all of it, with no crossfade."""
    audio = _tone(1)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    await asyncio.sleep(0)

    await handover.hand_over(["volume=0.25"])
    await handover.write(audio.tobytes())
    await handover.write_eof()
    await reader
    await handover.close()

    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result, 0.25 * audio, atol=1e-6)


async def test_handover_returns_at_once_when_the_input_ends_while_its_chain_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handover whose chain can no longer land does not wait for that chain's first output."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_START_TIMEOUT_SECONDS", 60.0)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    output = bytearray()
    reader = asyncio.create_task(_read_all(handover, output))
    await handover.write(_tone(0.1).tobytes())
    # the new chain puts nothing out before it was given a minute of audio
    change = asyncio.create_task(handover.hand_over([f"asetnsamples=n={60 * RATE}:p=0"]))
    async with asyncio.timeout(10):
        while handover._next is None:
            await asyncio.sleep(0.01)

    await handover.write_eof()
    async with asyncio.timeout(10):
        await change

    await reader
    await handover.close()


async def test_handover_while_nothing_reads_lands_at_the_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handover made while the output is not read soon returns, and lands once it is read."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_LAND_TIMEOUT_SECONDS", 60.0)
    audio = _tone(4)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()

    resume = asyncio.Event()

    async def _write_all() -> None:
        for start in range(0, len(audio), CHUNK_FRAMES):
            # hold the rest of the input until the handover, which starts no chain once it ended
            if start == 2 * RATE:
                await resume.wait()
            await handover.write(audio[start : start + CHUNK_FRAMES].tobytes())
        await handover.write_eof()

    writer = asyncio.create_task(_write_all())
    output = bytearray()
    while len(output) < RATE * 8:
        output.extend(await handover.read(65536))

    async with asyncio.timeout(10):
        reported = await handover.hand_over(["volume=0.25"])
    assert reported == len(output) // 8
    pending = handover._next
    resume.set()
    await _read_all(handover, output)
    await writer
    await handover.close()

    assert pending is not None
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    assert result.shape == audio.shape
    np.testing.assert_allclose(result[-RATE:], 0.25 * audio[-RATE:], atol=1e-6)


async def test_chain_that_puts_nothing_out_in_time_fails_the_handover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new chain that runs but gives no audio within its start time fails, read or not."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_START_TIMEOUT_SECONDS", 0.3)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(_tone(0.1).tobytes())

    # the new chain puts nothing out before it was given a minute of audio
    with pytest.raises(AudioError):
        await handover.hand_over([f"asetnsamples=n={60 * RATE}:p=0"])
    upcoming = handover._next
    await handover.close()

    assert upcoming is None


async def test_chain_left_pending_that_stays_behind_is_dropped_once_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain left to land at the next read gets its time from then on, then the old one stays."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_LAND_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(filter_handover, "_HANDOVER_HOLD_SECONDS", 0.05)
    # ten limiters hold 0.8 s back to look ahead, more than is written ahead of the reads below
    limiters = ["alimiter=limit=1:level=false:attack=80:latency=true"] * 10
    tone = _tone(60)
    logger = MagicMock()
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"], logger)
    await handover.start()
    written = 0
    playing = asyncio.Event()
    playing.set()

    async def _write() -> None:
        nonlocal written
        while written < len(tone):
            await playing.wait()
            await handover.write(tone[written : written + CHUNK_FRAMES].tobytes())
            written += CHUNK_FRAMES
            await asyncio.sleep(0.01)

    writer = asyncio.create_task(_write())
    output = bytearray()
    while len(output) < 2 * RATE * 8:
        output.extend(await handover.read(65536))
    playing.clear()
    await handover.hand_over(["volume=0.25", *limiters])
    left_pending = handover._next is not None

    playing.set()
    reader = asyncio.create_task(_read_all(handover, output))
    async with asyncio.timeout(10):
        while handover._next is not None:
            await asyncio.sleep(0.01)
    dropped_while_playing = not handover._input_ended
    writer.cancel()
    await asyncio.gather(writer, return_exceptions=True)
    await handover.write_eof()
    await reader
    await handover.close()

    assert left_pending
    assert dropped_while_playing
    logger.warning.assert_called_once()
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    np.testing.assert_allclose(result, 0.5 * tone[: len(result)], atol=1e-6)


async def test_chain_left_pending_gets_the_hold_again_once_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain that the hold did not get to land before a pause lands with a hold after it."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_HOLD_SECONDS", 1.0)
    monkeypatch.setattr(filter_handover, "_HANDOVER_IDLE_SECONDS", 0.3)
    # eight limiters hold 0.64 s back to look ahead, more than is unread when the reads pause
    limiters = ["alimiter=limit=1:level=false:attack=80:latency=true"] * 8
    tone = _tone(30)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(tone[:RATE].tobytes())
    written = RATE
    output = bytearray()
    while len(output) < RATE // 2 * 8:
        output.extend(await handover.read(65536))
    change = asyncio.create_task(handover.hand_over(["volume=0.25", *limiters]))
    async with asyncio.timeout(10):
        while not _produces_audio(handover._next):
            await asyncio.sleep(0.01)
    # this read holds the output back in vain, as no more audio is written
    output.extend(await handover.read(65536))
    await change
    left_pending = handover._next is not None

    reader = asyncio.create_task(_read_all(handover, output))
    loop = asyncio.get_running_loop()
    start = loop.time()
    async with asyncio.timeout(10):
        while handover._next is not None:
            due = RATE + int((loop.time() - start) * RATE)
            await handover.write(tone[written:due].tobytes())
            written = due
            await asyncio.sleep(0.01)
    await handover.write(tone[written : written + RATE].tobytes())
    written += RATE
    await handover.write_eof()
    await reader
    await handover.close()

    assert left_pending
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    assert len(result) == written
    np.testing.assert_allclose(result[-RATE:], 0.25 * tone[written - RATE : written], atol=1e-4)


async def test_a_newer_handover_ends_the_wait_of_the_one_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that waits for an earlier chain to land returns at once when a newer one arrives."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_LAND_WAIT_SECONDS", 60.0)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(_tone(0.1).tobytes())
    first = asyncio.create_task(handover.hand_over(["volume=0.4"]))
    async with asyncio.timeout(10):
        while not _produces_audio(handover._next):
            await asyncio.sleep(0.01)
    # nothing reads the output, so the first chain does not land and the second call waits
    second = asyncio.create_task(handover.hand_over(["volume=0.3"]))
    await asyncio.sleep(0.1)

    third = asyncio.create_task(handover.hand_over(["volume=0.25"]))
    async with asyncio.timeout(10):
        await second

    await handover.close()
    await asyncio.gather(first, third)


async def test_chain_that_dies_after_it_put_audio_out_does_not_take_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new chain that ended before the input did fails the handover, the old one plays on."""
    monkeypatch.setattr(filter_handover, "_HANDOVER_IDLE_SECONDS", 30.0)
    audio = _tone(4)
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"], MagicMock())
    await handover.start()

    resume = asyncio.Event()

    async def _write_all() -> None:
        for start in range(0, len(audio), CHUNK_FRAMES):
            # hold the rest of the input until the handover, which starts no chain once it ended
            if start == 2 * RATE:
                await resume.wait()
            await handover.write(audio[start : start + CHUNK_FRAMES].tobytes())
        await handover.write_eof()

    writer = asyncio.create_task(_write_all())
    output = bytearray()
    while len(output) < RATE * 8:
        output.extend(await handover.read(65536))
    change = asyncio.create_task(handover.hand_over(["volume=0.25"]))
    async with asyncio.timeout(10):
        while not _produces_audio(handover._next):
            await asyncio.sleep(0.01)
        upcoming = handover._next
        assert upcoming is not None
        upcoming.ffmpeg.proc.kill()  # type: ignore[union-attr]
        while not upcoming.eof:
            await asyncio.sleep(0.01)
    resume.set()

    async with asyncio.timeout(10):
        await _read_all(handover, output)
        await asyncio.gather(writer, change, return_exceptions=True)
    await handover.close()

    assert isinstance(change.exception(), AudioError)
    result = np.frombuffer(bytes(output), dtype=np.float32).reshape(-1, 2)
    assert result.shape == audio.shape
    np.testing.assert_allclose(result, 0.5 * audio, atol=1e-6)


async def test_a_cancelled_handover_that_others_gave_way_to_still_starts_its_chain() -> None:
    """The newest change is not lost when its caller is cancelled after an older call gave way."""
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(_tone(0.1).tobytes())
    first = asyncio.create_task(handover.hand_over(["volume=0.4"]))
    async with asyncio.timeout(10):
        while not _produces_audio(handover._next):
            await asyncio.sleep(0.01)
    # nothing reads the output, so the first chain does not land and the second call waits
    second = asyncio.create_task(handover.hand_over(["volume=0.3"]))
    await asyncio.sleep(0.05)
    third = asyncio.create_task(handover.hand_over(["volume=0.25"]))
    await asyncio.sleep(0)

    third.cancel()
    await asyncio.gather(third, return_exceptions=True)
    await asyncio.gather(first, second)
    newest_started = False
    with suppress(TimeoutError):
        async with asyncio.timeout(5):
            while not newest_started:
                await asyncio.sleep(0.01)
                newest_started = list(handover._next_chain) == ["volume=0.25"]
    await handover.close()

    assert third.cancelled()
    assert newest_started


async def test_chain_whose_process_cannot_start_fails_the_handover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new chain whose process the system cannot start fails with AudioError, as promised."""
    handover = FilterHandover(PCM_FORMAT, ["volume=0.5"])
    await handover.start()
    await handover.write(_tone(1)[:CHUNK_FRAMES].tobytes())

    async def _cannot_start(_process: filter_handover._FilterProcess) -> None:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(filter_handover._FilterProcess, "start", _cannot_start)
    try:
        with pytest.raises(AudioError):
            await handover.hand_over(["volume=0.25"])
    finally:
        await handover.close()
