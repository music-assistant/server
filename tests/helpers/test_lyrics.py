"""Tests for the lyrics helpers."""

import json

from music_assistant.helpers.lyrics import (
    TrackLyrics,
    convert_to_lrc_lyrics,
    extract_lrc_lyrics,
    normalize_lrc_lyrics,
    parse_enhanced_lrc,
)

LRC_WITH_ID_TAGS = """[ar:Chubby Checker oppure  Beatles, The]
[al:Hits Of The 60's - Vol. 2 - Oldies]
[ti:Let's Twist Again]
[au:Written by Kal Mann / Dave Appell, 1961]
[length: 2:23]
[offset:+500]
[by:lrc-author]
[re:some editor]
[ve:1.0]
[#some comment]

[00:12.00]Naku Penda Piya-Naku Taka Piya-Mpenziwe
[00:15.30]Some more lyrics ...
"""

LRC_CLEAN = """[00:11.50]Naku Penda Piya-Naku Taka Piya-Mpenziwe
[00:14.80]Some more lyrics ..."""


def test_normalize_strips_id_tags() -> None:
    """Test that LRC ID tag lines are stripped from LRC lyrics."""
    assert normalize_lrc_lyrics(LRC_WITH_ID_TAGS) == LRC_CLEAN


def test_normalize_no_changes_needed() -> None:
    """Test that already normalized LRC lyrics are returned unmodified."""
    assert normalize_lrc_lyrics(LRC_CLEAN) == LRC_CLEAN


def test_normalize_preserves_untimed_and_blank_lines() -> None:
    """Test that untimed lines and blank lines between timed lines are preserved."""
    lrc = "[00:01.00]First line\n\n[00:05.00]Second line\nuntimed line"
    assert normalize_lrc_lyrics(lrc) == lrc


def test_normalize_empty_input() -> None:
    """Test that None and empty strings pass through unmodified."""
    assert normalize_lrc_lyrics(None) is None
    assert normalize_lrc_lyrics("") == ""


def test_normalize_only_id_tags() -> None:
    """Test that lyrics consisting of only ID tags result in None."""
    assert normalize_lrc_lyrics("[ar:Some Artist]\n[ti:Some Title]") is None


def test_normalize_expands_repeated_lines() -> None:
    """Test that lines with multiple timestamps are expanded into one line per timestamp."""
    lrc = "[00:21.10][00:45.10]Repeating lyrics (e.g. chorus)"
    assert normalize_lrc_lyrics(lrc) == (
        "[00:21.10]Repeating lyrics (e.g. chorus)\n[00:45.10]Repeating lyrics (e.g. chorus)"
    )


def test_normalize_expands_and_sorts_within_line() -> None:
    """Test that expanded repeating lines sort chronologically with surrounding lines."""
    lrc = "[01:45][00:21.10] [00:33:99]Chorus\n[01:00]Second line"
    assert normalize_lrc_lyrics(lrc) == (
        "[00:21.10]Chorus\n[00:33:99]Chorus\n[01:00]Second line\n[01:45]Chorus"
    )


def test_normalize_strips_word_timing_tags() -> None:
    """Test that (unsupported) enhanced LRC word timing tags are stripped."""
    lrc = "[00:12.00]<00:12.10>Lyrics <00:12.50>with <00:13.00>word timing"
    assert normalize_lrc_lyrics(lrc) == "[00:12.00]Lyrics with word timing"


def test_normalize_full_file_with_repeats() -> None:
    """Test a full LRC file with ID tags, repeated lines and enhanced word timing tags."""
    lrc = (
        "[ti:Some Title]\n"
        "[offset:-200]\n"
        "\n"
        "[00:12.00]First verse line\n"
        "[00:21.10][01:45.00]The chorus <00:22.00>with <00:23.00>word timing\n"
        "[00:30.00]Second verse line"
    )
    assert normalize_lrc_lyrics(lrc) == (
        "[00:12.20]First verse line\n"
        "[00:21.30]The chorus with word timing\n"
        "[00:30.20]Second verse line\n"
        "[01:45.20]The chorus with word timing"
    )


def test_normalize_single_timestamp_line_untouched() -> None:
    """Test that a single-timestamp line keeps its original formatting."""
    lrc = "[00:01.00]  spaced text  "
    assert normalize_lrc_lyrics(lrc) == lrc


def test_convert_single_line() -> None:
    """Test conversion of single line."""
    assert convert_to_lrc_lyrics([("Lyrics", 0)]) == "[00:00.00]Lyrics"
    assert convert_to_lrc_lyrics([("Lyrics", 1234)]) == "[00:01.23]Lyrics"
    assert convert_to_lrc_lyrics([("My lyrics", 1234)]) == "[00:01.23]My lyrics"
    assert convert_to_lrc_lyrics([("  My lyrics  ", 1000)]) == ("[00:01.00]My lyrics")
    assert convert_to_lrc_lyrics([("   ", 1000)]) == "[00:01.00]"
    assert convert_to_lrc_lyrics([]) == ""


def test_convert_single_line_special_characters() -> None:
    """Test conversion of single line with special characters."""
    assert convert_to_lrc_lyrics([("My\nlyrics", 1000)]) == ("[00:01.00]My lyrics")
    assert convert_to_lrc_lyrics([("My\rlyrics", 1000)]) == ("[00:01.00]My lyrics")
    assert convert_to_lrc_lyrics([("My\r\nlyrics", 1000)]) == ("[00:01.00]My lyrics")
    assert convert_to_lrc_lyrics([("\nMy lyrics", 1000)]) == ("[00:01.00]My lyrics")
    assert convert_to_lrc_lyrics([("My lyrics\r\n", 1000)]) == ("[00:01.00]My lyrics")


def test_convert_single_line_special_timestamps() -> None:
    """Test conversion of single line with special timestamps."""
    assert convert_to_lrc_lyrics([("One centisecond", 10)]) == ("[00:00.01]One centisecond")
    assert convert_to_lrc_lyrics([("One second", 1000)]) == ("[00:01.00]One second")
    assert convert_to_lrc_lyrics([("One minute", 60_000)]) == ("[01:00.00]One minute")
    assert convert_to_lrc_lyrics([("One hour", 3_600_000)]) == ("[60:00.00]One hour")
    assert convert_to_lrc_lyrics([("Too small", 1)]) == ("[00:00.00]Too small")
    assert convert_to_lrc_lyrics([("Truncate", 1239)]) == ("[00:01.23]Truncate")
    assert convert_to_lrc_lyrics([("Maximum", 99 * 60_000 + 59_999)]) == "[99:59.99]Maximum"
    assert convert_to_lrc_lyrics([("Too large", 100 * 60_000)]) == ""
    assert convert_to_lrc_lyrics([("Too large", 999_999_999)]) == ""
    assert convert_to_lrc_lyrics([("Invalid", -1)]) == ""


def test_convert_multiple_lines() -> None:
    """Test conversion of multiple lines."""
    lyrics = [
        ("First line", 0),
        ("Second line", 1000),
        ("Third line", 2000),
    ]

    assert convert_to_lrc_lyrics(lyrics) == (
        "[00:00.00]First line\n[00:01.00]Second line\n[00:02.00]Third line"
    )


def test_convert_multiple_lines_all_invalid() -> None:
    """Test conversion of multiple lines that are all invalid."""
    lyrics = [
        ("Negative", -100),
        ("Too large", 100 * 60_000),
    ]

    assert convert_to_lrc_lyrics(lyrics) == ""


def test_convert_multiple_lines_partially_invalid() -> None:
    """Test conversion of multiple lines that are partially invalid."""
    lyrics = [
        ("First line", 0),
        ("Negative", -1),
        ("Second line", 1000),
        ("Negative", -2),
        ("Third line", 2000),
        ("Too large", 100 * 60_000),
    ]

    assert convert_to_lrc_lyrics(lyrics) == (
        "[00:00.00]First line\n[00:01.00]Second line\n[00:02.00]Third line"
    )


def test_extract_detects_lrc_content() -> None:
    """Test that LRC formatted text in the plain lyrics tag is detected as-is."""
    assert extract_lrc_lyrics(LRC_CLEAN) == LRC_CLEAN
    assert extract_lrc_lyrics(LRC_WITH_ID_TAGS) == LRC_WITH_ID_TAGS
    assert extract_lrc_lyrics("[2:30]Short timestamp style") == "[2:30]Short timestamp style"


def test_extract_rejects_plain_lyrics() -> None:
    """Test that regular unsynced lyrics text is not detected as LRC."""
    assert extract_lrc_lyrics("Just some lyrics\nspread over\nmultiple lines") is None
    assert extract_lrc_lyrics(None) is None
    assert extract_lrc_lyrics("") is None
    assert extract_lrc_lyrics("\n\n") is None
    # ID tag lines alone do not count as synced lyrics content
    assert extract_lrc_lyrics("[ar:Some Artist]\n[ti:Some Title]") is None


def test_extract_rejects_timestamp_mention_in_text() -> None:
    """Test that a timestamp-like mention within plain lyrics does not trigger detection."""
    lyrics = (
        "First plain line\nat [2:30] the beat drops\nanother plain line\nand yet another plain line"
    )
    assert extract_lrc_lyrics(lyrics) is None


def test_extract_tolerates_some_untimed_lines() -> None:
    """Test that LRC content with a minority of untimed lines is still detected."""
    lyrics = "[00:12.00]First line\n[00:15.30]Second line\nuntimed line"
    assert extract_lrc_lyrics(lyrics) == lyrics


def test_parse_enhanced_lrc_words() -> None:
    """Test word slices and line-only verses with the file offset applied."""
    lyrics = (
        "[ar:Some Artist]\n"
        "[offset:+500]\n"
        "[00:12.50]<00:12.50>Ich <00:12.90>ballalalalaler <00:13.40>Löcher in die Nacht\n"
        "[00:15.00]instrumental\n"
    )
    document = parse_enhanced_lrc(lyrics)
    assert document is not None
    assert len(document.lines) == 2
    line = document.lines[0]
    assert line.start == 12.0
    assert line.text == "Ich ballalalalaler Löcher in die Nacht"
    assert [word.text for word in line.words or []] == [
        "Ich ",
        "ballalalalaler ",
        "Löcher in die Nacht",
    ]
    assert [word.start for word in line.words or []] == [12.0, 12.4, 12.9]
    assert all(word.end is None for word in line.words or [])
    assert "".join(word.text for word in line.words or []) == line.text
    assert document.lines[1].text == "instrumental"
    assert document.lines[1].start == 14.5
    assert document.lines[1].words is None


def test_parse_enhanced_lrc_prefix_and_trailing_text() -> None:
    """Test that text before the first tag and after the last tag stays in the words."""
    document = parse_enhanced_lrc("[00:01.00]Hello <00:01.00>world <00:01.50>again")
    assert document is not None
    line = document.lines[0]
    assert [word.text for word in line.words or []] == ["Hello world ", "again"]
    assert "".join(word.text for word in line.words or []) == line.text


def test_parse_enhanced_lrc_ignores_line_only_lrc() -> None:
    """Test that plain LRC does not produce a word-level document."""
    assert parse_enhanced_lrc("[00:12.00]No word timings here") is None
    assert parse_enhanced_lrc(None) is None
    assert parse_enhanced_lrc("") is None


def test_parse_enhanced_lrc_applies_offset_written_after_the_lines() -> None:
    """Test that a file-wide offset is applied even when the tag comes last."""
    document = parse_enhanced_lrc("[00:10.00]<00:10.00>Hello\n[offset:+1000]")
    assert document is not None
    line = document.lines[0]
    assert line.start == 9.0
    assert line.words is not None
    assert line.words[0].start == 9.0


def test_normalize_applies_offset_to_line_timestamps() -> None:
    """The fallback line lyrics use the same offset as the word document."""
    lyrics = "[offset:+500]\n[00:12.50]<00:12.50>Hello <00:13.00>world\n"
    document = parse_enhanced_lrc(lyrics)
    assert document is not None
    assert normalize_lrc_lyrics(lyrics) == "[00:12.00]Hello world"
    assert document.lines[0].start == 12.0
    assert document.lines[0].words is not None
    assert document.lines[0].words[0].start == 12.0


def test_parse_enhanced_lrc_closing_tag_sets_word_end() -> None:
    """A closing tag without text becomes the end of the preceding word."""
    document = parse_enhanced_lrc(
        "[00:01.00]<00:01.00>Hello<00:02.00>\n[00:03.00]<00:03.00>world<00:03.50>\n"
    )
    assert document is not None
    first = document.lines[0]
    assert first.words is not None
    assert [(word.text, word.start, word.end) for word in first.words] == [
        ("Hello", 1.0, 2.0),
    ]
    last = document.lines[1]
    assert last.words is not None
    assert [(word.text, word.start, word.end) for word in last.words] == [
        ("world", 3.0, 3.5),
    ]


def test_parse_enhanced_lrc_prefix_starts_at_line_time() -> None:
    """Opening text without its own tag is highlighted from the line timestamp."""
    document = parse_enhanced_lrc("[00:01.00]Hello <00:02.00>world\n")
    assert document is not None
    line = document.lines[0]
    assert line.start == 1.0
    assert line.text == "Hello world"
    assert [(word.text, word.start, word.end) for word in line.words or []] == [
        ("Hello ", 1.0, 2.0),
        ("world", 2.0, None),
    ]


def test_parse_enhanced_lrc_closing_tag_keeps_space() -> None:
    """Whitespace between a closing tag and the next word stays in the line."""
    document = parse_enhanced_lrc("[00:01.00]<00:01.00>Hello<00:01.50> <00:02.00>world\n")
    assert document is not None
    line = document.lines[0]
    assert line.text == "Hello world"
    assert [(word.text, word.start, word.end) for word in line.words or []] == [
        ("Hello ", 1.0, 1.5),
        ("world", 2.0, None),
    ]


def test_parse_enhanced_lrc_spaces_around_timestamps() -> None:
    """A space on both sides of a timestamp does not double in the line."""
    document = parse_enhanced_lrc(
        "[00:00.00]<00:00.04> When <00:00.16> the <00:00.30>music plays\n"
    )
    assert document is not None
    line = document.lines[0]
    assert line.text == "When the music plays"
    assert "".join(word.text for word in line.words or []) == line.text


def test_parse_enhanced_lrc_repeats_word_lines_for_each_timestamp() -> None:
    """A repeated line gets its own copy with word timings shifted to match."""
    document = parse_enhanced_lrc("[00:10.00][00:30.00]<00:10.00>Hello <00:10.50>world\n")
    assert document is not None
    assert [line.start for line in document.lines] == [10.0, 30.0]
    assert [line.text for line in document.lines] == ["Hello world", "Hello world"]
    assert [[word.start for word in line.words or []] for line in document.lines] == [
        [10.0, 10.5],
        [30.0, 30.5],
    ]


def test_track_lyrics_stays_a_tuple_on_the_wire() -> None:
    """Test that the named tuple still serializes as the old three-item list."""
    lyrics = TrackLyrics(plain="plain", lrc="[00:01.00]line", word=None)
    assert json.loads(json.dumps(lyrics)) == ["plain", "[00:01.00]line", None]
    assert lyrics.has_timed is True
    assert TrackLyrics(plain="plain").has_timed is False
