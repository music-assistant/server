"""Microphone calibration files, as REW, miniDSP, Sonarworks, Dayton and CSL hand them out."""

from __future__ import annotations

import math
import re
import unicodedata
from itertools import pairwise

MIN_POINTS = 10
MAX_ABS_DB = 30.0
_COLUMNS = re.compile(r"[\t ;]+")
_COLUMNS_OR_COMMA = re.compile(r"[\t ,;]+")
_NUMBER = re.compile(r"[+-]?(\d+(\.\d*|,\d+)?|\.\d+)([eE][+-]?\d+)?")
_WHOLE_COMMA_DIGIT = re.compile(r"[+-]?\d+,\d")
_COMMA_BEFORE_NUMBER = re.compile(r",[\t ]*[+-]?\d")


class CalibrationError(ValueError):
    """A calibration file that cannot be used."""


def parse_calibration(text: str) -> list[tuple[float, float]]:
    """
    Return the (frequency in Hz, dB) points of a microphone calibration file.

    Lines that do not start with two numbers, such as headers and comments, are skipped. A comma
    may separate the columns or be the decimal sign, a file that leaves open which is refused.

    :param text: The file's content.
    :raises CalibrationError: When the text is not a usable calibration.
    """
    if any(_is_binary(char) for char in text):
        raise CalibrationError("it is not a text file")
    points = _read_points(text)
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


def _read_points(text: str) -> list[tuple[float, float]]:
    """
    Return the points of the lines that start with two numbers.

    :raises CalibrationError: When it is not clear whether the commas are decimal signs.
    """
    lines, points = [], []
    for line in map(str.strip, text.splitlines()):
        if (point := _numbers(_COLUMNS_OR_COMMA.split(line))) is not None:
            lines.append(line)
            points.append(point)
    has_decimal_points = any(
        "." in value and _NUMBER.fullmatch(value)
        for line in lines
        for value in _COLUMNS_OR_COMMA.split(line)
    )
    if any(map(_has_decimal_comma, lines)):
        columns = [_COLUMNS.split(line)[:2] for line in lines]
        if has_decimal_points or not all(
            len(fields) == 2 and all(map(_NUMBER.fullmatch, fields)) for fields in columns
        ):
            raise CalibrationError("its commas can be read in two ways")
        return [(float(a.replace(",", ".")), float(b.replace(",", "."))) for a, b in columns]
    # 20,0,0,5 is 20 Hz at 0 dB or at 0.5 dB, a decimal point tells that commas separate columns
    if not has_decimal_points and any(
        len(_COMMA_BEFORE_NUMBER.findall(line)) > 1 and re.search(r"\d,\d", line) for line in lines
    ):
        raise CalibrationError("its commas can be read in two ways")
    return points


def _has_decimal_comma(line: str) -> bool:
    """Return True when a line has a comma inside numbers that something else separates."""
    fields = _COLUMNS.split(line)[:2]
    return (
        len(fields) == 2
        and _NUMBER.fullmatch(fields[0]) is not None
        and _NUMBER.match(fields[1]) is not None
        and any(map(_WHOLE_COMMA_DIGIT.match, fields))
    )


def _numbers(fields: list[str]) -> tuple[float, float] | None:
    """Return the first two fields as numbers, None when they are not."""
    try:
        return float(fields[0]), float(fields[1])
    except IndexError, ValueError:
        return None


def _is_binary(char: str) -> bool:
    return char == "�" or (unicodedata.category(char) == "Cc" and char not in "\t\r\n")
