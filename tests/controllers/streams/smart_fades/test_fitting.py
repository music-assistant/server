"""Tests for the fitted crossfade: where it starts, and when the mixer picks it."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import CrossfadeMode

import music_assistant.controllers.streams.smart_fades.mixer as mixer_module
from music_assistant.controllers.streams.audio import applied_crossfade_mode
from music_assistant.controllers.streams.smart_fades.fades import (
    FittedCrossFade,
    SmartCrossFade,
    SmartFadeNotApplicable,
    StandardCrossFade,
)
from music_assistant.controllers.streams.smart_fades.fitting import (
    ENDED_DB,
    FITTED_SECONDS,
    KEPT_LULL_SECONDS,
    MAX_EXTRA_SECONDS,
    MAX_SKIPPED_SECONDS,
    TrackPart,
    fit_crossfade,
)
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.smart_fades.level_rig import (
    MUSIC,
    PCM,
    SAMPLE_RATE,
    SILENT,
    TRACK_SECONDS,
    USUAL,
    Part,
    analysis_with_vocals,
    build_fade,
    fades_mixer,
    filled_buffer,
    pcm_format_of,
    peak,
    tone,
    track_details,
)

# quiet enough for a lull, and not taken for the silence after a track
QUIET = USUAL - 13.5

LOUD_TO_THE_END: tuple[Part, ...] = ((25, MUSIC, MUSIC),)
QUIET_OUTRO: tuple[Part, ...] = ((11, MUSIC, MUSIC), (14, QUIET, QUIET))
LOUD_START: tuple[Part, ...] = ((16, MUSIC, MUSIC),)
QUIET_INTRO: tuple[Part, ...] = ((11, QUIET, QUIET), (5, MUSIC, MUSIC))


def _fit(
    tail: tuple[Part, ...],
    head: tuple[Part, ...] | None,
    *,
    usual: float = USUAL,
    head_loudness: float | None = USUAL,
    longest: float = 25,
    vocal_end: float = 0,
) -> tuple[float, float]:
    """Return the start and end of the crossfade between two tracks."""
    return fit_crossfade(
        TrackPart(tone(*tail), PCM, usual),
        TrackPart(tone(*head), PCM, head_loudness) if head else None,
        longest,
        vocal_end,
    )


@pytest.mark.parametrize("head", [LOUD_START, None], ids=["loud start", "start not there yet"])
def test_crossfade_keeps_its_usual_place_where_the_music_goes_on(
    head: tuple[Part, ...] | None,
) -> None:
    """Without a lull the crossfade is the standard one, over the last seconds of the track."""
    assert _fit(LOUD_TO_THE_END, head) == (25 - FITTED_SECONDS, 25)
    # an outro that fades away in time for the next track is no lull either
    start, end = _fit(((21, MUSIC, MUSIC), (4, MUSIC, MUSIC - 40)), head)
    assert end - start == pytest.approx(FITTED_SECONDS)
    assert end == pytest.approx(21 + ENDED_DB / 10, abs=0.1)


def test_soft_track_is_not_taken_for_silence() -> None:
    """A track that plays softer than the usual playback loudness still has its whole outro."""
    soft = -30.0
    _, end = _fit(((13, soft, soft), (12, soft - 8, soft - 8)), LOUD_START, usual=soft)
    assert end == 25


@pytest.mark.parametrize("head", [LOUD_START, None], ids=["loud start", "start not there yet"])
def test_quiet_outro_makes_room_for_the_next_track(head: tuple[Part, ...] | None) -> None:
    """The next track comes in while the outgoing one is still there, not at the end of its outro."""
    start, end = _fit(QUIET_OUTRO, head)
    assert start == pytest.approx(11, abs=1)
    assert end - start == FITTED_SECONDS + MAX_EXTRA_SECONDS
    # half of the fade comes after the last loud moment
    assert end >= 11 + FITTED_SECONDS / 2


def test_quiet_intro_starts_under_the_outgoing_track() -> None:
    """The next track starts earlier, and the outgoing one still plays to its own loud end."""
    start, end = _fit(LOUD_TO_THE_END, QUIET_INTRO)
    assert end == 25
    assert FITTED_SECONDS < end - start <= FITTED_SECONDS + MAX_EXTRA_SECONDS


def test_short_lull_is_part_of_a_normal_crossfade() -> None:
    """A lull that is not heard as the music falling away leaves the crossfade where it is."""
    assert _fit(LOUD_TO_THE_END, ((10, QUIET, QUIET), (6, MUSIC, MUSIC))) == (
        25 - FITTED_SECONDS,
        25,
    )


def test_intro_that_stays_quiet_does_not_cost_the_outgoing_track_its_ending() -> None:
    """Nothing is gained by an earlier start when the next track takes its own time."""
    assert _fit(LOUD_TO_THE_END, ((16, QUIET, QUIET),)) == (25 - FITTED_SECONDS, 25)


@pytest.mark.parametrize("outro", [3, 5, 6, 8, 11])
def test_loud_music_is_not_faded_out_for_a_quiet_intro(outro: int) -> None:
    """A fade that ends before the outgoing track does has half of it after the last loud moment."""
    drop = 25 - outro
    tail: tuple[Part, ...] = ((drop, MUSIC, MUSIC), (outro, QUIET, QUIET))
    start, end = _fit(tail, ((13, QUIET, QUIET), *LOUD_START))
    assert end == 25 or (start + end) / 2 >= drop


def test_short_track_has_its_crossfade_where_it_fits() -> None:
    """A track too short for the usual crossfade still comes in where the music falls away."""
    start, end = _fit(QUIET_OUTRO, LOUD_START, longest=6)
    assert end - start == 6
    assert start == pytest.approx(11, abs=1)
    assert _fit(LOUD_TO_THE_END, LOUD_START, longest=6) == (19, 25)


def test_last_sung_word_is_kept() -> None:
    """The crossfade does not end before a soft word at the end of a quiet outro."""
    assert _fit(QUIET_OUTRO, LOUD_START)[1] < 24.5
    assert _fit(QUIET_OUTRO, LOUD_START, vocal_end=24.5)[1] >= 24.5
    # nor where the word is softer than what counts as the end of the track
    tail: tuple[Part, ...] = ((20, MUSIC, MUSIC), (5, USUAL - 22, USUAL - 22))
    assert _fit(tail, LOUD_START, vocal_end=23)[1] == 23


def test_earlier_start_has_to_be_worth_it() -> None:
    """The crossfade starts no earlier than it takes, also when that would save a little more."""
    head: tuple[Part, ...] = ((16, USUAL - 30, USUAL - 10),)
    assert _fit(LOUD_TO_THE_END, head) == (13.5, 25)


def test_tail_that_is_quiet_all_along_is_a_quiet_outro() -> None:
    """The loudness of the track tells that its whole tail is quiet."""
    start, _ = _fit(((25, QUIET, QUIET),), LOUD_START)
    assert start < 25 - FITTED_SECONDS - 3
    # an outro that is softer than what counts as the end of a track is not left out whole
    _, end = _fit(((25, USUAL - 20, USUAL - 20),), LOUD_START)
    assert end == pytest.approx(25 - MAX_SKIPPED_SECONDS)


def test_most_of_a_long_quiet_outro_is_played() -> None:
    """A track that ends in a long soft passage loses no more of it than the limit."""
    tail: tuple[Part, ...] = ((5, MUSIC, MUSIC), (40, QUIET, QUIET))
    start, end = _fit(tail, LOUD_START)
    assert end >= 45 - MAX_SKIPPED_SECONDS
    assert end - start <= FITTED_SECONDS + MAX_EXTRA_SECONDS


@pytest.mark.parametrize(
    ("loudness", "earlier"), [(USUAL, True), (None, False)], ids=["known", "unknown"]
)
def test_quiet_intro_is_told_by_the_loudness_of_its_track(
    loudness: float | None, earlier: bool
) -> None:
    """A start that is quiet all along is taken for a quiet track when nothing else is known."""
    head: tuple[Part, ...] = ((12, USUAL - 11.5, USUAL - 11.5),)
    tail: tuple[Part, ...] = ((19, MUSIC, MUSIC), (6, QUIET, QUIET))
    start, _ = _fit(tail, head, head_loudness=loudness)
    assert (start < 25 - FITTED_SECONDS) is earlier


def test_silent_tail_has_nothing_to_fit() -> None:
    """The next track takes the place of a tail that is silent."""
    assert _fit(((25, SILENT, SILENT),), LOUD_START) == (0, 0)


async def test_boundary_without_a_smart_plan_gets_the_fitted_crossfade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A smart crossfade that can not be planned is fitted, and still is a smart crossfade."""
    monkeypatch.setattr(
        SmartCrossFade, "build", MagicMock(side_effect=SmartFadeNotApplicable("no plan"))
    )
    analysis = AudioAnalysisData(
        duration=TRACK_SECONDS, bpm=120.0, beats=np.arange(0, TRACK_SECONDS, 0.5).tolist()
    )
    mixer = fades_mixer(radio_style=False)
    monkeypatch.setattr(mixer, "_load_analyses", AsyncMock(return_value=(analysis, analysis)))
    fade = await build_fade(mixer, tone(*QUIET_OUTRO), with_analysis=True)
    assert isinstance(fade, FittedCrossFade)
    assert fade.timing_info.pre_crossfade_duration == pytest.approx(11, abs=1)
    smart = CrossfadeMode.SMART_CROSSFADE
    assert applied_crossfade_mode(fade, smart) == smart


async def test_boundary_keeps_the_last_sung_word_and_the_short_track() -> None:
    """What limits the crossfade comes from the analysis and from the length of the next track."""
    tail = tone(*QUIET_OUTRO)
    mixer = fades_mixer(analysis_with_vocals(25, (22, 24)), radio_style=False)
    fade = await build_fade(mixer, tail, with_analysis=True)
    assert isinstance(fade, FittedCrossFade)
    assert fade.end >= 24

    fade = await build_fade(fades_mixer(radio_style=False), tail, fade_in_seconds=6)
    assert isinstance(fade, FittedCrossFade)
    assert fade.timing_info.crossfade_duration == pytest.approx(6)
    assert fade.timing_info.pre_crossfade_duration == pytest.approx(11, abs=1)


async def test_start_of_the_next_track_is_not_waited_for() -> None:
    """Only the audio that is in the buffer already is listened to."""
    incoming = track_details("in", USUAL)
    incoming.buffer = filled_buffer(*[tone((1, QUIET, QUIET))] * 11)
    tail = tone(*LOUD_TO_THE_END)
    async with asyncio.timeout(5):
        fade = await build_fade(fades_mixer(radio_style=False), tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration > FITTED_SECONDS
    # a track that does not start at its beginning has another start than its buffer
    incoming.seek_position = 30
    fade = await build_fade(fades_mixer(radio_style=False), tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration == FITTED_SECONDS


async def test_start_of_the_next_track_is_measured_without_its_gain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The buffer holds the next track as it was made, the tail of the outgoing one has its gain."""
    fit = MagicMock(return_value=(17.0, 25.0))
    monkeypatch.setattr(mixer_module, "fit_crossfade", fit)
    outgoing, incoming = track_details("out", -9.0), track_details("in", -12.0)
    for streamdetails in (outgoing, incoming):
        streamdetails.volume_normalization_gain_correct = -5.0
    incoming.buffer = filled_buffer(tone((1, MUSIC, MUSIC)))
    mixer = fades_mixer(radio_style=False)
    tail = tone(*LOUD_TO_THE_END)
    await build_fade(mixer, tail, outgoing=outgoing, incoming=incoming)
    assert [part.loudness for part in fit.call_args.args[:2]] == [-14.0, -12.0]

    # the loudness can be that of another mix than the one in the buffer
    incoming.audio_format = pcm_format_of(6)
    await build_fade(mixer, tail, outgoing=outgoing, incoming=incoming)
    assert fit.call_args.args[1].loudness is None


async def test_stored_loudness_of_the_next_track_is_known_before_its_stream_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet intro is told from a quiet track, also when the next track has no stream yet."""
    incoming = track_details("in")
    incoming.buffer = filled_buffer(*[tone((1, QUIET, QUIET))] * 11)
    tail = tone(*LOUD_TO_THE_END)
    mixer = fades_mixer(radio_style=False)
    fade = await build_fade(mixer, tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration == FITTED_SECONDS

    stored = AsyncMock(return_value=AudioAnalysisData(loudness_integrated=USUAL))
    monkeypatch.setattr(mixer.streams.audio_analysis, "get_audio_analysis", stored)
    fade = await build_fade(mixer, tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration > FITTED_SECONDS
    assert stored.await_args is not None
    assert stored.await_args.args[0] == "in"


async def test_failed_fit_leaves_the_standard_crossfade(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An error costs the boundary its fitting, not its crossfade."""
    monkeypatch.setattr(mixer_module, "fit_crossfade", MagicMock(side_effect=ValueError("broken")))
    tail = tone(*QUIET_OUTRO)
    fade = await build_fade(fades_mixer(radio_style=False), tail)
    assert type(fade) is StandardCrossFade
    assert fade.timing_info.pre_crossfade_duration == pytest.approx(25 - FITTED_SECONDS, abs=0.3)
    assert "Fitted crossfade build failed: broken" in caplog.text


async def test_mix_goes_on_through_a_quiet_outro() -> None:
    """What is heard does not fall away between the two tracks, and no audio gets lost."""
    tail, head = tone(*QUIET_OUTRO), tone((25, MUSIC, MUSIC))
    fade = await build_fade(fades_mixer(radio_style=False), tail)
    chunks = [chunk async for chunk in fade.apply(tail, head, PCM)]
    mix = np.frombuffer(b"".join(chunks), dtype="<f4")

    timing = fade.timing_info
    expected_frames = (timing.pre_crossfade_duration + 25) * SAMPLE_RATE
    assert len(mix) / 2 == pytest.approx(expected_frames, abs=2)
    half_seconds = np.arange(0, expected_frames / SAMPLE_RATE - 0.5, 0.5).tolist()
    lull = [at for at in half_seconds if peak(mix, at, at + 0.5) < 10 ** ((USUAL - 12) / 20)]
    assert len(lull) * 0.5 <= KEPT_LULL_SECONDS + 0.5
