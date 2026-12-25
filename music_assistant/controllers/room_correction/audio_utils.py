"""Numeric helpers of room correction: responses, loudness and WAV files."""

from __future__ import annotations

import io
import math
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import soundfile
from scipy import signal

from music_assistant.helpers.dsp import biquad_coefficients

from .constants import (
    K_WEIGHTING_48K,
    LOUDNESS_MATCH_HIGH_HZ,
    LOUDNESS_MATCH_LOW_HZ,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    import numpy.typing as npt

    from music_assistant.helpers.room_correction.models import PEQBand

# the PEQ taps grow until their tail has decayed this far below their peak
PEQ_TAPS_MIN = 4096
PEQ_TAPS_MAX = 2**19
PEQ_TAPS_TAIL = 1e-6


def biquad_response_db(
    band_type: str,
    frequency: float,
    gain_db: float,
    q: float,
    freqs: npt.NDArray[np.float64],
    sample_rate: int,
) -> npt.NDArray[np.float64]:
    """
    Return the magnitude response of one parametric EQ band as the DSP chain applies it.

    :param band_type: A `ParametricEQBandType` value: peak, low_shelf or high_shelf.
    :param frequency: Center or corner frequency in Hz.
    :param gain_db: Gain of the band in dB.
    :param q: Q factor of the band.
    :param freqs: Frequencies to evaluate the response at.
    :param sample_rate: Sample rate the filter runs at.
    """
    b, den = biquad_coefficients(band_type, frequency, gain_db, q, sample_rate)
    _, response = signal.freqz(b, den, worN=freqs, fs=sample_rate)
    magnitude_db: npt.NDArray[np.float64] = 20 * np.log10(np.maximum(np.abs(response), 1e-12))
    return magnitude_db


def peq_response_db(
    bands: list[PEQBand],
    preamp_db: float,
    channel: str,
    freqs: npt.NDArray[np.float64],
    sample_rate: int,
) -> npt.NDArray[np.float64]:
    """
    Return the response of a set of PEQ bands on one channel, preamp included.

    :param bands: The bands.
    :param preamp_db: Preamp of the PEQ filter in dB.
    :param channel: The channel to evaluate (bands on ALL apply to every channel).
    :param freqs: Frequencies to evaluate the response at.
    :param sample_rate: Sample rate the filter runs at.
    """
    response = np.full(len(freqs), preamp_db, dtype=np.float64)
    for band in bands:
        if band.channel not in ("ALL", channel):
            continue
        response += biquad_response_db(
            band.type, band.frequency, band.gain, band.q, freqs, sample_rate
        )
    return response


def peq_taps(
    bands: list[PEQBand],
    preamp_db: float,
    channel_gain_db: dict[str, float],
    channels: list[str],
    sample_rate: int,
) -> npt.NDArray[np.float64]:
    """
    Return the impulse response of a set of PEQ bands, one column per channel.

    :param bands: The bands.
    :param preamp_db: Preamp of every channel in dB.
    :param channel_gain_db: Extra preamp per channel in dB.
    :param channels: The channels, ALL for one column that plays on every speaker.
    :param sample_rate: Sample rate of the taps.
    """
    length = PEQ_TAPS_MIN
    while True:
        impulse = np.zeros(length)
        impulse[0] = 1.0
        columns = []
        for channel in channels:
            response = impulse * 10 ** ((preamp_db + channel_gain_db.get(channel, 0.0)) / 20)
            for band in bands:
                if band.channel in ("ALL", channel):
                    b, den = biquad_coefficients(
                        band.type, band.frequency, band.gain, band.q, sample_rate
                    )
                    response = signal.lfilter(b, den, response)
            columns.append(response)
        taps: npt.NDArray[np.float64] = np.column_stack(columns)
        tail = np.max(np.abs(taps[-length // 8 :]))
        if tail <= PEQ_TAPS_TAIL * np.max(np.abs(taps)) or length >= PEQ_TAPS_MAX:
            return taps
        length *= 2


def delayed_taps(
    taps: npt.NDArray[np.float64], delays_s: list[float], sample_rate: int
) -> npt.NDArray[np.float64]:
    """
    Return taps with each channel held back by its delay, rounded to whole samples.

    :param taps: One column per speaker.
    :param delays_s: The delay of each column in seconds.
    :param sample_rate: Sample rate of the taps.
    """
    shifts = [round(delay * sample_rate) for delay in delays_s]
    out = np.zeros((len(taps) + max(shifts), taps.shape[1]))
    for column, shift in enumerate(shifts):
        out[shift : shift + len(taps), column] = taps[:, column]
    return out


def true_stereo_taps(
    correction: npt.NDArray[np.float64], cross_feed: npt.NDArray[np.float64]
) -> npt.NDArray[np.float64]:
    """
    Return a correction followed by a cross-feed as one set of true stereo taps.

    :param correction: One column for both speakers, or one per speaker.
    :param cross_feed: True stereo taps: FL to FL, FR to FR, FR to FL and FL to FR.
    """
    left, right = correction[:, 0], correction[:, -1]
    taps: npt.NDArray[np.float64] = np.column_stack(
        [
            signal.convolve(source, cross_feed[:, path])
            for path, source in enumerate((left, right, right, left))
        ]
    )
    return taps


def fir_response_db(
    taps: npt.NDArray[np.float64], freqs: npt.NDArray[np.float64], sample_rate: int
) -> npt.NDArray[np.float64]:
    """Return the magnitude response of one channel of an FIR filter."""
    _, response = signal.freqz(taps, worN=freqs, fs=sample_rate)
    magnitude_db: npt.NDArray[np.float64] = 20 * np.log10(np.maximum(np.abs(response), 1e-12))
    return magnitude_db


def perceived_level_db(curve_db: npt.ArrayLike, freqs: npt.ArrayLike) -> float:
    """
    Return the loudness of a response as heard on music.

    The power of the response is K-weighted (ITU-R BS.1770) and averaged from 20 Hz to 20 kHz
    with equal weight per octave, as pink noise plays it. A flat response reads 0 dB.

    :param curve_db: Response in dB.
    :param freqs: Frequencies of the response in Hz, ascending.
    """
    freq_array = np.asarray(freqs, dtype=np.float64)
    k_weighting = np.ones(len(freq_array))
    for b, a in K_WEIGHTING_48K:
        k_weighting *= np.abs(signal.freqz(b, a, worN=freq_array, fs=48000)[1]) ** 2
    weights = np.gradient(np.log2(freq_array)) * k_weighting
    weights[(freq_array < LOUDNESS_MATCH_LOW_HZ) | (freq_array > LOUDNESS_MATCH_HIGH_HZ)] = 0.0
    power = 10 ** (np.asarray(curve_db, dtype=np.float64) / 10)
    return float(10 * np.log10(np.sum(power * weights) / np.sum(weights)))


def variant_level_db(freqs: npt.ArrayLike, curves: Mapping[str, npt.ArrayLike]) -> float:
    """
    Return the loudness of a variant over all channels.

    :param freqs: The frequencies of the curves in Hz, ascending.
    :param curves: The response of the variant per channel.
    """
    levels = [perceived_level_db(curve, freqs) for curve in curves.values()]
    return float(10 * np.log10(np.mean(10 ** (np.asarray(levels) / 10))))


def wav_bytes(audio: npt.NDArray[Any], sample_rate: int, subtype: str = "FLOAT") -> bytes:
    """Return audio of shape (n_samples, n_channels) or (n_samples,) as WAV file contents."""
    buffer = io.BytesIO()
    soundfile.write(buffer, audio, sample_rate, subtype=subtype, format="WAV")
    return buffer.getvalue()


def write_wav(path: str, audio: npt.NDArray[Any], sample_rate: int, subtype: str = "FLOAT") -> None:
    """
    Write audio to a WAV file (blocking).

    :raises OSError: When the file cannot be written.
    """
    try:
        soundfile.write(path, audio, sample_rate, subtype=subtype, format="WAV")
    except soundfile.LibsndfileError as err:
        raise OSError(f"Could not write {path}: {err}") from err


def write_flac(path: str, audio: npt.NDArray[Any], sample_rate: int) -> None:
    """
    Write audio to a 24 bit FLAC file, which appears once it is whole (blocking).

    :raises OSError: When the file cannot be written.
    """
    partial = Path(f"{path}.tmp")
    try:
        soundfile.write(partial, audio, sample_rate, subtype="PCM_24", format="FLAC")
        partial.replace(path)
    except (OSError, soundfile.LibsndfileError) as err:
        with suppress(OSError):
            partial.unlink()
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
