"""Smart Fades - How loud a part of a track is over time."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.helpers.audio import pcm_to_float

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.media_items import AudioFormat

# How far below its usual level a track has dropped
DROP_DB = 9.0
# How far below its usual level a track is no longer heard under the next one
UNHEARD_DB = 25.0
# Anything below this level is silence, whatever the usual level of the track
SILENCE_DB = -60.0

# levels are measured over the last 50 ms, about every 10 ms
_HOPS_PER_SECOND = 100
_WINDOW_HOPS = 5


def measure_levels(pcm: bytes, pcm_format: AudioFormat) -> tuple[npt.NDArray[np.float64], float]:
    """
    Return the level of PCM audio over time in dB, on the scale of its loudness in LUFS.

    This is blocking work for a thread.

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


def usual_level(levels: npt.NDArray[np.float64], loudness: float | None) -> float | None:
    """
    Return the level a track usually plays at, or None when its tail is silent.

    :param levels: The levels of the tail of the track.
    :param loudness: Loudness in LUFS the whole track plays at, if known.
    """
    import numpy as np  # noqa: PLC0415

    heard = levels[levels > SILENCE_DB]
    if not len(heard):
        return None
    usual, loudest = np.percentile(heard, (60, 95))
    # a tail that never comes near the loudness plays another edition than the one measured
    if loudness is not None and loudest > loudness - DROP_DB:
        usual = max(usual, loudness)
    return float(usual)


def last_above(levels: npt.NDArray[np.float64], level: float) -> int:
    """Return how many of the levels there are up to the last one above a level, 0 without one."""
    import numpy as np  # noqa: PLC0415

    above = np.nonzero(levels > level)[0]
    return int(above[-1]) + 1 if len(above) else 0
