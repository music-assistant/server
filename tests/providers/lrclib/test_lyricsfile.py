"""Tests for the LRCLIB Lyricsfile parser."""

from __future__ import annotations

import logging
from textwrap import dedent
from typing import TYPE_CHECKING

from music_assistant.providers.lrclib.lyricsfile import parse_lyricsfile

if TYPE_CHECKING:
    import pytest

LYRICSFILE = dedent(
    """\
    version: '1.0'
    metadata:
      title: Complicated
      artist: Avril Lavigne
      language: en
    lines:
    - text: Uh-huh, life's like this
      start_ms: 2420
      end_ms: 6920
      words:
      - text: Uh-
        start_ms: 2420
      - text: 'huh, '
        start_ms: 2697
      - text: 'life''s '
        start_ms: 4893
      - text: 'like '
        start_ms: 5268
      - text: this
        start_ms: 5585
    - text: instrumental
      start_ms: 6920
      end_ms: 12480
    """
)


def test_parse_lyricsfile_words() -> None:
    """Words and line timings are converted to seconds."""
    document = parse_lyricsfile(LYRICSFILE)
    assert document is not None
    assert document.language == "en"
    assert len(document.lines) == 2
    line = document.lines[0]
    assert line.start == 2.42
    assert line.end == 6.92
    assert line.words is not None
    assert [word.text for word in line.words] == [
        "Uh-",
        "huh, ",
        "life's ",
        "like ",
        "this",
    ]
    assert [word.start for word in line.words] == [2.42, 2.697, 4.893, 5.268, 5.585]
    assert "".join(word.text for word in line.words) == line.text
    assert document.lines[1].words is None


def test_parse_lyricsfile_invalid() -> None:
    """Malformed and empty documents yield no lyrics."""
    assert parse_lyricsfile("not: [valid") is None
    assert parse_lyricsfile("") is None
    assert parse_lyricsfile(None) is None
    assert parse_lyricsfile("version: '1.0'\n") is None
    assert parse_lyricsfile({"lines": []}) is None  # type: ignore[arg-type]


def test_parse_lyricsfile_ignores_empty_and_non_numeric_values() -> None:
    """Empty words and malformed timings are left out instead of crashing."""
    document = parse_lyricsfile(
        dedent(
            """\
            version: '1.0'
            lines:
            - text: one
              start_ms: true
              words:
              - text: ''
                start_ms: 100
              - text: kept
                start_ms: 200
            """
        )
    )
    assert document is not None
    line = document.lines[0]
    assert line.start is None
    assert line.words is not None
    assert [word.text for word in line.words] == ["kept"]
    assert line.words[0].start == 0.2


def test_parse_lyricsfile_keeps_yaml_boolean_words_as_text() -> None:
    """Test that unquoted no/on/numbers stay lyric text instead of becoming scalars."""
    document = parse_lyricsfile(
        dedent(
            """\
            metadata:
              language: no
            lines:
            - text: no
              start_ms: 1000
              words:
              - text: no
                start_ms: 1000
              - text: 42
                start_ms: 1200
            - text: on
              start_ms: 2000
            """
        )
    )
    assert document is not None
    assert document.language == "no"
    assert [line.text for line in document.lines] == ["no", "on"]
    assert document.lines[0].words is not None
    assert [word.text for word in document.lines[0].words] == ["no", "42"]


def test_parse_lyricsfile_logs_broken_documents(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed or changed documents explain why word timings were skipped."""
    logger = logging.getLogger("test.lrclib")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert parse_lyricsfile("not: [valid", logger) is None
        assert parse_lyricsfile("version: '1.0'\n", logger) is None
    assert "Failed to parse LRCLIB Lyricsfile" in caplog.text
    assert "has no lines list" in caplog.text
