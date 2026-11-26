"""Microphone calibration files, as REW, miniDSP, Sonarworks, Dayton and CSL hand them out."""

from __future__ import annotations

import math
import re
import unicodedata
from itertools import pairwise

MIN_POINTS = 10
MAX_ABS_DB = 30.0
_SEPARATORS = re.compile(r"[\t ,;]+")


class CalibrationError(ValueError):
    """A calibration file that cannot be used."""


def parse_calibration(text: str) -> list[tuple[float, float]]:
    """
    Return the (frequency in Hz, dB) points of a microphone calibration file.

    Lines that do not start with two numbers, such as headers and comments, are skipped.

    :param text: The file's content.
    :raises CalibrationError: When the text is not a usable calibration.
    """
    if any(_is_binary(char) for char in text):
        raise CalibrationError("it is not a text file")
    points = []
    for line in text.splitlines():
        fields = _SEPARATORS.split(line.strip())
        try:
            points.append((float(fields[0]), float(fields[1])))
        except IndexError, ValueError:
            continue
    if len(points) < MIN_POINTS:
        raise CalibrationError(
            f"it has {len(points)} frequency points, at least {MIN_POINTS} are needed"
        )
    if not all(math.isfinite(freq) and math.isfinite(db) for freq, db in points):
        raise CalibrationError("it holds values that are not numbers")
    freqs = [freq for freq, _ in points]
    if freqs[0] <= 0 or any(high <= low for low, high in pairwise(freqs)):
        raise CalibrationError("its frequencies do not rise from line to line")
    if any(abs(db) > MAX_ABS_DB for _, db in points):
        raise CalibrationError(f"it holds values outside -{MAX_ABS_DB:g} to {MAX_ABS_DB:g} dB")
    return points


def _is_binary(char: str) -> bool:
    return char == "�" or (unicodedata.category(char) == "Cc" and char not in "\t\r\n")
