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
DURATION = 8.0

LOUD_TO_THE_END: tuple[Part, ...] = ((25, MUSIC, MUSIC),)
QUIET_OUTRO: tuple[Part, ...] = ((11, MUSIC, MUSIC), (14, QUIET, QUIET))
LOUD_START: tuple[Part, ...] = ((16, MUSIC, MUSIC),)
QUIET_INTRO: tuple[Part, ...] = ((11, QUIET, QUIET), (5, MUSIC, MUSIC))


def _fit(
    tail: tuple[Part, ...],
    head: tuple[Part, ...] | None,
    *,
    end: float = 25,
    head_loudness: float | None = USUAL,
) -> tuple[float, float]:
    """Return the start and end of the crossfade between two tracks that usually play at USUAL."""
    return fit_crossfade(
        TrackPart(tone(*tail), PCM, USUAL),
        TrackPart(tone(*head), PCM, head_loudness) if head else None,
        end,
        DURATION,
    )


@pytest.mark.parametrize("head", [LOUD_START, None], ids=["loud start", "start not there yet"])
def test_crossfade_keeps_its_usual_place_where_the_music_goes_on(
    head: tuple[Part, ...] | None,
) -> None:
    """Without a lull the crossfade is the standard one, over the last seconds of the track."""
    assert _fit(LOUD_TO_THE_END, head) == (25 - DURATION, 25)
    # an outro that fades away in time for the next track is no lull either
    assert _fit(((21, MUSIC, MUSIC), (4, MUSIC, MUSIC - 40)), head) == (25 - DURATION, 25)


@pytest.mark.parametrize("head", [LOUD_START, None], ids=["loud start", "start not there yet"])
def test_quiet_outro_makes_room_for_the_next_track(head: tuple[Part, ...] | None) -> None:
    """The next track comes in while the outgoing one is still there, not at the end of its outro."""
    start, end = _fit(QUIET_OUTRO, head)
    assert start == pytest.approx(11, abs=1)
    assert end - start == DURATION + MAX_EXTRA_SECONDS
    # half of the fade comes after the last loud moment
    assert end >= 11 + DURATION / 2


def test_quiet_intro_starts_under_the_outgoing_track() -> None:
    """The next track starts earlier, and the outgoing one still plays to its own loud end."""
    start, end = _fit(LOUD_TO_THE_END, QUIET_INTRO)
    assert end == 25
    assert DURATION < end - start <= DURATION + MAX_EXTRA_SECONDS


def test_intro_that_stays_quiet_does_not_cost_the_outgoing_track_its_ending() -> None:
    """Nothing is gained by an earlier start when the next track takes its own time."""
    assert _fit(LOUD_TO_THE_END, ((16, QUIET, QUIET),)) == (25 - DURATION, 25)


def test_loud_music_is_not_faded_out_for_a_quiet_intro() -> None:
    """A lull that is left does not move the crossfade into the music before the outro."""
    _, end = _fit(((20, MUSIC, MUSIC), (5, QUIET, QUIET)), ((13, QUIET, QUIET), *LOUD_START))
    assert end >= 20 + DURATION / 2


def test_earlier_start_has_to_be_worth_it() -> None:
    """The crossfade starts no earlier than it takes, also when that would save a little more."""
    head: tuple[Part, ...] = ((16, USUAL - 30, USUAL - 10),)
    assert _fit(LOUD_TO_THE_END, head) == (13.5, 25)


def test_most_of_a_long_quiet_outro_is_played() -> None:
    """A track that ends in a long soft passage loses no more of it than the limit."""
    tail: tuple[Part, ...] = ((5, MUSIC, MUSIC), (40, QUIET, QUIET))
    start, end = _fit(tail, LOUD_START, end=45)
    assert end >= 45 - MAX_SKIPPED_SECONDS
    assert end - start <= DURATION + MAX_EXTRA_SECONDS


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
    assert (start < 25 - DURATION) is earlier


def test_silent_tail_has_nothing_to_fit() -> None:
    """A tail that is silent keeps the usual crossfade."""
    assert _fit(((25, SILENT, SILENT),), LOUD_START) == (25 - DURATION, 25)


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


async def test_start_of_the_next_track_is_not_waited_for() -> None:
    """Only the audio that is in the buffer already is listened to."""
    incoming = track_details("in", USUAL)
    incoming.buffer = filled_buffer(*[tone((1, QUIET, QUIET))] * 11)
    tail = tone(*LOUD_TO_THE_END)
    async with asyncio.timeout(5):
        fade = await build_fade(fades_mixer(radio_style=False), tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration > DURATION
    # a track that does not start at its beginning has another start than its buffer
    incoming.seek_position = 30
    fade = await build_fade(fades_mixer(radio_style=False), tail, incoming=incoming)
    assert fade.timing_info.crossfade_duration == DURATION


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


async def test_failed_fit_leaves_the_standard_crossfade(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An error costs the boundary its fitting, not its crossfade."""
    monkeypatch.setattr(mixer_module, "fit_crossfade", MagicMock(side_effect=ValueError("broken")))
    tail = tone(*QUIET_OUTRO)
    fade = await build_fade(fades_mixer(radio_style=False), tail)
    assert type(fade) is StandardCrossFade
    assert fade.timing_info.pre_crossfade_duration == pytest.approx(25 - DURATION, abs=0.3)
    assert "Fitting the crossfade failed: broken" in caplog.text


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
