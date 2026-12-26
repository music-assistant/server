"""Tests for reading the star rating in the tags of an audio file."""

from __future__ import annotations

import pathlib
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

import mutagen
import pytest
from mutagen.apev2 import APEv2
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.id3 import ID3, POPM
from mutagen.mp4 import MP4

from music_assistant.helpers.rating import (
    stars_from_fraction,
    stars_from_number,
    stars_from_popm,
    stars_from_scale,
    stars_from_wma,
)
from music_assistant.helpers.tags import async_parse_tags, parse_tags_mutagen

RESOURCES_DIR = pathlib.Path(__file__).parent.parent.resolve().joinpath("fixtures")
FREEFORM = "----:com.apple.iTunes:"


@pytest.mark.parametrize(
    "written",
    [
        pytest.param({1: 1, 64: 2, 128: 3, 196: 4, 255: 5}, id="Windows"),
        pytest.param(
            {
                13: 0.5,
                23: 1,
                54: 1.5,
                64: 2,
                118: 2.5,
                128: 3,
                186: 3.5,
                196: 4,
                242: 4.5,
                255: 5,
            },
            id="MediaMonkey and MusicBee",
        ),
        pytest.param({51: 1, 102: 2, 153: 3, 204: 4, 255: 5}, id="Picard and Traktor"),
        pytest.param({1: 1, 64: 2, 128: 3, 192: 4, 255: 5}, id="Banshee and Strawberry"),
        pytest.param({0: None}, id="not rated"),
        pytest.param(
            {
                2: 0.5,
                22: 0.5,
                52: 1,
                53: 1.5,
                63: 1.5,
                109: 2,
                110: 2.5,
                127: 2.5,
                169: 3,
                170: 3.5,
                191: 3.5,
                218: 4,
                219: 4.5,
                247: 4.5,
                248: 5,
            },
            id="bounds",
        ),
    ],
)
def test_popm(written: dict[int, float | None]) -> None:
    """The stars every known program writes as an ID3 POPM byte are read back."""
    assert {value: stars_from_popm(value) for value in written} == written


@pytest.mark.parametrize(
    "written",
    [
        pytest.param({"1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "3.5": 3.5}, id="stars"),
        pytest.param(
            {
                "10": 0.5,
                "20": 1,
                "30": 1.5,
                "40": 2,
                "50": 2.5,
                "60": 3,
                "70": 3.5,
                "80": 4,
                "90": 4.5,
                "100": 5,
            },
            id="percentage",
        ),
        pytest.param({"0.1": 0.5, "6": 0.5, "2.3": 2.5, "77": 4}, id="rounded"),
        pytest.param(
            dict.fromkeys(("0", "", "-1", "101", "255", "nan", "inf", "good", None)),
            id="not rated",
        ),
    ],
)
def test_plain_number(written: dict[str | None, float | None]) -> None:
    """A plain number is read as stars up to 5 and as a percentage above that."""
    assert {value: stars_from_number(value) for value in written} == written


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(
            {
                "0.1": 0.5,
                "0.2": 1,
                "0.3": 1.5,
                "0.4": 2,
                "0.5": 2.5,
                "0.6": 3,
                "0.7": 3.5,
                "0.8": 4,
                "0.9": 4.5,
                "1.0": 5,
            },
            id="fraction",
        ),
        pytest.param({"0.01": 0.5, "0.75": 4}, id="rounded"),
        pytest.param(dict.fromkeys(("0", "0.0", "-1", "1.1", "4", "good", None)), id="not rated"),
    ],
)
def test_fraction(written: dict[str | None, float | None]) -> None:
    """A fraction is read as that part of 5 stars."""
    assert {value: stars_from_fraction(value) for value in written} == written


@pytest.mark.parametrize(
    "written",
    [
        pytest.param({"1": 1, "25": 2, "50": 3, "75": 4, "99": 5}, id="Windows"),
        pytest.param({"19": 1, "39": 2, "59": 3, "79": 4, "99": 5}, id="Picard"),
        pytest.param(dict.fromkeys(("0", "100", "good", None)), id="not rated"),
    ],
)
def test_wma(written: dict[str | None, float | None]) -> None:
    """The stars Windows and Picard write to a WMA file are read back."""
    assert {value: stars_from_wma(value) for value in written} == written


@pytest.mark.parametrize(
    ("highest", "written"),
    [
        pytest.param(
            10,
            {1: 0.5, 2: 1, 3: 1.5, 4: 2, 5: 2.5, 6: 3, 7: 3.5, 8: 4, 9: 4.5, 10: 5},
            id="scale of 10",
        ),
        pytest.param(5, {1: 1, 2: 2, 3: 3, 4: 4, 5: 5}, id="scale of 5"),
        pytest.param(10, {0.1: 0.5, 6.4: 3, 6.5: 3.5, 7.4: 3.5, 9.9: 5}, id="rounded"),
        pytest.param(10, dict.fromkeys((None, 0, -1, 10.1, 11)), id="not rated"),
    ],
)
def test_scale(highest: float, written: dict[float | None, float | None]) -> None:
    """A rating on a scale is read as that part of 5 stars."""
    assert {value: stars_from_scale(value, highest) for value in written} == written


def _write_popm(path: pathlib.Path, frames: dict[str, int]) -> None:
    """Write one POPM frame per rater to an MP3 file."""
    id3 = ID3(str(path))  # type: ignore[no-untyped-call]
    for email, value in frames.items():
        id3.add(POPM(email=email, rating=value, count=0))  # type: ignore[no-untyped-call]
    id3.save()


def _make_wma(path: pathlib.Path) -> None:
    """Create a short WMA file."""
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", "0.5", "-c:a", "wmav2", str(path),
        ],
        check=True,
    )  # fmt: skip


def _write_items(path: pathlib.Path, items: dict[str, Any]) -> None:
    """Write tags to a file by their own name."""
    audio = mutagen.File(str(path))
    assert isinstance(audio, FLAC | MP4) or isinstance(audio.tags, APEv2)
    audio.update(items)
    audio.save()


@pytest.mark.parametrize(
    ("fixture", "write", "values", "expected"),
    [
        ("MyArtist - MyTitle.mp3", _write_popm, {}, None),
        ("MyArtist - MyTitle.mp3", _write_popm, {"a@b.c": 0}, None),
        ("MyArtist - MyTitle.mp3", _write_popm, {"a@b.c": 186}, 3.5),
        # a rater who left the file unrated does not hide the one who rated it
        ("MyArtist - MyTitle.mp3", _write_popm, {"a@b.c": 64, "d@e.f": 196, "g": 0}, 4.0),
        ("MultipleArtists.flac", _write_items, {}, None),
        ("MultipleArtists.flac", _write_items, {"RATING": "80"}, 4.0),
        ("MultipleArtists.flac", _write_items, {"RATING": "4"}, 4.0),
        ("MultipleArtists.flac", _write_items, {"FMPS_RATING": "0.9"}, 4.5),
        ("MultipleArtists.flac", _write_items, {"FMPS_RATING": "0.2", "RATING": "80"}, 1.0),
        ("MultipleArtists.flac", _write_items, {"FMPS_RATING": "0", "RATING": "80"}, 4.0),
        ("MultipleArtists.flac", _write_items, {"RATING:me@example.com": "0.6"}, 3.0),
        ("MultipleArtists.flac", _write_items, {"RATING:a@b.c": "0.4", "RATING:d": "0.8"}, 4.0),
        ("MyArtist - MyTitle.m4a", _write_items, {}, None),
        ("MyArtist - MyTitle.m4a", _write_items, {"rate": ["80"]}, 4.0),
        ("MyArtist - MyTitle.m4a", _write_items, {f"{FREEFORM}RATING": [b"70"]}, 3.5),
        ("MyArtist - MyTitle.m4a", _write_items, {f"{FREEFORM}FMPS_Rating": [b"0.5"]}, 2.5),
        # the flag of explicit content, which ffprobe reports as "rating"
        ("MyArtist - MyTitle.m4a", _write_items, {"rtng": [4]}, None),
    ],
)
async def test_rating_is_read_from_a_file(
    tmp_path: pathlib.Path,
    fixture: str,
    write: Callable[[pathlib.Path, dict[str, Any]], None],
    values: dict[str, Any],
    expected: float | None,
) -> None:
    """The rating written to a file is read back in stars."""
    path = tmp_path / fixture
    shutil.copy(RESOURCES_DIR / fixture, path)
    write(path, values)

    tags = await async_parse_tags(str(path))

    assert tags.rating == expected


@pytest.mark.parametrize(
    ("values", "expected"), [({"RATING": "60"}, 3.0), ({"FMPS_RATING": "1.0"}, 5.0)]
)
def test_rating_is_read_from_a_wavpack_file(
    tmp_path: pathlib.Path, values: dict[str, str], expected: float
) -> None:
    """The rating in the APEv2 tags of a file is read back in stars."""
    path = tmp_path / "track.wv"
    shutil.copy(RESOURCES_DIR / "MyArtist - MyTitle.wv", path)
    _write_items(path, values)

    # the fixture holds no audio, so ffprobe can not read it
    assert parse_tags_mutagen(str(path))["rating_stars"] == expected


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_rating_is_read_from_a_wma_file(tmp_path: pathlib.Path) -> None:
    """The rating Windows writes to a WMA file, as a number, is read back in stars."""
    path = tmp_path / "track.wma"
    _make_wma(path)
    asf = ASF(str(path))  # type: ignore[no-untyped-call]
    asf["WM/SharedUserRating"] = 75
    asf.save()

    tags = await async_parse_tags(str(path))

    assert tags.rating == 4.0
