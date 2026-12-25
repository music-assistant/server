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
        _lines(", ", ", 12.5"),
        _lines(";"),
        # a German Excel or measuring tool, with decimal commas
        _lines("\t").replace(".", ","),
        _lines(";", ";-12.5").replace(".", ","),
        _lines("  ").replace(".", ","),
        # columns padded before the comma
        _lines("   ,").replace(".0\n", "\n"),
        "Frequenz; Pegel\n" + _lines(" ; ").replace(".0\n", "\n").replace(".", ","),
    ],
)
def test_reads_every_calibration_format(text: str) -> None:
    """Each format gives its frequency and dB points, skipping headers and comments."""
    assert parse_calibration(text) == list(zip(FREQS, DBS, strict=True))


def test_reads_whole_numbers_between_commas() -> None:
    """A decimal point in any column tells that no comma is a decimal sign."""
    text = "\n".join(f"{freq},1,{freq / 100}" for freq in range(20, 40))

    assert parse_calibration(text) == [(float(freq), 1.0) for freq in range(20, 40)]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("\n".join(_lines("\t").splitlines()[:9]), "9 frequency points"),
        (_lines("\t").replace("1000.0", "30000.0"), "do not rise"),
        (_lines("\t").replace("0.35", "nan"), "not numbers"),
        (_lines("\t").replace("1.12", "31.0"), "outside -30 to 30 dB"),
        # decimal commas between columns that commas separate as well
        (_lines(",").replace(".", ","), "read in two ways"),
        (_lines(", ").replace(".", ","), "read in two ways"),
        ("\n".join(f"{freq},0, 0,5" for freq in range(20, 40)), "read in two ways"),
        (_lines("\t", "dB").replace(".", ","), "read in two ways"),
        # a decimal comma in a file with decimal points
        (_lines("\t").replace("0.35", "0,35"), "read in two ways"),
        (_lines("\t").replace("20.5\t", "20,5\t"), "read in two ways"),
        (_lines("\t").replace(".", ",") + "\n20001,5", "read in two ways"),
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
