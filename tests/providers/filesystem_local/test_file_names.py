"""Tests for the title, artist and track number read from the names of files without tags."""

from __future__ import annotations

import pytest

from music_assistant.constants import UNKNOWN_ARTIST
from music_assistant.helpers.tags import AudioTags
from music_assistant.providers.filesystem_local.file_names import (
    NameFields,
    TrackFields,
    named_by_earlier_rule,
    numbered_by_earlier_rule,
    read_file_names,
    reads_alone,
)

# per folder: the names of its files, each with the title, artist, disc and track it gives
FOLDERS: list[tuple[str, dict[str, tuple[str, str | None, int | None, int | None]]]] = [
    (
        "an album",
        {
            **{f"{n:02} - Song {n}": (f"Song {n}", None, None, n) for n in range(2, 10)},
            "01 - Intro": ("Intro", None, None, 1),
            "10 - Outro": ("Outro", None, None, 10),
        },
    ),
    (
        "a dot after the number",
        {"01. Title": ("Title", None, None, 1), "02. Other": ("Other", None, None, 2)},
    ),
    (
        "a space after the number",
        {"01 Title": ("Title", None, None, 1), "02 Other": ("Other", None, None, 2)},
    ),
    (
        "underscores",
        {
            "01_Title_One": ("Title One", None, None, 1),
            "02_Title_Two": ("Title Two", None, None, 2),
        },
    ),
    (
        "discs",
        {"1-01 A": ("A", None, 1, 1), "1-02 B": ("B", None, 1, 2), "2-01 C": ("C", None, 2, 1)},
    ),
    (
        "part of an album",
        {
            "03 - A": ("A", None, None, 3),
            "07 - B": ("B", None, None, 7),
            "11 - C": ("C", None, None, 11),
        },
    ),
    (
        "a few tracks kept from an album",
        {
            "02 - A": ("A", None, None, 2),
            "09 - B": ("B", None, None, 9),
            "14 - C": ("C", None, None, 14),
        },
    ),
    ("one track of an album", {"07 - Title": ("Title", None, None, 7)}),
    ("a late track of an album", {"12. Title": ("Title", None, None, 12)}),
    ("a late track of an album, named with a space", {"12 Title": ("12 Title", None, None, None)}),
    (
        "an artist that starts with a number",
        {"50 Cent - In Da Club": ("In Da Club", "50 Cent", None, None)},
    ),
    (
        "a number at the end",
        {f"Track 0{n}": (f"Track 0{n}", None, None, n) for n in (1, 2, 3)},
    ),
    (
        "singles",
        {
            "50 Cent - In Da Club": ("In Da Club", "50 Cent", None, None),
            "10cc - Dreadlock Holiday": ("Dreadlock Holiday", "10cc", None, None),
            "2Pac - California Love": ("California Love", "2Pac", None, None),
            "Queen - Bohemian Rhapsody": ("Bohemian Rhapsody", "Queen", None, None),
            "1979": ("1979", None, None, None),
            "Mr. Brightside": ("Mr. Brightside", None, None, None),
            "99 Luftballons": ("99 Luftballons", None, None, None),
            "Song 2": ("Song 2", None, None, None),
        },
    ),
    (
        "artists that start with a number",
        {
            "3 Doors Down - Kryptonite": ("Kryptonite", "3 Doors Down", None, None),
            "4 Non Blondes - What's Up": ("What's Up", "4 Non Blondes", None, None),
            "50 Cent - In Da Club": ("In Da Club", "50 Cent", None, None),
        },
    ),
    ("a band named with a number", {"311 - Down": ("311 - Down", None, None, None)}),
    (
        "a compilation",
        {
            "01 - Queen - Bohemian Rhapsody": ("Bohemian Rhapsody", "Queen", None, 1),
            "02 - ABBA - Waterloo": ("Waterloo", "ABBA", None, 2),
            "03 - 50 Cent - In Da Club": ("In Da Club", "50 Cent", None, 3),
        },
    ),
    (
        "an album with the artist in each name",
        {
            "01 - Queen - Song A": ("Song A", "Queen", None, 1),
            "02 - Queen - Song B": ("Song B", "Queen", None, 2),
        },
    ),
    (
        "one numbered name that holds the separator",
        {"01 - Queen - Bohemian Rhapsody": ("Queen - Bohemian Rhapsody", None, None, 1)},
    ),
    (
        "one title that holds the separator",
        {
            "01 - Title": ("Title", None, None, 1),
            "02 - Other": ("Other", None, None, 2),
            "03 - Come As You Are - Live": ("Come As You Are - Live", None, None, 3),
        },
    ),
    (
        "the same ending on every name",
        {
            "01 - A - Live": ("A - Live", None, None, 1),
            "02 - B - Live": ("B - Live", None, None, 2),
        },
    ),
    (
        "a title that holds the separator",
        {"Nirvana - Come As You Are - Live": ("Come As You Are - Live", "Nirvana", None, None)},
    ),
    (
        "dots in names",
        {
            "Title (feat. X)": ("Title (feat. X)", None, None, None),
            "My.Song.v2": ("My.Song.v2", None, None, None),
            "Dr. Dre - Still D.R.E.": ("Still D.R.E.", "Dr. Dre", None, None),
        },
    ),
    (
        "numbers that occur twice",
        {"01 - A": ("01 - A", None, None, None), "01 - B": ("01 - B", None, None, None)},
    ),
]


@pytest.mark.parametrize("expected", [names for _, names in FOLDERS], ids=[i for i, _ in FOLDERS])
def test_the_names_of_a_folder(
    expected: dict[str, tuple[str, str | None, int | None, int | None]],
) -> None:
    """The names of the files of a folder give the title, artist, disc and track of each."""
    read = read_file_names({name: name for name in expected})

    assert {
        name: (fields.title, fields.artist, fields.disc, fields.track)
        for name, fields in read.items()
    } == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Queen - Bohemian Rhapsody", True),
        ("Mr. Brightside", True),
        ("10cc - Dreadlock Holiday", True),
        ("1979", True),
        ("01 - Title", False),
        ("01_Title", False),
        ("1-01 Title", False),
        ("50 Cent - In Da Club", False),
        ("Track 01", False),
    ],
)
def test_a_name_without_a_number_reads_alone(name: str, expected: bool) -> None:
    """Only a name that starts or ends with a number depends on the other names of its folder."""
    assert reads_alone(name) is expected
    if expected:
        others = {"01 - Intro": "01 - Intro", "02 - Song": "02 - Song", "Other": "Other"}
        assert read_file_names({name: name})[name] == read_file_names({name: name, **others})[name]


def _tags(**tags: str) -> AudioTags:
    """Return the tags of a file named "01 - Name.mp3" that hold the given tags."""
    return AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=None,
        duration=180.0,
        tags=tags,
        has_cover_image=False,
        filename="/music/01 - Name.mp3",
    )


def test_the_fields_of_a_file_hold_only_its_tags() -> None:
    """What the tag reader takes from the file name is no tag."""
    assert TrackFields.from_tags(_tags()) == TrackFields(None, (), None, None)
    assert TrackFields.from_tags(
        _tags(title="Song", artist="Queen", disc="2/2", track="3/12")
    ) == TrackFields("Song", ("Queen",), 2, 3)


def test_a_tag_always_wins_over_the_name() -> None:
    """The name fills only the fields the tags leave out."""
    name = NameFields(title="Other Name", artist="Queen feat. ABBA", disc=1, track=4)

    assert TrackFields("Song", (), None, 7).filled_from(name) == TrackFields(
        "Song", ("Queen", "ABBA"), 1, 7
    )
    assert TrackFields(None, ("Slade",), 2, None).filled_from(name) == TrackFields(
        "Other Name", ("Slade",), 2, 4
    )


@pytest.mark.parametrize(
    ("path", "name", "artists", "expected"),
    [
        # the earlier rule took a track number for the artist
        ("Album/01 - Title.mp3", "Title", {"01"}, True),
        # it found no artist
        ("Album/01 Title.mp3", "01 Title", {UNKNOWN_ARTIST}, True),
        ("Album/Title.mp3", "Title", {UNKNOWN_ARTIST}, True),
        # it cut the name at its first dot or at a second separator
        ("Album/Mr. Brightside.mp3", "Mr", {"The Killers"}, True),
        ("Nirvana - Come As You Are - Live.mp3", "Come As You Are", {"Nirvana"}, True),
        # it left a track number in the title
        ("Album/01 Title.mp3", "01 Title", {"Queen"}, True),
        # tags named these tracks
        ("Album/01 - Title.mp3", "Title", {"Queen"}, False),
        ("Album/Mr. Brightside.mp3", "Mr. Brightside", {"The Killers"}, False),
        ("Queen - Bohemian Rhapsody.mp3", "Bohemian Rhapsody", {"Queen"}, False),
        ("Album/01 Title.mp3", "Title", {"Queen"}, False),
        ("Album/Title.mp3", "Title", {"Queen"}, False),
    ],
)
def test_tracks_named_by_the_earlier_rule(
    path: str, name: str, artists: set[str], expected: bool
) -> None:
    """A library track named from its file name alone is told apart from one named by tags."""
    assert named_by_earlier_rule(path, name, artists) is expected


def test_track_numbers_guessed_by_the_earlier_rule() -> None:
    """A stored track number is told apart when only the earlier rule read it from the name."""
    track_numbers: dict[str, set[int]] = {
        # the earlier rule took the number a name starts or ends with
        "Mix/50 Cent - In Da Club.mp3": {50},
        "Mix/10cc - Dreadlock Holiday.mp3": {10},
        "Mix/1979.mp3": {1979},
        "Mix/Song 2.mp3": {2},
        # a tag gave another number, or the library holds none
        "Mix/3 Doors Down - Kryptonite.mp3": {7},
        "Mix/2 Unlimited - No Limit.mp3": set(),
        # the names of the folder give the same number now
        **{f"Album/{n:02} Song {n}.mp3": {n} for n in range(1, 15)},
        "Kept/02 - A.mp3": {2},
        "Kept/14 - B.mp3": {14},
    }

    assert numbered_by_earlier_rule(track_numbers) == {
        "Mix/50 Cent - In Da Club.mp3",
        "Mix/10cc - Dreadlock Holiday.mp3",
        "Mix/1979.mp3",
        "Mix/Song 2.mp3",
    }
