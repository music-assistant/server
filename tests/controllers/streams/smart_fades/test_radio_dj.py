"""Tests for the Radio DJ transition: where the outgoing track hands over to the next one."""

from __future__ import annotations

import logging
import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade
from music_assistant.controllers.streams.smart_fades.mixer import SmartFadesMixer
from music_assistant.controllers.streams.smart_fades.models import SmartFadeNotApplicable
from music_assistant.controllers.streams.smart_fades.radio_dj import (
    Handover,
    LevelMeter,
    RadioDJFade,
    leading_silence,
    plan_handover,
)
from music_assistant.models.audio_analysis import AudioAnalysisData

if TYPE_CHECKING:
    from music_assistant.controllers.streams.controller import StreamsController

LOGGER = logging.getLogger(__name__)

RATE = 8000
TAIL_SECONDS = 45.0
TRACK_SECONDS = 180.0
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=2
)

# points of a level curve: (seconds, dB), joined by straight lines
type Levels = list[tuple[float, float]]

COLD_ENDING: Levels = [(0, -10), (177, -10), (177.05, -90), (180, -90)]
# 2 dB per second: 9 dB down at 154.5, 25 dB down at 162.5
FADE_OUT: Levels = [(0, -10), (150, -10), (180, -70)]
LAST_HIT: Levels = [
    (0, -10), (150, -10), (152, -40), (168, -40), (168.02, -20), (172, -38), (177, -60), (180, -90),
]  # fmt: skip


@pytest.mark.parametrize(
    ("levels", "expected"),
    [
        pytest.param(COLD_ENDING, 177.0, id="cold ending plays to its last note"),
        pytest.param(FADE_OUT, 156.5, id="recorded fade-out"),
        pytest.param(
            [(0, -10), (150, -10), (151, -25), (180, -25)], 172.0, id="quiet coda of a steady level"
        ),
        pytest.param(
            [(0, -10), (150, -10), (165, -40), (166, -16), (172, -16), (172.1, -90), (180, -90)],
            172.0,
            id="false ending plays on",
        ),
        pytest.param(
            [(0, -10), (170, -10), (170.1, -16), (173, -20), (180, -90)],
            171.5,
            id="last chord rings out",
        ),
    ],
)
def test_handover_follows_the_ending(levels: Levels, expected: float) -> None:
    """The next track starts where the outgoing one has ended."""
    handover = _plan(*_track(levels))

    assert TRACK_SECONDS - TAIL_SECONDS + handover.start == pytest.approx(expected, abs=1.0)
    assert 0 < handover.fade_duration <= 2.5


@pytest.mark.parametrize(
    ("echo_seconds", "delay"), [(0.4, 0.4), (0.9, 0.0)], ids=["short echo", "ringing on"]
)
def test_next_track_waits_for_a_short_echo(echo_seconds: float, delay: float) -> None:
    """The echo of a short last hit is over before the next track, a longer one plays under it."""
    # 8 dB down at once, then 20 dB down when the echo is over
    echo: Levels = [(177.02, -18), (177.02 + echo_seconds, -30), (178.5, -60), (180, -90)]
    tail, usual = _track([(0, -10), (177, -10), *echo])

    start = TRACK_SECONDS - TAIL_SECONDS + _plan(tail, usual).start

    assert start == pytest.approx(177.05 + delay, abs=0.12)


def test_last_hit_is_raised_and_rings_out() -> None:
    """The next track waits for a last hit, which is raised without clipping."""
    tail, usual = _track(LAST_HIT)

    handover = _plan(tail, usual)

    hit = 168.0 - (TRACK_SECONDS - TAIL_SECONDS)
    assert 3.4 <= handover.start - hit <= 6.1
    assert handover.lift is not None
    assert handover.lift.end <= hit
    assert 1.0 <= handover.lift.gain_db <= 8.0
    peak = np.abs(np.frombuffer(tail, "<f4")[int(handover.lift.start * RATE) * 2 :]).max()
    assert peak * 10 ** (handover.lift.gain_db / 20) < 1.0


def test_soft_notes_before_the_last_hit_do_not_hide_it() -> None:
    """A quiet piano that leads up to a gong is no series of hits."""
    ending: Levels = [(0, -10), (150, -10), (152, -30)]
    for note in range(156, 169, 4):
        ending += [(note, -32), (note + 0.02, -24), (note + 2, -32)]
    ending += [(172, -45), (172.05, -24), (177, -36), (178, -90), (180, -90)]

    assert _plan(*_track(ending)).lift is not None


def test_last_beat_of_a_loop_is_not_a_last_hit() -> None:
    """A beat that others came before does not stand alone."""
    loop: Levels = [(0, -10), (150, -10), (152, -40)]
    for beat in range(156, 173, 4):
        loop += [(beat, -40), (beat + 0.02, -20), (beat + 1.5, -40)]
    loop += [(176, -40), (176.1, -90), (180, -90)]

    assert _plan(*_track(loop)).lift is None


def test_click_is_not_a_last_hit() -> None:
    """A click in a quiet ending rings too short to be raised."""
    click: Levels = [
        (0, -10), (150, -10), (152, -50), (168, -50), (168.02, -20), (168.1, -20), (168.15, -70),
        (180, -70),
    ]  # fmt: skip

    assert _plan(*_track(click)).lift is None


def test_leading_silence_leaves_the_first_note_whole() -> None:
    """Silence before the first note goes, with a margin."""
    analysis = AudioAnalysisData(duration=180.0, rms_energy=[0.0] * 30 + [0.5] * 1770)

    assert 2.6 <= leading_silence(analysis) <= 3.0


def test_usual_level_needs_enough_of_the_track() -> None:
    """A track that was hardly heard has no usual level yet."""
    meter = LevelMeter(PCM_FORMAT)
    second = np.full(RATE * 2, 0.1, np.float32).tobytes()

    for _ in range(4):
        meter.add(second)
    assert meter.usual_level is None
    for _ in range(2):
        meter.add(second)
    assert meter.usual_level == pytest.approx(-20.0, abs=0.1)


def test_jump_to_the_end_keeps_the_last_note() -> None:
    """A listener who jumps to 10 seconds before a cold ending still hears all of it."""
    tail, _ = _track(COLD_ENDING)
    heard = tail[-10 * PCM_FORMAT.pcm_sample_size :]
    meter = LevelMeter(PCM_FORMAT)
    meter.add(heard)

    handover = plan_handover(heard, PCM_FORMAT, None, meter.usual_level)

    # the last note ends 3 seconds before the end of the file
    assert handover.start == pytest.approx(7.0, abs=0.1)


@pytest.mark.parametrize("scale", [1.0, 0.5])
def test_stored_analysis_goes_before_the_heard_level(scale: float) -> None:
    """The analysis decides whatever its scale is, the heard level is only a stand-in."""
    tail, usual = _track(COLD_ENDING)
    times, dbs = zip(*COLD_ENDING, strict=True)
    levels = np.interp(np.arange(1800) / 10, times, dbs)
    analysis = AudioAnalysisData(
        duration=TRACK_SECONDS, rms_energy=(scale * 10 ** (levels / 20)).tolist()
    )

    stored = plan_handover(tail, PCM_FORMAT, analysis, heard_level=usual + 30)

    assert stored.start == pytest.approx(_plan(tail, usual).start, abs=0.1)


@pytest.mark.parametrize(
    ("sung_until", "delay"), [(170.0, 0.0), (177.5, 0.5), (180.0, 1.0)], ids=["over", "ends", "on"]
)
def test_next_track_waits_for_the_last_word(sung_until: float, delay: float) -> None:
    """A singer finishes the word, but does not hold up the next track for long."""
    # cold, but audible for long enough to wait in
    tail, usual = _track(
        [(0, -10), (177, -10), (177.05, -25), (177.95, -27), (178.1, -45), (180, -90)]
    )
    singing = [float(index / 10 < sung_until) for index in range(1800)]
    analysis = AudioAnalysisData(duration=TRACK_SECONDS, vocal_activity=singing)

    handover = plan_handover(tail, PCM_FORMAT, analysis, heard_level=usual)

    assert handover.start - _plan(tail, usual).start == pytest.approx(delay, abs=0.1)


@pytest.mark.parametrize("seconds", [6.0, 10.0])
def test_a_singer_in_a_fade_out_is_not_waited_for(seconds: float) -> None:
    """A recorded fade-out hands over at the same moment with and without singing."""
    levels = [
        (TRACK_SECONDS - seconds * left / 20, -10 + 20 * math.log10(max(left / 20, 0.001)))
        for left in range(20, -1, -1)
    ]
    tail, usual = _track([(0, -10), *levels])
    analysis = AudioAnalysisData(duration=TRACK_SECONDS, vocal_activity=[1.0] * 1800)

    handover = plan_handover(tail, PCM_FORMAT, analysis, heard_level=usual)

    assert handover.start == pytest.approx(_plan(tail, usual).start)


@pytest.mark.parametrize(
    "rms_energy",
    [None, [0.5] * 20, [float("nan")] * 1800],
    ids=["no curve", "too coarse", "damaged"],
)
def test_unusable_analysis_leaves_the_heard_level(rms_energy: list[float] | None) -> None:
    """A curve that can not tell the usual level is passed over."""
    tail, usual = _track(COLD_ENDING)
    analysis = AudioAnalysisData(duration=TRACK_SECONDS, rms_energy=rms_energy)

    assert plan_handover(tail, PCM_FORMAT, analysis, usual) == _plan(tail, usual)


@pytest.mark.parametrize("seconds", [0, 45], ids=["empty tail", "silent tail"])
def test_unusable_tail_is_not_applicable(seconds: int) -> None:
    """Without a trustworthy answer the mixer has to fall back."""
    tail = bytes(int(seconds * PCM_FORMAT.pcm_sample_size))

    with pytest.raises(SmartFadeNotApplicable):
        _plan(tail, -20.0)


@pytest.mark.parametrize("levels", [FADE_OUT, LAST_HIT], ids=["fade-out", "raised hit"])
async def test_mixer_renders_the_plan(levels: Levels) -> None:
    """The mixer picks the fade, and the mix is as long as the plan says."""
    tail, usual = _track(levels)
    head = tail[: int(30 * PCM_FORMAT.pcm_sample_size)]
    mixer = _mixer()

    fade = await _build(mixer, tail, usual)
    mixed = b"".join([chunk async for chunk in mixer.mix(fade, head, tail, PCM_FORMAT)])

    assert isinstance(fade, RadioDJFade)
    timing = fade.timing_info
    planned = (
        timing.pre_crossfade_duration + timing.crossfade_duration + timing.post_crossfade_duration
    )
    assert len(mixed) / PCM_FORMAT.pcm_sample_size == pytest.approx(planned, abs=0.01)


@pytest.mark.parametrize(
    ("ending", "opening"), [(COLD_ENDING, 2.0), (FADE_OUT, 0.0)], ids=["stops", "fades out"]
)
async def test_near_silent_opening_plays_under_an_ending_that_stops(
    ending: Levels, opening: float
) -> None:
    """The next track is heard when the old one stops, which plays at full level until then."""
    tail, usual = _track(ending)
    # near-silent for 2 seconds
    head = _pcm([(0, -60), (2, -60), (2.01, -10), (30, -10)], 30)
    mixer = _mixer()
    without = (await _build(mixer, tail, usual)).timing_info

    fade = await _build(mixer, tail, usual, head)
    mixed = b"".join([chunk async for chunk in mixer.mix(fade, head, tail, PCM_FORMAT)])

    timing = fade.timing_info
    lead = without.pre_crossfade_duration - timing.pre_crossfade_duration
    assert lead == pytest.approx(opening, abs=0.1)
    assert timing.crossfade_duration == pytest.approx(without.crossfade_duration + lead, abs=0.01)
    untouched = int((timing.pre_crossfade_duration + lead) * RATE) * 8
    before = np.frombuffer(mixed[:untouched], np.float32)
    assert before == pytest.approx(np.frombuffer(tail[:untouched], np.float32), abs=0.01)


async def test_mixer_falls_back_to_the_standard_crossfade() -> None:
    """A track of which too little was heard still gets a fade."""
    tail, _ = _track(COLD_ENDING)

    assert isinstance(await _build(_mixer(), tail, None), StandardCrossFade)


def _plan(tail: bytes, heard_level: float) -> Handover:
    """Plan the handover of a track without an analysis."""
    return plan_handover(tail, PCM_FORMAT, None, heard_level)


def _track(levels: Levels) -> tuple[bytes, float]:
    """Return the PCM tail and the usual level of a track that follows the level curve."""
    pcm = _pcm(levels, TRACK_SECONDS)
    meter = LevelMeter(PCM_FORMAT)
    meter.add(pcm)
    assert meter.usual_level is not None
    return pcm[-int(TAIL_SECONDS * PCM_FORMAT.pcm_sample_size) :], meter.usual_level


def _pcm(levels: Levels, seconds: float) -> bytes:
    """Return stereo noise that follows the level curve."""
    times = np.arange(int(seconds * RATE)) / RATE
    level_db = np.interp(times, [t for t, _ in levels], [db for _, db in levels])
    noise = np.random.default_rng(1).normal(size=len(times)) / 3
    mono = np.clip(noise, -1, 1) * 10 ** (level_db / 20)
    return np.repeat(mono.astype(np.float32), 2).tobytes()


def _mixer() -> SmartFadesMixer:
    """Return a mixer on a server without any stored analysis."""

    async def get_audio_analysis(*_: Any, **__: Any) -> None:
        return None

    streams = SimpleNamespace(
        logger=LOGGER, audio_analysis=SimpleNamespace(get_audio_analysis=get_audio_analysis)
    )
    return SmartFadesMixer(cast("StreamsController", streams))


async def _build(
    mixer: SmartFadesMixer, tail: bytes, heard_level: float | None, head: bytes | None = None
) -> Any:
    """Build the fade into a track of which 30 seconds are buffered."""
    buffer = None
    if head is not None:
        size = PCM_FORMAT.pcm_sample_size

        async def read_chunk(index: int) -> bytes:
            return head[index * size : (index + 1) * size]

        buffer = SimpleNamespace(
            first_buffered_chunk=0,
            seconds_available=len(head) // size,
            pcm_format=PCM_FORMAT,
            read_chunk_for_analysis=read_chunk,
        )
    details: Any = SimpleNamespace(item_id="track", provider="test", buffer=buffer, seek_position=0)
    return await mixer.build(
        fade_in_streamdetails=details,
        fade_out_streamdetails=details,
        pcm_format=PCM_FORMAT,
        standard_crossfade_duration=8,
        mode=CrossfadeMode.RADIO_DJ_MIX,
        fade_out_data=tail,
        fade_in_bytes_len=int(30 * PCM_FORMAT.pcm_sample_size),
        fade_out_heard_level=heard_level,
    )
