"""Tests for reading microphone calibration files."""

from __future__ import annotations

import pytest

from music_assistant.helpers.room_correction.calibration import CalibrationError, parse_calibration

FREQS = [20.0, 20.5, 20.9, 21.4, 21.9, 1000.0, 5000.0, 10000.0, 19543.2, 20000.0]
DBS = [-0.0, -0.0, -0.0, -0.0, -0.01, 0.0, 0.35, 1.12, 1.48, 1.46]


def _lines(separator: str, extra: str = "") -> str:
    return "\n".join(f"{f}{separator}{db}{extra}" for f, db in zip(FREQS, DBS, strict=True))


@pytest.mark.parametrize(
    "text",
    [
        # REW and Sonarworks
        _lines("\t") + "\n",
        # miniDSP UMIK
        '"Sens Factor =-.6237dB, AGain =18dB, SERNO: 7023270"\n' + _lines("\t"),
        # Dayton and CSL, with a comment, a header and a phase column on CRLF lines
        "* Dayton Audio EMM-6\r\nFreq(Hz) SPL(dB) Phase(degrees)\r\n"
        + _lines("  ", " 0.0").replace("\n", "\r\n"),
        _lines(","),
        _lines(";"),
    ],
)
def test_reads_every_calibration_format(text: str) -> None:
    """Each format gives its frequency and dB points, skipping headers and comments."""
    assert parse_calibration(text) == list(zip(FREQS, DBS, strict=True))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("\n".join(_lines("\t").splitlines()[:9]), "9 frequency points"),
        (_lines("\t").replace("1000.0", "30000.0"), "do not rise"),
        (_lines("\t").replace("0.35", "nan"), "not numbers"),
        (_lines("\t").replace("1.12", "31.0"), "outside -30 to 30 dB"),
        # a binary .swmic file read as text
        (
            (b"\x15\xc2\xc6\x13z*\xa3F\xc7\xc0\x18\x1c`W\xe4\xc3" * 40).decode(errors="replace"),
            "not a text file",
        ),
    ],
)
def test_refuses_what_is_not_a_calibration(text: str, reason: str) -> None:
    """A file that cannot describe a microphone is refused with the reason."""
    with pytest.raises(CalibrationError, match=reason):
        parse_calibration(text)
