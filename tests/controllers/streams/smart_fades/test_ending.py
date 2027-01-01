"""Tests for the ending fade: where it hands over, and how the mixer plays it in radio style."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode
from music_assistant_models.media_items import AudioFormat

import music_assistant.controllers.streams.smart_fades.mixer as mixer_module
from music_assistant.controllers.streams.audio import applied_crossfade_mode
from music_assistant.controllers.streams.smart_fades.ending import (
    MIN_OVERLAP_SECONDS,
    EndingFade,
    find_ending,
    leading_silence,
)
from music_assistant.controllers.streams.smart_fades.fades import (
    FittedCrossFade,
    SmartCrossFade,
    SmartFade,
    SmartFadeNotApplicable,
    StandardCrossFade,
    VoiceOverFade,
)
from music_assistant.controllers.streams.smart_fades.filters import MIX_CEILING_DB
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.smart_fades.level_rig import (
    MUSIC,
    PCM,
    SAMPLE_RATE,
    SILENT,
    TRACK_SECONDS,
    USUAL,
    Part,
    build_fade,
    fades_mixer,
    filled_buffer,
    pcm_format_of,
    peak,
    tone,
    track_details,
)

HARD_STOP: tuple[Part, ...] = ((20, MUSIC, MUSIC), (3, SILENT, SILENT))
# loses 4 dB per second, so it has dropped 2.25 seconds after its start and is gone after 6.25
RECORDED_FADE_OUT: tuple[Part, ...] = ((10, MUSIC, MUSIC), (12, MUSIC, MUSIC - 48))
LONG_QUIET_OUTRO: tuple[Part, ...] = (
    (6, MUSIC, MUSIC),
    (24, USUAL - 18, USUAL - 18),
    (2, SILENT, SILENT),
)


def _analysis_with_vocals(
    tail_seconds: float, *sung: tuple[float, float], silent_from: float | None = None
) -> AudioAnalysisData:
    """Return an analysis without beats, of a track that is sung at the given seconds of its tail."""
    bins = 1800
    offset = TRACK_SECONDS - tail_seconds
    scale = bins / TRACK_SECONDS
    vocal_activity = np.full(bins, 0.05)
    for first, last in sung:
        vocal_activity[int((offset + first) * scale) : int((offset + last) * scale)] = 0.9
    rms_energy = np.full(bins, 0.5)
    if silent_from is not None:
        rms_energy[int((offset + silent_from) * scale) :] = 0.0
    return AudioAnalysisData(
        duration=TRACK_SECONDS,
        rms_energy=rms_energy.tolist(),
        vocal_activity=vocal_activity.tolist(),
    )


@pytest.mark.parametrize("content_type", [ContentType.PCM_F32LE, ContentType.PCM_S16LE])
def test_hard_stop_hands_over_at_once(content_type: ContentType) -> None:
    """A track that stops dead gives up no more than the overlap that prevents a click."""
    pcm_format = AudioFormat(
        content_type=content_type,
        sample_rate=SAMPLE_RATE,
        bit_depth=32 if content_type == ContentType.PCM_F32LE else 16,
        channels=2,
    )
    start, end = find_ending(tone(*HARD_STOP, pcm_format=pcm_format), pcm_format, USUAL)
    assert end == pytest.approx(20, abs=0.06)
    assert end - start == pytest.approx(MIN_OVERLAP_SECONDS)


def test_recorded_fade_out_hands_over_where_it_drops() -> None:
    """A fade-out plays by itself until it has dropped, and then under the next track."""
    start, end = find_ending(tone(*RECORDED_FADE_OUT), PCM, USUAL)
    assert start == pytest.approx(12.25, abs=0.06)
    assert end == pytest.approx(16.25, abs=0.06)


@pytest.mark.parametrize("before_the_outro", [MUSIC, USUAL - 5])
def test_long_quiet_outro_gives_up_its_last_seconds_only(before_the_outro: float) -> None:
    """Only the last 8 seconds of an outro play under the next track, also of a calm ending."""
    tail = tone((6, before_the_outro, before_the_outro), *LONG_QUIET_OUTRO[1:])
    start, end = find_ending(tail, PCM, USUAL)
    assert start == pytest.approx(22, abs=0.06)
    assert end == pytest.approx(30, abs=0.06)


@pytest.mark.parametrize("loudness", [None, USUAL - 15, USUAL + 15])
def test_ending_is_found_without_a_loudness_that_fits(loudness: float | None) -> None:
    """Without a loudness, or with that of another edition, the tail tells its own level."""
    start, end = find_ending(tone(*RECORDED_FADE_OUT), PCM, loudness)
    assert start == pytest.approx(12.25, abs=0.06)
    assert end == pytest.approx(16.25, abs=0.06)


def test_soft_last_word_plays_out() -> None:
    """A last word that is softer than what counts as the ending is not cut off."""
    tail = tone((10, MUSIC, MUSIC), (2, USUAL - 30, USUAL - 30))
    assert find_ending(tail, PCM, USUAL)[1] == pytest.approx(10, abs=0.06)
    start, end = find_ending(tail, PCM, USUAL, vocal_end=11.6)
    assert start == pytest.approx(11.6)
    assert end == pytest.approx(11.6 + MIN_OVERLAP_SECONDS)
    # there is no more than the tail
    start, end = find_ending(tail, PCM, USUAL, vocal_end=11.98)
    assert end == pytest.approx(12)
    assert start == pytest.approx(12 - MIN_OVERLAP_SECONDS)


@pytest.mark.parametrize("sample_rate", [11025, 22050, 44100])
def test_times_are_right_at_every_sample_rate(sample_rate: int) -> None:
    """The moments are those of the audio, also where ten milliseconds are no whole frames."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=sample_rate, bit_depth=32, channels=2
    )
    silent = np.zeros(40 * sample_rate * 2, "<f4").tobytes()
    loud = np.full(5 * sample_rate * 2, 0.1, "<f4").tobytes()
    assert find_ending(loud * 8, pcm_format, None)[1] == pytest.approx(40, abs=0.02)
    assert leading_silence(silent + loud, pcm_format) == pytest.approx(40, abs=0.02)


def test_tail_without_audio_that_is_heard_has_no_ending() -> None:
    """A silent tail, or one that only holds noise far below the track, has no ending."""
    with pytest.raises(SmartFadeNotApplicable):
        find_ending(tone((10, SILENT, SILENT)), PCM, None)
    with pytest.raises(SmartFadeNotApplicable):
        find_ending(tone((10, USUAL - 30, USUAL - 30)), PCM, USUAL)


def test_leading_silence() -> None:
    """The silence before the first sound is measured, all of it when there is no sound."""
    assert leading_silence(tone((0.4, SILENT, SILENT), (0.6, USUAL, USUAL)), PCM) == 0.4
    assert leading_silence(tone((1, USUAL, USUAL)), PCM) == 0
    assert leading_silence(tone((1, SILENT, SILENT)), PCM) == 1


async def test_radio_style_hands_over_at_the_drop() -> None:
    """A smart crossfade in radio style starts the next track where the outgoing one drops."""
    fade = await build_fade(fades_mixer(), tone(*RECORDED_FADE_OUT))
    assert isinstance(fade, EndingFade)
    assert fade.timing_info.pre_crossfade_duration == pytest.approx(12.25, abs=0.06)
    assert fade.timing_info.crossfade_duration == pytest.approx(4, abs=0.06)
    assert (
        applied_crossfade_mode(fade, CrossfadeMode.SMART_CROSSFADE) == CrossfadeMode.SMART_CROSSFADE
    )


@pytest.mark.parametrize(
    ("use_analysis", "radio_style", "expected", "looked_up"),
    [
        (True, False, SmartCrossFade, ["out", "in"]),
        (True, True, EndingFade, ["out"]),
        (False, True, EndingFade, []),
        (False, False, FittedCrossFade, []),
    ],
)
async def test_style_and_analysis_pick_the_fade(
    monkeypatch: pytest.MonkeyPatch,
    use_analysis: bool,
    radio_style: bool,
    expected: type[SmartFade],
    looked_up: list[str],
) -> None:
    """Radio style is there with and without the analysis, which is only read where it is used."""
    monkeypatch.setattr(SmartCrossFade, "build", MagicMock())
    analysis = AudioAnalysisData(
        duration=TRACK_SECONDS, bpm=120.0, beats=np.arange(0, TRACK_SECONDS, 0.5).tolist()
    )
    mixer = fades_mixer(radio_style=radio_style)
    monkeypatch.setattr(mixer.streams, "smart_fades_use_analysis", use_analysis)
    load = AsyncMock(return_value=analysis)
    monkeypatch.setattr(mixer.streams.audio_analysis, "get_audio_analysis", load)
    with_analysis = use_analysis and not radio_style
    fade = await build_fade(mixer, tone(*HARD_STOP), with_analysis=with_analysis)
    assert isinstance(fade, expected)
    assert [call.args[0] for call in load.await_args_list] == looked_up


@pytest.mark.parametrize("source", ["item gain", "fixed gain", "running measurement", "unknown"])
async def test_usual_level_is_the_loudness_at_the_gain_of_the_track(source: str) -> None:
    """A tail that is mostly outro is measured against the level the track itself played at."""
    mixer = fades_mixer()
    outgoing = track_details("out", None if source == "running measurement" else USUAL + 8)
    if source == "item gain":
        # the gain of the end of the track counts, not the one it started with
        mixer.streams.audio.item_gains.get_or_create(outgoing, -3.0).correct(-8.0)
    elif source == "unknown":
        outgoing.loudness = None
    else:
        outgoing.volume_normalization_gain_correct = -8.0
    if source == "running measurement":
        running = MagicMock(return_value=(USUAL + 8, 200.0))
        mixer.streams.audio_analysis.get_running_loudness = running  # type: ignore[method-assign]
    fade = await build_fade(mixer, tone(*LONG_QUIET_OUTRO), outgoing=outgoing)
    # with nothing to compare it to, the outro is taken for the track and plays to its end
    expected = MIN_OVERLAP_SECONDS if source == "unknown" else 8
    assert isinstance(fade, EndingFade)
    assert fade.timing_info.crossfade_duration == pytest.approx(expected, abs=0.06)


@pytest.mark.parametrize(("source_channels", "stream_channels"), [(6, 6), (6, 2), (2, 6)])
async def test_loudness_is_not_used_for_surround_audio(
    monkeypatch: pytest.MonkeyPatch, source_channels: int, stream_channels: int
) -> None:
    """A loudness that can be of another mix than the one that plays says nothing of its level."""
    find = MagicMock(side_effect=SmartFadeNotApplicable("only the call counts"))
    monkeypatch.setattr(mixer_module, "find_ending", find)
    outgoing = track_details("out", USUAL)
    outgoing.audio_format = pcm_format_of(source_channels)
    tail = tone((20, MUSIC, MUSIC))
    await build_fade(
        fades_mixer(), tail, outgoing=outgoing, pcm_format=pcm_format_of(stream_channels)
    )
    assert find.call_args.args[2] is None


async def test_next_track_waits_for_the_last_word() -> None:
    """A last word that ends soon after the drop is not talked over."""
    tail = tone(*RECORDED_FADE_OUT)
    mixer = fades_mixer(_analysis_with_vocals(22, (5, 13.5)))
    fade = await build_fade(mixer, tail)
    assert isinstance(fade, EndingFade)
    assert fade.start == pytest.approx(13.5, abs=0.2)
    assert fade.end == pytest.approx(16.25, abs=0.06)


@pytest.mark.parametrize("silence_after", [0, 3])
async def test_next_track_waits_for_a_word_at_the_very_end(silence_after: float) -> None:
    """A quiet last word is not talked over when the track, or its audio, ends right behind it."""
    # sung until 0.4 seconds before the audio ends
    quiet_word = (2, USUAL - 12, USUAL - 12)
    tail = tone((10, MUSIC, MUSIC), quiet_word, (silence_after, SILENT, SILENT))
    analysis = _analysis_with_vocals(12 + silence_after, (5, 11.6), silent_from=12)
    fade = await build_fade(fades_mixer(analysis), tail)
    assert isinstance(fade, EndingFade)
    assert fade.start == pytest.approx(11.6, abs=0.15)
    assert fade.end == pytest.approx(12, abs=0.06)


async def test_next_track_does_not_wait_for_a_singer_who_fades_out() -> None:
    """Singing that goes on in a recorded fade-out does not hold the next track up."""
    tail = tone(*RECORDED_FADE_OUT)
    fade = await build_fade(fades_mixer(_analysis_with_vocals(22, (5, 22))), tail)
    assert isinstance(fade, EndingFade)
    assert fade.start == pytest.approx(12.25, abs=0.06)


async def test_silence_at_the_start_of_the_next_track_is_skipped() -> None:
    """The next track starts on its first sound."""
    silent, sound = tone((1, SILENT, SILENT)), tone((0.5, SILENT, SILENT), (0.5, USUAL, USUAL))
    incoming = track_details()
    incoming.buffer = filled_buffer(silent, sound, silent)
    fade = await build_fade(fades_mixer(), tone(*RECORDED_FADE_OUT), incoming=incoming)
    assert isinstance(fade, EndingFade)
    assert fade.timing_info.fadein_trimmed_duration == pytest.approx(1.5)
    # a track that starts elsewhere has no silent start
    incoming.seek_position = 30
    fade = await build_fade(fades_mixer(), tone(*RECORDED_FADE_OUT), incoming=incoming)
    assert fade.timing_info.fadein_trimmed_duration == 0


async def test_silent_start_is_not_waited_for() -> None:
    """Only the audio that is in the buffer already is looked at."""
    incoming = track_details()
    incoming.buffer = filled_buffer(tone((1, SILENT, SILENT)))
    async with asyncio.timeout(5):
        fade = await build_fade(fades_mixer(), tone(*RECORDED_FADE_OUT), incoming=incoming)
    assert isinstance(fade, EndingFade)
    assert fade.timing_info.fadein_trimmed_duration == 1


@pytest.mark.parametrize("mode", [CrossfadeMode.STANDARD_CROSSFADE, CrossfadeMode.SMART_CROSSFADE])
async def test_skipped_silence_costs_the_player_no_audio(mode: CrossfadeMode) -> None:
    """With one silent second of the next track in hand, the mix hands out a second as well."""
    silent = tone((1, SILENT, SILENT))
    tail = tone((0.5, MUSIC, MUSIC), (2.5, USUAL - 15, USUAL - 15), (1.5, SILENT, SILENT))
    incoming = track_details()
    incoming.buffer = filled_buffer(silent)
    fade = await build_fade(fades_mixer(), tail, incoming=incoming, mode=mode)
    handed_out = 0

    async def _incoming() -> AsyncGenerator[bytes]:
        yield silent
        # the source has not delivered its second second yet
        await asyncio.Event().wait()

    async def _play() -> None:
        nonlocal handed_out
        async for chunk in fade.apply(tail, _incoming(), PCM):
            handed_out += len(chunk)

    # ffmpeg keeps its last frames until more audio comes in
    expected = 0.85 * PCM.pcm_sample_size
    player = asyncio.create_task(_play())
    with suppress(TimeoutError):
        async with asyncio.timeout(5):
            while handed_out < expected:
                await asyncio.sleep(0.02)
    player.cancel()
    with suppress(asyncio.CancelledError):
        await player
    assert handed_out >= expected


async def test_unusable_boundary_gets_the_standard_crossfade(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A silent tail or an error leaves the boundary to the standard crossfade."""
    assert isinstance(
        await build_fade(fades_mixer(), tone((20, SILENT, SILENT))), StandardCrossFade
    )
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    monkeypatch.setattr(mixer_module, "find_ending", MagicMock(side_effect=ValueError("broken")))
    assert isinstance(await build_fade(fades_mixer(), tone(*HARD_STOP)), StandardCrossFade)
    assert "Ending fade build failed: broken" in caplog.text


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (CrossfadeMode.STANDARD_CROSSFADE, StandardCrossFade),
        (CrossfadeMode.VOICE_OVER, VoiceOverFade),
    ],
)
async def test_other_modes_do_not_listen_for_the_ending(
    monkeypatch: pytest.MonkeyPatch, mode: CrossfadeMode, expected: type[SmartFade]
) -> None:
    """A standard crossfade and a voice over play as asked."""
    listen = MagicMock()
    monkeypatch.setattr(mixer_module, "find_ending", listen)
    monkeypatch.setattr(mixer_module, "fit_crossfade", listen)
    fade = await build_fade(fades_mixer(), tone(*RECORDED_FADE_OUT), mode=mode)
    assert type(fade) is expected
    assert applied_crossfade_mode(fade, mode) == mode
    listen.assert_not_called()


async def test_mix_starts_the_next_track_at_its_own_level() -> None:
    """The outgoing track plays untouched up to the drop, the next one is at full level from it."""
    tail, head = tone(*RECORDED_FADE_OUT), tone((22, USUAL, USUAL))
    fade = await build_fade(fades_mixer(), tail)
    assert isinstance(fade, EndingFade)
    chunks = [chunk async for chunk in fade.apply(tail, head, PCM)]
    mix = np.frombuffer(b"".join(chunks), dtype="<f4")

    timing = fade.timing_info
    expected_frames = (timing.pre_crossfade_duration + 22) * SAMPLE_RATE
    assert len(mix) / 2 == pytest.approx(expected_frames, abs=2)
    # the last 0.1 seconds before the overlap are left to the ramp of the limiter
    before = int((timing.pre_crossfade_duration - 0.2) * SAMPLE_RATE) * 2
    np.testing.assert_allclose(mix[:before], np.frombuffer(tail, "<f4")[:before], atol=1e-4)
    full_level = 10 ** (USUAL / 20)
    start = timing.pre_crossfade_duration
    assert peak(mix, start, start + 0.05) > 0.9 * full_level
    end = start + timing.crossfade_duration
    assert peak(mix, end + 0.5, end + 5) == pytest.approx(full_level, rel=0.01)


async def test_mix_of_two_loud_tracks_stays_under_the_ceiling() -> None:
    """Peaks that add up in the overlap are limited instead of clipped."""
    head = tone((10, -0.1, -0.1))
    # drops by less than what makes the sum of both fit
    tail = tone((10, -0.1, -0.1), (4, -10, -10))
    fade = await build_fade(fades_mixer(), tail, outgoing=track_details("out", -0.1))
    assert isinstance(fade, EndingFade)
    chunks = [chunk async for chunk in fade.apply(tail, head, PCM)]
    mix = np.frombuffer(b"".join(chunks), dtype="<f4")
    start = fade.timing_info.pre_crossfade_duration
    ceiling = 10 ** (MIX_CEILING_DB / 20)
    assert peak(mix, start + 0.3, start + 3) <= ceiling * 1.001
    assert peak(mix, 0, len(mix) / 2 / SAMPLE_RATE) <= 1


async def test_mix_streams_while_the_next_track_arrives() -> None:
    """The mix does not hold its output back until the whole window of the next track is in."""
    tail, head = tone(*RECORDED_FADE_OUT), tone((22, USUAL, USUAL))
    fade = await build_fade(fades_mixer(), tail)
    assert isinstance(fade, EndingFade)
    progress = SimpleNamespace(received=0)
    second = PCM.pcm_sample_size
    whole_overlap_out = asyncio.Event()

    async def _incoming() -> AsyncGenerator[bytes]:
        yield head[: 10 * second]
        # the rest only comes once the overlap played, so waiting for it would never end
        await whole_overlap_out.wait()
        yield head[10 * second :]

    overlap_end = fade.timing_info.pre_crossfade_duration + fade.timing_info.crossfade_duration
    async with asyncio.timeout(20):
        async for chunk in fade.apply(tail, _incoming(), PCM):
            progress.received += len(chunk)
            if progress.received >= overlap_end * second:
                whole_overlap_out.set()
    assert whole_overlap_out.is_set()
