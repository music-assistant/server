"""Numeric helpers of room correction test signals."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import numpy as np
import soundfile
from scipy import signal

if TYPE_CHECKING:
    import numpy.typing as npt


def write_wav(path: str, audio: npt.NDArray[Any], sample_rate: int, subtype: str = "FLOAT") -> None:
    """
    Write audio to a WAV file (blocking).

    :raises OSError: When the file cannot be written.
    """
    try:
        soundfile.write(path, audio, sample_rate, subtype=subtype, format="WAV")
    except soundfile.LibsndfileError as err:
        raise OSError(f"Could not write {path}: {err}") from err


def resampled(
    audio: npt.NDArray[np.float32], sample_rate: int, new_rate: int
) -> npt.NDArray[np.float32]:
    """Return audio at another sample rate, one column per channel (blocking)."""
    divisor = math.gcd(sample_rate, new_rate)
    return np.asarray(
        signal.resample_poly(audio, new_rate // divisor, sample_rate // divisor, axis=0),
        dtype=np.float32,
    )
