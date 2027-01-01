"""Smart Fades - Ending fade: the next track starts where the outgoing one drops at its end."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.controllers.streams.smart_fades.fades import SmartFade
from music_assistant.controllers.streams.smart_fades.models import (
    FadeOutTrim,
    SmartFadeNotApplicable,
    TransitionPlan,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.renderer import TransitionRenderer
from music_assistant.helpers.audio import pcm_to_float

if TYPE_CHECKING:
    import logging

    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.media_items import AudioFormat

# How far below its usual level a track has dropped, and is no longer heard under the next one
DROP_DB = 9.0
UNHEARD_DB = 25.0
# Anything below this level is silence, whatever the usual level of the track
SILENCE_DB = -60.0
# The most of a quiet outro that plays under the next track
MAX_OVERLAP_SECONDS = 8.0
# The shortest overlap that hands over without a click
MIN_OVERLAP_SECONDS = 0.1
# How long the next track waits for the last word. A singer who goes on for longer than this
# after the drop does so in a recorded fade-out, which has no last word to wait for
MAX_VOCAL_WAIT_SECONDS = 2.0

# levels are measured over the last 50 ms, about every 10 ms
_HOPS_PER_SECOND = 100
_WINDOW_HOPS = 5


class EndingFade(SmartFade):
    """
    Start the next track at its own full level where the outgoing track drops at its end.

    The outgoing track plays out as it was recorded and fades away under the next one.
    """

    def __init__(
        self, logger: logging.Logger, start: float, end: float, lead_in: float = 0.0
    ) -> None:
        """
        Initialize EndingFade.

        :param logger: Logger for debug output.
        :param start: Second of the outgoing tail at which the next track starts.
        :param end: Second of the outgoing tail at which the outgoing track has faded away.
        :param lead_in: Seconds to skip at the start of the next track.
        """
        super().__init__(logger)
        self.start = start
        self.end = end
        self.lead_in = lead_in

    def build(
        self,
        fade_out_bytes_len: int,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
    ) -> None:
        """Build the filter chain and assign ``self.timing_info``."""
        fade_out_seconds = fade_out_bytes_len / pcm_format.pcm_sample_size
        plan = TransitionPlan(
            tier=TransitionTier.QUICK_FADE,
            style=TransitionStyle.SEGUE,
            fade_out_window=self.end,
            crossfade_duration=self.end - self.start,
            fadeout_trim=FadeOutTrim(self.end, trimmed_seconds=fade_out_seconds - self.end),
            fadein_trim_start=self.lead_in or None,
            fadein_curve="nofade",
        )
        self.filters, self.timing_info = TransitionRenderer(self.logger).render(
            plan, pcm_format, fade_in_bytes_len
        )


def find_ending(
    tail: bytes, pcm_format: AudioFormat, loudness: float | None, vocal_end: float = 0.0
) -> tuple[float, float]:
    """
    Return where the next track can start in the tail of a track, and where the tail has ended.

    This is blocking work for a thread.

    :param tail: PCM audio of the end of the track.
    :param pcm_format: Audio format of the tail.
    :param loudness: Loudness in LUFS the whole track plays at, if known.
    :param vocal_end: Second of the tail at which the last sung word ends, if known.
    :return: Both moments in seconds of the tail.
    :raises SmartFadeNotApplicable: When the tail holds no audio that is heard.
    """
    import numpy as np  # noqa: PLC0415

    levels, hop_seconds = _measure_levels(tail, pcm_format)
    heard = levels[levels > SILENCE_DB]
    if not len(heard) or (loudness is not None and heard.max() <= loudness - UNHEARD_DB):
        raise SmartFadeNotApplicable("the outgoing tail is silent")
    usual, loudest = np.percentile(heard, (60, 95))
    # a tail that never comes near the loudness plays another edition than the one measured
    if loudness is not None and loudest > loudness - DROP_DB:
        usual = max(usual, loudness)

    def _last_above(level: float) -> float:
        above = np.nonzero(levels > level)[0]
        return float(above[-1] + 1) * hop_seconds

    end = _last_above(max(SILENCE_DB, usual - UNHEARD_DB))
    start = max(_last_above(usual - DROP_DB), end - MAX_OVERLAP_SECONDS)
    if start < vocal_end <= start + MAX_VOCAL_WAIT_SECONDS:
        start = vocal_end
        # a word can be softer than what is heard under the next track, and still plays out
        end = min(max(end, start + MIN_OVERLAP_SECONDS), len(levels) * hop_seconds)
    return max(0.0, min(start, end - MIN_OVERLAP_SECONDS)), end


def leading_silence(head: bytes, pcm_format: AudioFormat) -> float:
    """
    Return how many seconds of silence PCM audio starts with, its whole length if it is silent.

    This is blocking work for a thread.

    :param head: The PCM audio.
    :param pcm_format: Audio format of the audio.
    """
    import numpy as np  # noqa: PLC0415

    levels, hop_seconds = _measure_levels(head, pcm_format)
    heard = np.nonzero(levels > SILENCE_DB)[0]
    if not len(heard):
        return len(head) / pcm_format.pcm_sample_size
    return float(heard[0]) * hop_seconds


def _measure_levels(pcm: bytes, pcm_format: AudioFormat) -> tuple[npt.NDArray[np.float64], float]:
    """
    Return the level of PCM audio over time in dB, on the scale of its loudness in LUFS.

    :param pcm: The PCM audio.
    :param pcm_format: Audio format of the audio.
    :return: The levels, and the seconds from one level to the next.
    """
    import numpy as np  # noqa: PLC0415

    samples = pcm_to_float(pcm, pcm_format.content_type)
    hop_frames = pcm_format.sample_rate // _HOPS_PER_SECOND
    hop_samples = hop_frames * pcm_format.channels
    hops = samples[: len(samples) // hop_samples * hop_samples].reshape(-1, hop_samples)
    # like a loudness measurement, this adds the power of the channels up
    power = np.einsum("ij,ij->i", hops, hops, dtype=np.float64) / hop_frames
    windowed = np.convolve(power, np.full(_WINDOW_HOPS, 1 / _WINDOW_HOPS))[: len(power)]
    levels: npt.NDArray[np.float64] = 10.0 * np.log10(windowed + 1e-12)
    return levels, hop_frames / pcm_format.sample_rate
