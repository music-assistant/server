"""Parse an LRCLIB Lyricsfile document into word-level lyrics."""

from __future__ import annotations

import logging
from typing import Any

import yaml
from music_assistant_models.media_items.metadata import (
    MediaItemLyrics,
    MediaItemLyricsLine,
    MediaItemLyricsWord,
)


class _LyricsfileLoader(yaml.SafeLoader):  # type: ignore[misc]
    """SafeLoader that leaves YAML 1.1 boolean words such as "no" as text."""


# Lyrics are text, not YAML scalars: an unquoted "no" is a word, not False.
_LyricsfileLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def parse_lyricsfile(
    content: str | None,
    logger: logging.Logger | None = None,
) -> MediaItemLyrics | None:
    """
    Parse a Lyricsfile YAML document into word-level lyrics.

    :param content: The raw Lyricsfile document, may be None.
    :param logger: Optional logger for rejected or malformed documents.
    """
    if not isinstance(content, str) or not content:
        return None
    try:
        # SafeLoader subclass with only the YAML 1.1 bool resolver removed.
        data = yaml.load(content, Loader=_LyricsfileLoader)  # noqa: S506
    except yaml.YAMLError as err:
        if logger is not None:
            logger.warning("Failed to parse LRCLIB Lyricsfile: %s", err)
        return None
    if not isinstance(data, dict):
        if logger is not None:
            logger.warning("LRCLIB Lyricsfile is not a YAML mapping")
        return None
    raw_lines = data.get("lines")
    if not isinstance(raw_lines, list):
        if logger is not None:
            logger.warning("LRCLIB Lyricsfile has no lines list")
        return None

    metadata = data.get("metadata")
    language = _text(metadata.get("language")) if isinstance(metadata, dict) else None
    lines: list[MediaItemLyricsLine] = []
    for raw_line in raw_lines:
        if not isinstance(raw_line, dict):
            continue
        text = _text(raw_line.get("text"))
        if not text:
            continue
        words = [
            MediaItemLyricsWord(
                text=word_text,
                start=_seconds(raw_word.get("start_ms")),
                end=_seconds(raw_word.get("end_ms")),
            )
            for raw_word in raw_line.get("words") or []
            if isinstance(raw_word, dict) and (word_text := _text(raw_word.get("text")))
        ]
        lines.append(
            MediaItemLyricsLine(
                text=text,
                start=_seconds(raw_line.get("start_ms")),
                end=_seconds(raw_line.get("end_ms")),
                words=words or None,
            )
        )
    if not lines:
        if logger is not None:
            logger.warning("LRCLIB Lyricsfile contains no usable lyric lines")
        return None
    return MediaItemLyrics(lines=lines, language=language)


def _text(value: Any) -> str | None:
    """Return a scalar lyric value as text, keeping numbers and boolean words."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return str(value)
    return None


def _seconds(value: Any) -> float | None:
    """Convert a Lyricsfile millisecond value to seconds."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value / 1000
