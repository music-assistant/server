"""Smart Fades - Radio DJ transition: the outgoing track plays to its ending, then the next starts."""

from __future__ import annotations

import asyncio
import importlib
import math
import sys
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

from music_assistant_models.enums import CrossfadeMode

from music_assistant.controllers.streams.smart_fades.fades import SmartFade
from music_assistant.controllers.streams.smart_fades.filters import (
    FadeInTrimFilter,
    Filter,
    StreamingCrossfadeFilter,
)
from music_assistant.controllers.streams.smart_fades.models import (
    CrossfadeTimingInfo,
    SmartFadeNotApplicable,
)
from music_assistant.controllers.streams.smart_fades.vocal import parse_vocal_probabilities
from music_assistant.helpers.audio import pcm_to_float

if TYPE_CHECKING:
    import logging

    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.media_items import AudioFormat

    from music_assistant.models.audio_analysis import AudioAnalysisData

    type FloatArray = npt.NDArray[np.floating]

# The levels and times below were set by ear on rock and pop endings.
# All levels are relative to the usual level of the track.
ENDING_DROP_DB = 9.0
SILENCE_DROP_DB = 45.0
SILENCE_FLOOR_DB = -75.0  # full scale, for a track that is close to silent itself
MAX_FADE_SECONDS = 2.5
MIN_FADE_SECONDS = 0.05

# a long quiet ending is cut short by this much at most, unless it is hardly audible
MAX_LOST_SECONDS = 8.0
BARELY_AUDIBLE_DROP_DB = 25.0

# a recorded fade-out has nothing left to wait for, so it hands over this soon after the drop
FADE_OUT_KEEP_SECONDS = 2.0
FADE_OUT_FALL_DB = 4.0
FADE_OUT_MAX_RISE_DB = 1.5
COMEBACK_RISE_DB = 4.0
COMEBACK_DROP_DB = 13.0

# a last chord that only rings out can hand over a little before it has dropped all the way
RING_DROP_DB = 5.0
RING_MAX_SECONDS = 5.0
RING_LEAD_SECONDS = 1.0
NEW_NOTE_RISE_DB = 3.0

# a short last hit still echoes at the drop: the next track waits when that is over this soon
ECHO_DROP_DB = 20.0
MAX_ECHO_SECONDS = 0.5

# the next track waits this long at most for a last word to end, when the analysis hears one
# and the music stops within that time
SINGING_PROBABILITY = 0.5
MAX_WORD_SECONDS = 1.0

# a last hit that stands alone in a quiet ending is raised, and rings before the handover
HIT_RISE_DB = 15.0
HIT_FLOOR_DB = -30.0
HIT_RING_SECONDS = 3.5
HIT_MAX_RING_SECONDS = 6.0
HIT_FADE_SECONDS = 4.0
MAX_LIFT_DB = 8.0
MIN_LIFT_DB = 1.0
LIFT_DB_PER_SECOND = 1.0
PEAK_CEILING_DB = -1.0

# the start of the incoming track that is still this far below its usual level leaves a gap after
# an ending that stops, so it plays under that ending instead, up to a maximum
OPENING_DROP_DB = 20.0
MAX_OPENING_SECONDS = 10.0
OPENING_HEARD_SECONDS = 45  # of the incoming track, to tell its usual level

# short enough for a listener who jumps to the end: hearing only the ending mostly puts the usual
# level too low, and then the outgoing track plays on longer instead of being cut
MIN_HEARD_SECONDS = 5.0
HEARD_BLOCK_SECONDS = 0.1

LEVEL_HOP_SECONDS = 0.01
LEVEL_WINDOW_SECONDS = 0.05


class LevelMeter:
    """Measures the usual level of a track while it plays, for a track without an analysis."""

    def __init__(self, pcm_format: AudioFormat) -> None:
        """
        Initialize LevelMeter.

        :param pcm_format: Audio format of the chunks.
        """
        self._content_type = pcm_format.content_type
        self._block_samples = (
            int(HEARD_BLOCK_SECONDS * pcm_format.sample_rate) * pcm_format.channels
        )
        self._block_size = self._block_samples * pcm_format.bit_depth // 8
        self._pending = bytearray()
        self._levels: list[float] = []

    @classmethod
    async def create(cls, mode: CrossfadeMode, pcm_format: AudioFormat) -> LevelMeter | None:
        """
        Return a meter for a track that fades out in a mode that needs one, None otherwise.

        :param mode: Crossfade mode of the fade out of the track.
        :param pcm_format: Audio format of the chunks.
        """
        if mode != CrossfadeMode.RADIO_DJ_MIX:
            return None
        # load numpy off the event loop, before the first chunk needs it
        if "numpy" not in sys.modules:
            await asyncio.to_thread(importlib.import_module, "numpy")
        return cls(pcm_format)

    def add(self, chunk: bytes) -> None:
        """
        Measure a chunk of the track.

        :param chunk: PCM audio, of any length.
        """
        # numpy is imported inside the functions here to keep it off the server startup path
        import numpy as np  # noqa: PLC0415

        self._pending.extend(chunk)
        size = len(self._pending) // self._block_size * self._block_size
        if not size:
            return
        samples = pcm_to_float(bytes(self._pending[:size]), self._content_type)
        del self._pending[:size]
        blocks = samples.reshape(-1, self._block_samples)
        power = np.einsum("ij,ij->i", blocks, blocks) / self._block_samples
        self._levels.extend((10.0 * np.log10(power + 1e-12)).tolist())

    @property
    def usual_level(self) -> float | None:
        """Return the usual level in dB, None when too little of the track was heard."""
        import numpy as np  # noqa: PLC0415

        if len(self._levels) * HEARD_BLOCK_SECONDS < MIN_HEARD_SECONDS:
            return None
        return float(np.percentile(self._levels, 60))


@dataclass(frozen=True, slots=True)
class LevelCurve:
    """Short-term levels of a track's tail in dB, with the moment each window ends."""

    times: FloatArray
    levels: FloatArray

    def last_time_above(self, level: float) -> float:
        """
        Return the last moment the tail is louder than a level, 0 when it never is.

        :param level: The level in dB.
        """
        import numpy as np  # noqa: PLC0415

        above = np.nonzero(self.levels > level)[0]
        return float(self.times[above[-1]]) if len(above) else 0.0


@dataclass(frozen=True, slots=True)
class Lift:
    """A gain that rises slowly from 0 dB between two moments of the tail and then holds."""

    start: float
    end: float
    gain_db: float


@dataclass(frozen=True, slots=True)
class Handover:
    """When the next track starts and how long the outgoing one fades under it, in seconds."""

    start: float
    fade_duration: float
    lift: Lift | None = None
    # the outgoing track is loud until the next one starts
    stops: bool = False


class LiftFilter(Filter):
    """Filter that raises the quiet ending of the outgoing track."""

    output_fadeout_label: str = "fadeout_lift"
    output_fadein_label: str = "fadein_lift"

    def __init__(self, logger: logging.Logger, lift: Lift) -> None:
        """
        Initialize lift filter.

        :param logger: Logger for debug output.
        :param lift: The gain to apply to the outgoing track.
        """
        self.lift = lift
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Raise the outgoing track, leave the incoming one alone."""
        lift = self.lift
        progress = f"clip((t-{lift.start:.3f})/{lift.end - lift.start:.3f}\\,0\\,1)"
        # the gain is set once per frame, so short frames keep each step inaudible
        return [
            f"{input_fadeout_label}asetnsamples=n=1024:p=0,volume=eval=frame:precision=float:"
            f"volume='pow(10\\,{lift.gain_db:.3f}*{progress}/20)'[{self.output_fadeout_label}]",
            f"{input_fadein_label}anull[{self.output_fadein_label}]",  # codespell:ignore anull
        ]

    def __repr__(self) -> str:
        """Return string representation of LiftFilter."""
        return f"Lift({self.lift.gain_db:.1f}dB at {self.lift.end:.2f}s)"


class RadioDJFade(SmartFade):
    """Fade that starts the next track at full level where the outgoing one has ended."""

    def __init__(
        self,
        logger: logging.Logger,
        fade_out_data: bytes,
        fade_out_analysis: AudioAnalysisData | None,
        fade_in_analysis: AudioAnalysisData | None,
        fade_out_heard_level: float | None,
        fade_in_opening: float = 0.0,
    ) -> None:
        """
        Initialize RadioDJFade.

        :param logger: Logger for debug output.
        :param fade_out_data: PCM buffer of the outgoing track's tail.
        :param fade_out_analysis: Analysis data for the outgoing track, if there is any.
        :param fade_in_analysis: Analysis data for the incoming track, if there is any.
        :param fade_out_heard_level: Usual level in dB of the outgoing track, measured while it
            played. It is only used when the analysis does not tell the level.
        :param fade_in_opening: Seconds the incoming track takes to be heard well.
        """
        super().__init__(logger)
        self.fade_out_data = fade_out_data
        self.fade_out_analysis = fade_out_analysis
        self.fade_in_analysis = fade_in_analysis
        self.fade_out_heard_level = fade_out_heard_level
        self.fade_in_opening = fade_in_opening

    def build(
        self, fade_out_bytes_len: int, fade_in_bytes_len: int, pcm_format: AudioFormat
    ) -> None:
        """
        Build the filter chain and assign ``self.timing_info``.

        Measures the whole outgoing tail, so call it from a thread.

        :param fade_out_bytes_len: Length in bytes of the outgoing track's tail buffer.
        :param fade_in_bytes_len: Length in bytes of the incoming track's head buffer.
        :param pcm_format: Audio format of both input buffers.
        :raises SmartFadeNotApplicable: When the tail gives no answer.
        """
        handover = plan_handover(
            self.fade_out_data, pcm_format, self.fade_out_analysis, self.fade_out_heard_level
        )
        rate = pcm_format.sample_rate
        tail_duration = fade_out_bytes_len / pcm_format.pcm_sample_size
        head_duration = fade_in_bytes_len / pcm_format.pcm_sample_size
        silence = leading_silence(self.fade_in_analysis) if self.fade_in_analysis else 0.0
        trim = min(silence, max(0.0, head_duration - 1.0))
        fade_duration = min(handover.fade_duration, tail_duration, head_duration - trim)
        start = min(handover.start, tail_duration - fade_duration)
        # a near-silent opening plays under an ending that stops, it would be a gap after it
        opening = min(self.fade_in_opening - trim, start, head_duration - trim - fade_duration)
        opening = max(0.0, opening) if handover.stops else 0.0
        fade_samples, opening_samples = int(fade_duration * rate), int(opening * rate)
        if fade_samples < 1:
            raise SmartFadeNotApplicable("not enough incoming audio")
        start_samples = int(start * rate) - opening_samples
        overlap_samples = opening_samples + fade_samples
        self.filters = [FadeInTrimFilter(self.logger, trim)] if trim else []
        if handover.lift:
            self.filters.append(LiftFilter(self.logger, handover.lift))
        self.filters.append(
            StreamingCrossfadeFilter(
                self.logger,
                overlap_samples,
                pre_crossfade_samples=start_samples,
                fadeout_delay_samples=opening_samples,
                fadeout_curve="tri",
                fadein_curve="nofade",
            )
        )
        self.timing_info = CrossfadeTimingInfo(
            pre_crossfade_duration=start_samples / rate,
            crossfade_duration=overlap_samples / rate,
            fadein_trimmed_duration=trim,
            post_crossfade_duration=max(0.0, head_duration - trim - overlap_samples / rate),
        )


def plan_handover(
    fade_out_data: bytes,
    pcm_format: AudioFormat,
    analysis: AudioAnalysisData | None,
    heard_level: float | None,
) -> Handover:
    """
    Decide where the outgoing track hands over to the next one.

    :param fade_out_data: PCM buffer of the outgoing track's tail.
    :param pcm_format: Audio format of the buffer.
    :param analysis: Analysis data for the outgoing track, if there is any.
    :param heard_level: Usual level in dB measured while the track played, for when the analysis
        does not tell it.
    :raises SmartFadeNotApplicable: When the tail or the usual level gives no answer.
    """
    import numpy as np  # noqa: PLC0415

    try:
        samples = pcm_to_float(fade_out_data, pcm_format.content_type)
    except (KeyError, ValueError) as err:
        raise SmartFadeNotApplicable(f"cannot read the outgoing tail: {err}") from err
    samples = samples.reshape(-1, pcm_format.channels)
    curve = _measure_levels(samples, pcm_format.sample_rate)
    tail_duration = len(samples) / pcm_format.sample_rate
    usual = _stored_usual_level(analysis, curve, tail_duration) if analysis else None
    if usual is None:
        usual = heard_level
    if usual is None:
        raise SmartFadeNotApplicable("the usual level of the outgoing track is not known")
    end = curve.last_time_above(max(usual - SILENCE_DROP_DB, SILENCE_FLOOR_DB))
    if not end:
        raise SmartFadeNotApplicable("outgoing tail is silent")
    drop = _skip_ringing(curve, usual, curve.last_time_above(usual - ENDING_DROP_DB))
    if hit := _find_last_hit(curve, usual, drop + 1.0, end - 1.0):
        peak = float(np.abs(samples[int(drop * pcm_format.sample_rate) :]).max())
        return _let_ring(curve, usual, hit, drop, end, peak)
    barely_audible = curve.last_time_above(usual - BARELY_AUDIBLE_DROP_DB)
    start = max(drop, min(barely_audible, end - MAX_LOST_SECONDS))
    if start > drop + FADE_OUT_KEEP_SECONDS and _is_fade_out(curve, usual, drop, start):
        start = drop + FADE_OUT_KEEP_SECONDS
    stops = start <= drop + 1.0
    faded = curve.last_time_above(usual - ECHO_DROP_DB)
    if stops and faded - start <= MAX_ECHO_SECONDS:
        start = max(start, faded)
    # a singer in a recorded fade-out goes on past any handover, so only a quick end is waited for
    ends_quickly = faded - curve.last_time_above(usual - ENDING_DROP_DB) <= MAX_WORD_SECONDS
    if stops and ends_quickly and analysis:
        start = max(start, min(_finish_word(analysis, start, tail_duration), faded))
    fade_duration = min(max(end - start, MIN_FADE_SECONDS), MAX_FADE_SECONDS)
    return Handover(start, fade_duration, stops=stops)


def opening_duration(data: bytes, pcm_format: AudioFormat) -> float:
    """
    Return how many seconds a track takes to be heard well, 0 when that is not known.

    :param data: PCM audio from the start of the track.
    :param pcm_format: Audio format of the data.
    """
    import numpy as np  # noqa: PLC0415

    try:
        samples = pcm_to_float(data, pcm_format.content_type)
    except KeyError, ValueError:
        return 0.0
    curve = _measure_levels(samples.reshape(-1, pcm_format.channels), pcm_format.sample_rate)
    if not len(curve.levels):
        return 0.0
    heard = curve.levels > np.percentile(curve.levels, 60) - OPENING_DROP_DB
    first = float(curve.times[np.argmax(heard)]) - LEVEL_WINDOW_SECONDS
    return min(max(0.0, first), MAX_OPENING_SECONDS)


def leading_silence(analysis: AudioAnalysisData) -> float:
    """
    Return how many seconds of silence can be cut off the start of a track.

    :param analysis: Analysis data for the track.
    """
    import numpy as np  # noqa: PLC0415

    if not analysis.rms_energy or not analysis.duration:
        return 0.0
    levels = _to_db(np.asarray(analysis.rms_energy, dtype=np.float64))
    audible = np.nonzero(levels > np.percentile(levels, 60) - SILENCE_DROP_DB)[0]
    if not len(audible):
        return 0.0
    # the stored curve is coarse: two bins of margin keep the first note whole
    return float(max(0, audible[0] - 2) * analysis.duration / len(levels))


def _measure_levels(samples: npt.NDArray[np.float32], rate: int) -> LevelCurve:
    """Return the short-term levels of samples in frames of all channels."""
    import numpy as np  # noqa: PLC0415

    power = (samples.astype(np.float64) ** 2).mean(axis=1)
    total = np.concatenate(([0.0], np.cumsum(power)))
    window = int(LEVEL_WINDOW_SECONDS * rate)
    ends = np.arange(window, len(total), int(LEVEL_HOP_SECONDS * rate))
    levels = 10.0 * np.log10((total[ends] - total[ends - window]) / window + 1e-12)
    return LevelCurve(ends / rate, levels)


def _stored_usual_level(
    analysis: AudioAnalysisData, curve: LevelCurve, tail_duration: float
) -> float | None:
    """
    Return the usual level of a track from its stored analysis, None when that can not tell.

    It is on the scale of the measured tail.

    :param analysis: Analysis data for the track.
    :param curve: Measured levels of its tail.
    :param tail_duration: Length of the tail in seconds.
    """
    import numpy as np  # noqa: PLC0415

    if not analysis.rms_energy or not analysis.duration:
        return None
    stored = _to_db(np.asarray(analysis.rms_energy, dtype=np.float64))
    if not np.isfinite(stored).all():
        return None  # damaged
    # the stored curve covers the whole track but has a scale of its own: the bins that
    # lie in the tail give the offset between the two
    bin_duration = analysis.duration / len(stored)
    tail_start = analysis.duration - tail_duration
    power = 10.0 ** (curve.levels / 10.0)
    in_tail: list[tuple[float, float]] = []
    for index in range(max(0, int(tail_start / bin_duration) + 2), len(stored) - 1):
        left = index * bin_duration - tail_start
        inside = (curve.times > left) & (curve.times <= left + bin_duration + LEVEL_WINDOW_SECONDS)
        if inside.any():
            measured = 10.0 * np.log10(power[inside].mean())
            in_tail.append((float(stored[index]), float(measured - stored[index])))
    if len(in_tail) < 10:
        return None  # of another version of the track, or cut short
    # quiet bins are the least exact
    loudest = sorted(in_tail)[-max(10, len(in_tail) // 3) :]
    return float(np.percentile(stored, 60) + np.median([offset for _, offset in loudest]))


def _skip_ringing(curve: LevelCurve, usual: float, drop: float) -> float:
    """Return the moment of the drop, moved forward when only a last chord rings before it."""
    import numpy as np  # noqa: PLC0415

    ring = (curve.times > curve.last_time_above(usual - RING_DROP_DB)) & (curve.times <= drop)
    if not 0 < ring.sum() * LEVEL_HOP_SECONDS <= RING_MAX_SECONDS:
        return drop
    # averaged over 0.1 s, so the beating of a distorted chord is not taken for a new note
    average = 10.0 * np.log10(np.convolve(10.0 ** (curve.levels / 10.0), np.ones(10) / 10, "same"))
    index = np.nonzero(ring)[0]
    if (average[index] - average[np.maximum(index - 10, 0)]).max() >= NEW_NOTE_RISE_DB:
        return drop
    return max(float(curve.times[index[0]]), drop - RING_LEAD_SECONDS)


def _finish_word(analysis: AudioAnalysisData, start: float, tail_duration: float) -> float:
    """Return the start, delayed to the end of a word that is still being sung there."""
    timeline = parse_vocal_probabilities(analysis)
    if timeline is None or not analysis.duration:
        return start
    bin_duration = timeline.frame_duration
    tail_start = analysis.duration - tail_duration
    first = max(0, int((tail_start + start) / bin_duration))
    latest = start + MAX_WORD_SECONDS
    for index, probability in enumerate(timeline.probabilities[first:], first):
        if probability < SINGING_PROBABILITY:
            return min(max(start, index * bin_duration - tail_start), latest)
    return latest


def _find_last_hit(
    curve: LevelCurve, usual: float, earliest: float, latest: float
) -> tuple[float, float] | None:
    """
    Find a last hit that stands alone in a quiet ending, such as a closing gong.

    :param curve: Measured levels of the tail.
    :param usual: Usual level of the track.
    :param earliest: First moment the hit can start.
    :param latest: Last moment the hit can start.
    :return: Moment of the hit and its level against the usual one, None without a hit.
    """
    import numpy as np  # noqa: PLC0415

    times, levels = curve.times, curve.levels - usual
    steps = levels[5:] - levels[:-5]
    hits: list[tuple[float, float, float]] = []
    for i in np.nonzero(steps > 3.0)[0]:
        # a hit starts at the steepest moment of its surroundings
        nearby = slice(max(0, i - 20), i + 21)
        if not earliest <= times[i] <= latest or steps[i] < steps[nearby].max() or i < 50:
            continue
        peak = i + int(np.argmax(levels[i : i + 35]))
        rise = float(levels[peak] - np.median(levels[i - 50 : i - 8]))
        # a click is over by then, a hit still rings
        rings = float(np.median(levels[peak + 30 : peak + 80])) > HIT_FLOOR_DB
        hits.append((float(times[i]), float(levels[peak]), rise if rings else 0.0))
    big = [hit for hit in hits if hit[2] >= HIT_RISE_DB]
    if not big:
        return None
    when, level, _ = big[-1]
    if any(time > when + 0.4 and other > level - 6.0 for time, other, _ in hits):
        return None  # the music goes on after it
    if any(time < when - 0.4 and other > level - 6.0 for time, other, _ in big):
        return None  # one of a series, such as the beats of a drum loop
    return when, level


def _let_ring(
    curve: LevelCurve, usual: float, hit: tuple[float, float], drop: float, end: float, peak: float
) -> Handover:
    """
    Return the handover after a last hit that has rung out, with the lift that leads up to it.

    :param curve: Measured levels of the tail.
    :param usual: Usual level of the track.
    :param hit: Moment of the hit and its level against the usual one.
    :param drop: Moment the ending turned quiet.
    :param end: Moment the tail turns silent.
    :param peak: Highest sample after the drop.
    """
    when, level = hit
    rung_out = curve.last_time_above(usual + level - ENDING_DROP_DB)
    start = min(max(rung_out, when + HIT_RING_SECONDS), when + HIT_MAX_RING_SECONDS, end)
    fade_duration = min(max(end - start, MIN_FADE_SECONDS), HIT_FADE_SECONDS)
    # the gain stays under the measured peak, so the lift needs no limiter
    gain_db = min(
        MAX_LIFT_DB,
        -level - 6.0,
        (when - drop) * LIFT_DB_PER_SECOND,
        PEAK_CEILING_DB - 20.0 * math.log10(peak),
    )
    lift = Lift(drop, when - 0.3, gain_db) if gain_db >= MIN_LIFT_DB else None
    return Handover(start, fade_duration, lift)


def _is_fade_out(curve: LevelCurve, usual: float, drop: float, start: float) -> bool:
    """Return whether the ending only gets quieter, unlike a coda or a false ending."""
    import numpy as np  # noqa: PLC0415

    ending = curve.levels[curve.times > drop] - usual
    second = round(1.0 / LEVEL_HOP_SECONDS)
    seconds = np.median(np.lib.stride_tricks.sliding_window_view(ending, second)[::10], axis=1)
    comes_back = seconds > np.minimum.accumulate(seconds) + COMEBACK_RISE_DB
    if (comes_back & (seconds > -COMEBACK_DROP_DB)).any():
        return False
    until_start = ending[: round((start - drop) / LEVEL_HOP_SECONDS)]
    quarters = [float(np.median(part)) for part in np.array_split(until_start, 4)]
    return quarters[-1] <= quarters[0] - FADE_OUT_FALL_DB and all(
        after < before + FADE_OUT_MAX_RISE_DB for before, after in pairwise(quarters)
    )


def _to_db(amplitude: FloatArray) -> FloatArray:
    """Return amplitudes in dB."""
    import numpy as np  # noqa: PLC0415

    level: FloatArray = 20.0 * np.log10(np.maximum(amplitude, 1e-6))
    return level
