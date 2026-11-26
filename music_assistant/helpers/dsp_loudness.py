"""The DSP loudness filter: the bass a player adds as its volume drops below a reference."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Final

from music_assistant_models.dsp import LoudnessFilter

from music_assistant.helpers.dsp import get_dsp_filter

if TYPE_CHECKING:
    from music_assistant_models.audio_processing import AudioDSPDetails
    from music_assistant_models.dsp import DSPConfig

# the half-gain point of ffmpeg's one-pole shelf is its frequency
LOUDNESS_SHELF_HZ: Final = 170
LOUDNESS_MAX_BASS_DB: Final = 8.0
# 0.4 dB of bass per dB of level below the reference
LOUDNESS_FULL_AT_DB: Final = 20.0
LOUDNESS_DEFAULT_REFERENCE: Final = 40
LOUDNESS_REFERENCE_RANGE: Final = (20, 70)
# dB per tenfold volume: half the slider is 10 dB quieter
VOLUME_DB_PER_DECADE: Final = 33.0


def is_loudness_on(dsp: DSPConfig) -> bool:
    """Return whether a DSP config plays loudness: its loudness filter and the DSP are on."""
    loudness = get_dsp_filter(dsp, LoudnessFilter)
    return dsp.enabled and loudness is not None and loudness.enabled


def plays_loudness(dsp: AudioDSPDetails) -> bool:
    """Return whether the DSP details of an output list a loudness filter, which it then plays."""
    return any(isinstance(f, LoudnessFilter) for f in dsp.filters)


def loudness_bass_db(volume: int, reference: int) -> float:
    """
    Return the bass boost of loudness at a volume, 0 at or above the reference.

    :param volume: The player's volume, 0 to 100.
    :param reference: The volume that plays without a boost.
    """
    if volume >= reference:
        return 0.0
    if volume <= 0:
        return LOUDNESS_MAX_BASS_DB
    below_db = VOLUME_DB_PER_DECADE * math.log10(reference / volume)
    return round(
        min(LOUDNESS_MAX_BASS_DB, below_db * LOUDNESS_MAX_BASS_DB / LOUDNESS_FULL_AT_DB), 1
    )


def loudness_params(bass_db: float) -> list[str]:
    """Return the FFmpeg filters that add a bass boost under a cut that fits the largest boost."""
    return [f"bass=g={bass_db}:f={LOUDNESS_SHELF_HZ}:p=1", f"volume={-LOUDNESS_MAX_BASS_DB}dB"]


def initial_reference_volume(volume: int | None) -> int | None:
    """
    Return the reference volume loudness starts with when it is switched on.

    :param volume: The player's volume now.
    """
    if volume is None:
        return None
    low, high = LOUDNESS_REFERENCE_RANGE
    return min(high, max(low, volume))
