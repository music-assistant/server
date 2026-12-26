"""Tests for parsing audio file tags (ID3, MP4/AAC, Vorbis, APEv2, etc.)."""

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import mutagen
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import SpatialFormat
from music_assistant_models.errors import InvalidDataError
from mutagen._vorbis import VCommentDict
from mutagen.apev2 import APEv2
from mutagen.asf import ASF, ASFTags
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TBPM, TCOM, TDOR, TDRC, TIT1, TPE2, TSST, TXXX, UFID
from mutagen.mp4 import MP4, AtomDataType, MP4Cover, MP4FreeForm
from PIL import Image

from music_assistant.constants import MASS_USER_AGENT, UNKNOWN_ARTIST
from music_assistant.helpers import tags
from music_assistant.helpers.process import AsyncProcess
from music_assistant.helpers.tags import (
    _parse_apev2_tags,
    _parse_asf_tags,
    _parse_id3_tags,
    _parse_mp4_tags,
    _parse_vorbis_tags,
    clean_mbid,
    get_embedded_image,
    parse_tags_mutagen,
    split_artists,
    split_items,
    write_identifier_tags,
    write_replaygain_track_gain,
)

RESOURCES_DIR = pathlib.Path(__file__).parent.parent.resolve().joinpath("fixtures")

FILE_MP3 = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle.mp3"))
FILE_MP3_ID3V24_MULTIVALUE = str(RESOURCES_DIR.joinpath("MultiArtist-ID3v24-NullSeparated.mp3"))
FILE_M4A = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle.m4a"))
FILE_FLAC = str(RESOURCES_DIR.joinpath("MultipleArtists.flac"))
FILE_FLAC_SEMICOLON = str(RESOURCES_DIR.joinpath("ArtistWithSemicolon.flac"))
FILE_WV = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle.wv"))


@pytest.fixture
def probe_process(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Provide a probe whose output and exit status can be controlled."""
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b'{"format": {}, "streams": []}', b""))
    process.__aenter__ = AsyncMock(return_value=process)
    process.__aexit__ = AsyncMock(return_value=None)
    factory = MagicMock(return_value=process)
    monkeypatch.setattr(tags, "AsyncProcess", factory)
    return factory


@pytest.mark.parametrize(
    ("stderr", "expected_detail"),
    [
        (
            b"[Vorbis parser @ 0x123] Invalid Setup header\n"
            b"[ogg @ 0x456] Header processing failed: Unknown error occurred\n",
            "Invalid Setup header",
        ),
        (b"broken.ogg: Unknown error occurred\n", "Invalid or unsupported media file"),
    ],
)
async def test_parse_tags_reports_actionable_ffprobe_error(
    probe_process: MagicMock, stderr: bytes, expected_detail: str
) -> None:
    """Test that tag parsing reports a useful FFprobe failure."""
    process = probe_process.return_value
    process.returncode = 1
    process.communicate.return_value = (
        b'{"error":{"code":-1,"string":"Unknown error occurred"}}',
        stderr,
    )

    with pytest.raises(InvalidDataError) as err:
        await tags.async_parse_tags("broken.ogg")

    assert str(err.value) == f"Unable to retrieve info for broken.ogg ({expected_detail})"
    assert probe_process.call_args.kwargs["stderr"] is True
    args = probe_process.call_args.args[0]
    assert args[args.index("-loglevel") + 1] == "error"


async def test_parse_tags_gives_up_on_a_hanging_probe(probe_process: MagicMock) -> None:
    """A probe that never finishes is bounded by a timeout and reported as invalid data."""
    process = probe_process.return_value
    process.communicate.side_effect = TimeoutError

    with pytest.raises(InvalidDataError) as err:
        await tags.async_parse_tags("http://radio.example.com/stream")

    assert "no result within" in str(err.value)
    process.communicate.assert_awaited_once_with(timeout=tags.FFPROBE_TIMEOUT)


async def test_parse_tags_skips_tls_verify_on_request(probe_process: MagicMock) -> None:
    """Tag parsing skips certificate verification when asked."""
    with pytest.raises(InvalidDataError):
        await tags.async_parse_tags("https://192.168.1.10/a.mp3", verify_ssl=False)

    args = probe_process.call_args.args[0]
    tls_index = args.index("-tls_verify")
    assert args[tls_index + 1] == "0"
    assert tls_index < args.index("-i")


@pytest.mark.parametrize(
    ("verify_ssl", "expect_skip"), [(True, False), (False, True)], ids=["verify", "skip"]
)
async def test_get_embedded_image_skips_tls_verify_on_request(
    probe_process: MagicMock, verify_ssl: bool, expect_skip: bool
) -> None:
    """Embedded art of an https source is read without certificate verification when asked."""
    probe_process.return_value.read = AsyncMock(return_value=b"\xff\xd8cover")

    img_data = await get_embedded_image("https://192.168.1.10/a.mp3", verify_ssl=verify_ssl)

    assert img_data == b"\xff\xd8cover"
    args = probe_process.call_args.args[0]
    if expect_skip:
        tls_index = args.index("-tls_verify")
        assert args[tls_index + 1] == "0"
        assert tls_index < args.index("-i")
    else:
        assert "-tls_verify" not in args


async def test_parse_tags_identifies_as_music_assistant_on_urls(probe_process: MagicMock) -> None:
    """Tag parsing of a URL sends the Music Assistant user agent, of a local file none."""
    with pytest.raises(InvalidDataError):
        await tags.async_parse_tags("https://example.com/a.mp3")
    args = probe_process.call_args.args[0]
    assert args[args.index("-user_agent") + 1] == MASS_USER_AGENT
    assert args.index("-user_agent") < args.index("-i")
    assert args[args.index("-rw_timeout") + 1] == "10000000"
    assert args.index("-rw_timeout") < args.index("-i")

    with pytest.raises(InvalidDataError):
        await tags.async_parse_tags("/music/a.mp3")
    assert "-user_agent" not in probe_process.call_args.args[0]
    assert "-rw_timeout" not in probe_process.call_args.args[0]


async def test_async_parse_tags_decodes_missing_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing duration can be obtained from a cancellable full decode."""
    raw = {
        "format": {"filename": "https://example.com/audio", "format_name": "mp3"},
        "streams": [{"codec_type": "audio", "channels": 2, "sample_rate": "44100"}],
    }
    processes = []
    for output in (json.dumps(raw).encode(), b"time=00:03:21.25 bitrate="):
        process = MagicMock(returncode=0)
        process.communicate = AsyncMock(return_value=(output, b""))
        process.__aenter__ = AsyncMock(return_value=process)
        process.__aexit__ = AsyncMock(return_value=None)
        processes.append(process)
    factory = MagicMock(side_effect=processes)
    monkeypatch.setattr(tags, "AsyncProcess", factory)

    result = await tags.async_parse_tags("https://example.com/audio", require_duration=True)

    assert result.duration == 201.25
    decoder_args = factory.call_args.args[0]
    assert decoder_args[0] == "ffmpeg"
    assert decoder_args[decoder_args.index("-rw_timeout") + 1] == "10000000"
    assert decoder_args.index("-rw_timeout") < decoder_args.index("-i")
    processes[1].communicate.assert_awaited_once_with(timeout=tags.FFMPEG_DURATION_TIMEOUT)


@pytest.mark.parametrize("command", ["ffprobe", "ffmpeg"])
@pytest.mark.parametrize("cancel", [True, False])
async def test_async_parse_tags_reaps_hanging_process(
    monkeypatch: pytest.MonkeyPatch, command: str, cancel: bool
) -> None:
    """Cancellation and deadlines reap both probe and duration children and close the input."""
    started = asyncio.Event()
    children: list[asyncio.subprocess.Process] = []
    create_subprocess = asyncio.create_subprocess_exec
    raw = {
        "format": {"filename": FILE_MP3, "format_name": "mp3"},
        "streams": [{"codec_type": "audio", "channels": 2, "sample_rate": "44100"}],
    }

    async def start_process(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        hanging = args[0] == command
        code = "import time; time.sleep(60)" if hanging else f"print({json.dumps(raw)!r})"
        child = await create_subprocess(sys.executable, "-c", code, **kwargs)
        children.append(child)
        if hanging:
            started.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_process)
    if not cancel:
        timeout_key = "FFPROBE_TIMEOUT" if command == "ffprobe" else "FFMPEG_DURATION_TIMEOUT"
        monkeypatch.setattr(tags, timeout_key, 0.1)
    fd = os.open(FILE_MP3, os.O_RDONLY)
    task = asyncio.create_task(
        tags.async_parse_tags("provider-file.mp3", require_duration=True, opener=lambda *_args: fd)
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(
                InvalidDataError, match=r"no result within|Unable to retrieve duration"
            ):
                await task
        assert children
        assert all(child.returncode is not None for child in children)
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, InvalidDataError):
                await task


def test_parse_rejects_file_without_audio_channels() -> None:
    """A file for which ffprobe reports zero channels is corrupt and must be skipped."""
    raw = {
        "format": {"filename": "corrupt.mp3", "format_name": "mp3", "duration": "0"},
        "streams": [{"codec_type": "audio", "channels": 0, "sample_rate": "44100"}],
    }
    with pytest.raises(InvalidDataError, match="No audio channels found"):
        tags.AudioTags.parse(raw)


@pytest.mark.parametrize(
    ("audio_stream", "spatial_format"),
    [
        ({"profile": "Dolby Digital Plus + Dolby Atmos"}, SpatialFormat.DOLBY_ATMOS),
        ({}, None),
    ],
    ids=["atmos", "no-profile"],
)
def test_parse_reads_the_spatial_format_of_the_audio_stream(
    audio_stream: dict[str, str], spatial_format: SpatialFormat | None
) -> None:
    """The audio stream tells the spatial format, also when a cover is the first stream."""
    raw = {
        "format": {"filename": "track.m4a", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "profile": "Baseline"},
            {"codec_type": "audio", "codec_name": "eac3", "channels": 6, **audio_stream},
        ],
    }

    assert tags.AudioTags.parse(raw).spatial_format is spatial_format


async def test_parse_tags_reads_a_probe_that_finished_before_it_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe that is done before its output is collected still yields the tags."""
    start = AsyncProcess.start

    async def start_and_finish(self: AsyncProcess) -> None:
        """Start the process and let it run to its end, as a busy event loop does."""
        await start(self)
        await self.wait()

    monkeypatch.setattr(AsyncProcess, "start", start_and_finish)

    _tags = await tags.async_parse_tags(FILE_MP3)

    assert _tags.title == "MyTitle"


async def test_parse_metadata_from_id3tags() -> None:
    """Test parsing of parsing metadata from ID3 tags."""
    filename = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle.mp3"))
    _tags = await tags.async_parse_tags(filename)
    assert _tags.album == "MyAlbum"
    assert _tags.title == "MyTitle"
    # FFmpeg versions differ on whether MP3 encoder delay/padding counts toward duration.
    assert _tags.duration in (1.0, 1.032)
    assert _tags.album_artists == ("MyArtist",)
    assert _tags.artists == ("MyArtist", "MyArtist2")
    assert _tags.genres == ("Genre1", "Genre2")
    assert _tags.musicbrainz_albumartistids == ("abcdefg",)
    assert _tags.musicbrainz_artistids == ("abcdefg",)
    assert _tags.musicbrainz_releasegroupid == "abcdefg"
    assert _tags.musicbrainz_recordingid == "abcdefg"
    assert _tags.synchronized_lyrics == [
        ("My synchronized lyrics start here", 0),
        ("continue on this line", 671110),
        ("and end here.", 5999999),
    ]
    # test parsing disc/track number
    _tags.tags["disc"] = ""
    assert _tags.disc is None
    _tags.tags["disc"] = "1"
    assert _tags.disc == 1
    _tags.tags["disc"] = "1/1"  # type: ignore[unreachable]
    assert _tags.disc == 1
    # test parsing album year
    _tags.tags["date"] = "blah"
    assert _tags.year is None
    _tags.tags.pop("date", None)
    assert _tags.year is None
    _tags.tags["date"] = "2022"
    assert _tags.year == 2022
    _tags.tags["date"] = "2022-05-05"
    assert _tags.year == 2022
    _tags.tags["date"] = ""
    assert _tags.year is None


async def test_parse_id3v24_null_separated_artists() -> None:
    """Test parsing ID3v2.4 tags with null-separated multi-value TPE1/TPE2."""
    _tags = await tags.async_parse_tags(FILE_MP3_ID3V24_MULTIVALUE)
    # Null-separated artists in TPE1 should be parsed as multiple artists
    assert _tags.artists == ("Artist One", "Artist Two", "Artist Three")
    # Null-separated album artists in TPE2 should be parsed as multiple album artists
    assert _tags.album_artists == ("Album Artist A", "Album Artist B")
    # MB IDs should match
    assert _tags.musicbrainz_artistids == ("mb-artist-1", "mb-artist-2", "mb-artist-3")
    assert _tags.musicbrainz_albumartistids == ("mb-albumartist-1", "mb-albumartist-2")


async def test_parse_metadata_from_mp4tags() -> None:
    """Test parsing of metadata from MP4/AAC tags."""
    filename = FILE_M4A
    _tags = await tags.async_parse_tags(filename)
    assert _tags.album == "MyAlbum"
    assert _tags.title == "MyTitle"
    assert _tags.album_artists == ("MyArtist",)
    assert _tags.artists == ("MyArtist", "MyArtist2")
    assert _tags.genres == ("Genre1", "Genre2")
    assert _tags.musicbrainz_albumartistids == ("abcdefg",)
    assert _tags.musicbrainz_artistids == ("abcdefg",)
    assert _tags.musicbrainz_releasegroupid == "abcdefg"
    assert _tags.musicbrainz_recordingid == "abcdefg"
    # test track/disc from MP4 tuples
    assert _tags.track == 5
    assert _tags.disc == 1
    # test total track/disc
    assert _tags.tags.get("tracktotal") == "12"
    assert _tags.tags.get("disctotal") == "2"
    # test year
    assert _tags.year == 2022
    # test sort tags (artistsort/albumartistsort returned as lists to match ID3 behavior)
    assert _tags.tags.get("titlesort") == "MyTitle Sort"
    assert _tags.tags.get("artistsort") == ["MyArtist Sort"]
    assert _tags.tags.get("albumsort") == "MyAlbum Sort"
    assert _tags.tags.get("albumartistsort") == ["MyAlbumArtist Sort"]


def test_parse_mp4_albumartist_tags() -> None:
    """End-to-end test for proper albumartist tag handling in MP4."""
    mock_tags = _create_mock_mp4_tags(
        {
            "aART": ["Artist A"],
            "----:com.apple.iTunes:ALBUMARTISTS": [
                b"Explicit Artist 1",
                b"Explicit Artist 2",
            ],
        }
    )

    result = _parse_mp4_tags(mock_tags)

    # Both tags are parsed. Precedence is handled at the AudioTags layer
    assert result.get("albumartists") == ["Explicit Artist 1", "Explicit Artist 2"]
    assert result.get("albumartist") == "Artist A"

    # Plural gets precedence
    assert _tags_with(result).album_artists == ("Explicit Artist 1", "Explicit Artist 2")


def test_parse_metadata_from_apev2tags() -> None:
    """
    Test parsing of metadata from APEv2 tags (WavPack).

    Uses parse_tags_mutagen directly since the minimal WavPack fixture
    does not contain valid audio data for ffprobe to parse.
    """
    result = parse_tags_mutagen(FILE_WV)
    assert result.get("album") == "MyAlbum"
    assert result.get("title") == "MyTitle"
    assert result.get("albumartist") == "MyArtist"
    assert result.get("artist") == "MyArtist"
    assert result.get("artists") == ["MyArtist", "MyArtist2"]
    assert result.get("genre") == ["Genre1", "Genre2"]
    assert result.get("musicbrainzalbumartistid") == ["abcdefg"]
    assert result.get("musicbrainzartistid") == ["abcdefg"]
    assert result.get("musicbrainzreleasegroupid") == "abcdefg"
    assert result.get("musicbrainzrecordingid") == "abcdefg"
    # test track/disc (APEv2 uses "5/12" format like ID3)
    assert result.get("track") == "5/12"
    assert result.get("disc") == "1/2"
    # test year
    assert result.get("date") == "2022"
    # test sort tags (artistsort/albumartistsort returned as lists to match ID3 behavior)
    assert result.get("titlesort") == "MyTitle Sort"
    assert result.get("artistsort") == ["MyArtist Sort"]
    assert result.get("albumsort") == "MyAlbum Sort"
    assert result.get("albumartistsort") == ["MyAlbumArtist Sort"]


def test_id3_musicbrainz_ufid_strips_trailing_null() -> None:
    """
    Strip a trailing NUL terminator from the MusicBrainz UFID frame data.

    Some taggers (e.g. Picard) append a NUL to the UFID data; without stripping
    it the recording MBID is malformed and breaks import and MusicBrainz
    lookups.

    See https://github.com/music-assistant/support/issues/5906
    """
    ufid = UFID(  # type: ignore[no-untyped-call]
        owner="http://musicbrainz.org",
        data=b"1e74cd4c-cfa7-4bdb-99da-41869f5f1171\x00",
    )

    mock_tags = MagicMock()
    mock_tags.get = lambda key: ufid if key == "UFID:http://musicbrainz.org" else None
    result = _parse_id3_tags(mock_tags)

    assert result["musicbrainzrecordingid"] == "1e74cd4c-cfa7-4bdb-99da-41869f5f1171"


async def test_parse_metadata_from_flac_with_multiple_artist_fields() -> None:
    """Test parsing of FLAC file with multiple ARTIST fields (per Vorbis spec)."""
    _tags = await tags.async_parse_tags(FILE_FLAC)
    assert _tags.album == "Test Album"
    assert _tags.title == "Test Track"
    # Multiple ARTIST fields should be treated as authoritative list
    assert _tags.artists == ("Artist One", "Artist Two", "Artist Three")
    # Multiple ALBUMARTIST fields should be treated as authoritative list
    assert _tags.album_artists == ("Album Artist 1", "Album Artist 2")
    assert _tags.genres == ("Rock", "Pop")
    assert _tags.year == 2024
    # MusicBrainz IDs
    assert _tags.musicbrainz_artistids == ("mb-artist-id-1", "mb-artist-id-2", "mb-artist-id-3")
    assert _tags.musicbrainz_albumartistids == ("mb-albumartist-id-1", "mb-albumartist-id-2")
    assert _tags.musicbrainz_recordingid == "mb-track-id"
    # Track/disc from Vorbis comments
    assert _tags.track == 5
    assert _tags.disc == 1


async def test_parse_metadata_from_filename() -> None:
    """Test parsing of parsing metadata from filename."""
    filename = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle without Tags.mp3"))
    _tags = await tags.async_parse_tags(filename)
    assert _tags.album is None
    assert _tags.title == "MyTitle without Tags"
    assert _tags.duration in (1.0, 1.032)
    assert _tags.album_artists == ()
    assert _tags.artists == ("MyArtist",)
    assert _tags.genres == ()
    assert _tags.musicbrainz_albumartistids == ()
    assert _tags.musicbrainz_artistids == ()
    assert _tags.musicbrainz_releasegroupid is None
    assert _tags.musicbrainz_recordingid is None


@pytest.mark.parametrize(
    ("filename", "title", "artists", "track"),
    [
        ("/music/Mr. Brightside.mp3", "Mr. Brightside", (UNKNOWN_ARTIST,), None),
        ("/music/Dr. Dre - Still D.R.E..flac", "Still D.R.E.", ("Dr. Dre",), None),
        ("/music/01 - Title (feat. X).mp3", "Title (feat. X)", ("01",), 1),
        ("/music/My.Song.v2.mp3", "My.Song.v2", (UNKNOWN_ARTIST,), None),
        # a stream: its query is no part of the name
        ("https://example.com/files/Song.mp3?token=a.b.c", "Song", (UNKNOWN_ARTIST,), None),
        ("https://example.com/live/", "live", (UNKNOWN_ARTIST,), None),
        # no path to name it by
        ("http://radio.example.com", "", (UNKNOWN_ARTIST,), None),
    ],
)
def test_the_file_name_fallback_reads_the_whole_name(
    filename: str, title: str, artists: tuple[str, ...], track: int | None
) -> None:
    """Without tags, the name of the file is read up to its extension, not its first dot."""
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=None,
        duration=180.0,
        tags={},
        has_cover_image=False,
        filename=filename,
    )

    assert audio_tags.title == title
    assert audio_tags.artists == artists
    assert audio_tags.track == track


async def test_parse_metadata_from_invalid_filename() -> None:
    """Test parsing of parsing metadata from (invalid) filename."""
    filename = str(RESOURCES_DIR.joinpath("test.mp3"))
    _tags = await tags.async_parse_tags(filename)
    assert _tags.album is None
    assert _tags.title == "test"
    assert _tags.duration in (1.0, 1.032)
    assert _tags.album_artists == ()
    assert _tags.artists == (UNKNOWN_ARTIST,)
    assert _tags.genres == ()
    assert _tags.musicbrainz_albumartistids == ()
    assert _tags.musicbrainz_artistids == ()
    assert _tags.musicbrainz_releasegroupid is None
    assert _tags.musicbrainz_recordingid is None


def test_split_artists_with_expected_count() -> None:
    """Test splitting artists guided by expected count (from MB IDs)."""
    # With expected_count=3, should split on extra splitters to reach target
    result = split_artists("Shabson, Krgovich & Harris", expected_count=3)
    assert result == ("Shabson", "Krgovich", "Harris")

    # With expected_count=3, ampersands should split
    result = split_artists("Shabson & Krgovich & Harris", expected_count=3)
    assert result == ("Shabson", "Krgovich", "Harris")

    # With expected_count=3, commas should split
    result = split_artists("Shabson, Krgovich, Harris", expected_count=3)
    assert result == ("Shabson", "Krgovich", "Harris")

    # With expected_count=1, should NOT split at all
    result = split_artists("Shabson & Krgovich", expected_count=1)
    assert result == ("Shabson & Krgovich",)

    # With expected_count=None (no MB IDs), should NOT split on extra splitters
    result = split_artists("Shabson & Krgovich", expected_count=None)
    assert result == ("Shabson & Krgovich",)

    # With expected_count=0 (no MB IDs), should NOT split on extra splitters
    result = split_artists("Shabson & Krgovich", expected_count=0)
    assert result == ("Shabson & Krgovich",)


def test_split_artists_featuring() -> None:
    """Test that featuring splitters always work regardless of expected_count."""
    # "feat." should always split, even with no expected_count
    result = split_artists("John Lennon feat. Yoko Ono", expected_count=None)
    assert result == ("John Lennon", "Yoko Ono")

    # "feat." should split even with expected_count=1 (featuring overrides)
    # Actually, expected_count=1 means single artist, so we return as-is
    result = split_artists("John Lennon feat. Yoko Ono", expected_count=1)
    assert result == ("John Lennon feat. Yoko Ono",)

    # "featuring" should work
    result = split_artists("Artist A featuring Artist B", expected_count=None)
    assert result == ("Artist A", "Artist B")

    # "ft." should work
    result = split_artists("Artist A ft. Artist B", expected_count=None)
    assert result == ("Artist A", "Artist B")

    # " presents " should split without disturbing an ampersand inside an artist name
    result = split_artists("Above & Beyond presents OceanLab", expected_count=None)
    assert result == ("Above & Beyond", "OceanLab")


def test_split_artists_no_oversplit() -> None:
    """Test that split_artists stops at expected_count and doesn't over-split."""
    # Hall & Oates is a duo, with 2 MB IDs we should split on feat. first
    # and get exactly 2 artists
    result = split_artists("Hall & Oates feat. David Ruffin", expected_count=2)
    assert result == ("Hall & Oates", "David Ruffin")

    # With 3 MB IDs, we should split further
    result = split_artists("Hall & Oates feat. David Ruffin", expected_count=3)
    assert result == ("Hall", "Oates", "David Ruffin")

    # Simon & Garfunkel with 1 MB ID (the duo) should stay as one
    result = split_artists("Simon & Garfunkel", expected_count=1)
    assert result == ("Simon & Garfunkel",)

    # Simon & Garfunkel with 2 MB IDs (Paul + Art) should split
    result = split_artists("Simon & Garfunkel", expected_count=2)
    assert result == ("Simon", "Garfunkel")


def test_split_artists_with_not_split() -> None:
    """Test that 'with' is only split when we have MB ID evidence."""
    # "with" should NOT split without expected_count (could be artist name)
    result = split_artists("Jerk With a Bomb", expected_count=None)
    assert result == ("Jerk With a Bomb",)

    # "with" should NOT split with expected_count=1
    result = split_artists("Jerk With a Bomb", expected_count=1)
    assert result == ("Jerk With a Bomb",)

    # "with" SHOULD split when expected_count=2 indicates multiple artists
    result = split_artists("Artist A with Artist B", expected_count=2)
    assert result == ("Artist A", "Artist B")


def _create_mock_vorbis_tags(tag_dict: dict[str, list[str]]) -> MagicMock:
    """
    Create a mock VCommentDict with the given tags.

    :param tag_dict: Dictionary mapping tag names to lists of values.
    """
    mock = MagicMock()
    mock.get = lambda key: tag_dict.get(key.upper())
    return mock


def test_parse_vorbis_tags_multiple_artist_fields() -> None:
    """Test that multiple ARTIST fields are treated as authoritative artist list."""
    # Per Vorbis spec: multiple ARTIST fields should list all artists
    mock_tags = _create_mock_vorbis_tags(
        {
            "TITLE": ["My Song"],
            "ALBUM": ["My Album"],
            "ARTIST": ["Artist 1", "Artist 2", "Artist 3"],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # Multiple ARTIST fields should be stored as "artists" (plural)
    assert result.get("artists") == ["Artist 1", "Artist 2", "Artist 3"]
    # Single "artist" key should NOT be set when multiple artists are present
    assert "artist" not in result
    assert result.get("title") == "My Song"
    assert result.get("album") == "My Album"


def test_parse_vorbis_tags_single_artist_field() -> None:
    """Test that a single ARTIST field is stored as singular artist."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "TITLE": ["My Song"],
            "ARTIST": ["Single Artist"],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # Single ARTIST should use singular key for normal parsing logic
    assert result.get("artist") == "Single Artist"
    assert "artists" not in result


def test_parse_vorbis_tags_multiple_albumartist_fields() -> None:
    """Test that multiple ALBUMARTIST fields are treated as authoritative list."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ALBUMARTIST": ["Album Artist 1", "Album Artist 2"],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # Multiple ALBUMARTIST fields should be stored as "albumartists" (plural)
    assert result.get("albumartists") == ["Album Artist 1", "Album Artist 2"]
    assert "albumartist" not in result


def test_parse_vorbis_tags_single_albumartist_field() -> None:
    """Test that a single ALBUMARTIST field is stored as singular."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ALBUMARTIST": ["Single Album Artist"],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    assert result.get("albumartist") == "Single Album Artist"
    assert "albumartists" not in result


def test_parse_vorbis_tags_explicit_artists_tag_takes_precedence() -> None:
    """Test that explicit ARTISTS tag takes precedence over multiple ARTIST fields."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ARTIST": ["Artist A", "Artist B"],  # Multiple ARTIST fields
            "ARTISTS": [
                "Explicit Artist 1",
                "Explicit Artist 2",
                "Explicit Artist 3",
            ],  # Explicit tag
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # ARTISTS tag should take precedence
    assert result.get("artists") == ["Explicit Artist 1", "Explicit Artist 2", "Explicit Artist 3"]


def test_parse_vorbis_tags_explicit_albumartists_tag_precedence_over_multiple_albumartist() -> None:
    """Test that explicit ALBUMARTISTS tag takes precedence over multiple ALBUMARTIST fields."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ALBUMARTIST": ["Artist A", "Artist B"],
            "ALBUMARTISTS": [
                "Explicit Artist 1",
                "Explicit Artist 2",
                "Explicit Artist 3",
            ],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # ALBUMARTISTS tag should take precedence
    assert result.get("albumartists") == [
        "Explicit Artist 1",
        "Explicit Artist 2",
        "Explicit Artist 3",
    ]


def test_parse_vorbis_tags_explicit_albumartists_tag_precedence_over_single_albumartist() -> None:
    """Test that explicit ALBUMARTISTS tag takes precedence over single ALBUMARTIST field."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ALBUMARTIST": ["Artist A x Artist B"],
            "ALBUMARTISTS": [
                "Explicit Artist 1",
                "Explicit Artist 2",
                "Explicit Artist 3",
            ],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # Both get parsed
    assert result.get("albumartist") == "Artist A x Artist B"
    assert result.get("albumartists") == [
        "Explicit Artist 1",
        "Explicit Artist 2",
        "Explicit Artist 3",
    ]

    # Plural gets precedence
    assert _tags_with(result).album_artists == (
        "Explicit Artist 1",
        "Explicit Artist 2",
        "Explicit Artist 3",
    )


def test_parse_vorbis_tags_musicbrainz_ids() -> None:
    """Test that MusicBrainz IDs are parsed correctly from Vorbis tags."""
    mock_tags = _create_mock_vorbis_tags(
        {
            "ARTIST": ["Artist 1", "Artist 2"],
            "MUSICBRAINZ_ARTISTID": ["mb-id-1", "mb-id-2"],
            "MUSICBRAINZ_ALBUMID": ["mb-album-id"],
            "MUSICBRAINZ_TRACKID": ["mb-track-id"],
            "MUSICBRAINZ_RELEASETRACKID": ["mb-release-track-id"],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    assert result.get("musicbrainzartistid") == ["mb-id-1", "mb-id-2"]
    assert result.get("musicbrainzalbumid") == "mb-album-id"
    assert result.get("musicbrainzrecordingid") == "mb-track-id"
    assert result.get("musicbrainzreleasetrackid") == "mb-release-track-id"
    # ffprobe keeps the recording id under this name, which must not be overwritten
    assert "musicbrainztrackid" not in result


def test_parse_vorbis_multi_value_releasetype() -> None:
    """Repeated RELEASETYPE Vorbis fields are joined into a single value."""
    mock_tags = _create_mock_vorbis_tags({"RELEASETYPE": ["album", "live"]})
    result = _parse_vorbis_tags(mock_tags)
    assert result.get("musicbrainzalbumtype") == "album;live"


def _create_mock_apev2_tags(tag_dict: dict[str, str]) -> MagicMock:
    r"""
    Create a mock APEv2 tags object.

    :param tag_dict: Dictionary mapping tag names to values (use \x00 for multi-value).
    """
    mock = MagicMock()
    mock.__contains__ = lambda _, key: key in tag_dict
    mock.__getitem__ = lambda _, key: tag_dict[key]
    mock.keys = lambda: tag_dict.keys()
    return mock


def test_parse_apev2_tags_multi_value_artists() -> None:
    """Test that APEv2 multi-value fields (null-separated) are parsed correctly."""
    mock_tags = _create_mock_apev2_tags(
        {
            "Title": "My Song",
            "Album": "My Album",
            "Artist": "Single Artist",
            "Artists": "Artist 1\x00Artist 2\x00Artist 3",  # Null-separated
        }
    )

    result = _parse_apev2_tags(mock_tags)

    assert result.get("title") == "My Song"
    assert result.get("album") == "My Album"
    assert result.get("artist") == "Single Artist"
    assert result.get("artists") == ["Artist 1", "Artist 2", "Artist 3"]


def test_parse_apev2_tags_musicbrainz_ids() -> None:
    """Test that MusicBrainz IDs are parsed correctly from APEv2 tags."""
    mock_tags = _create_mock_apev2_tags(
        {
            "MUSICBRAINZ_ARTISTID": "mb-id-1\x00mb-id-2",  # Multi-value
            "MUSICBRAINZ_ALBUMID": "mb-album-id",
            "MUSICBRAINZ_TRACKID": "mb-track-id",  # Recording ID in APEv2
            "MUSICBRAINZ_RELEASETRACKID": "mb-release-track-id",
            "MUSICBRAINZ_RELEASEGROUPID": "mb-rg-id",
        }
    )

    result = _parse_apev2_tags(mock_tags)

    assert result.get("musicbrainzartistid") == ["mb-id-1", "mb-id-2"]
    assert result.get("musicbrainzalbumid") == "mb-album-id"
    assert result.get("musicbrainzrecordingid") == "mb-track-id"
    assert result.get("musicbrainzreleasetrackid") == "mb-release-track-id"
    assert result.get("musicbrainzreleasegroupid") == "mb-rg-id"


def test_parse_apev2_multi_value_musicbrainz_albumtype() -> None:
    """Null-separated MUSICBRAINZ_ALBUMTYPE values are joined into a single value."""
    mock_tags = _create_mock_apev2_tags({"MUSICBRAINZ_ALBUMTYPE": "album\x00live"})
    result = _parse_apev2_tags(mock_tags)
    assert result.get("musicbrainzalbumtype") == "album;live"


def test_parse_apev2_tags_genre_multi_value() -> None:
    """Test that APEv2 genre with multiple values is parsed correctly."""
    mock_tags = _create_mock_apev2_tags(
        {
            "Genre": "Rock\x00Pop\x00Jazz",
        }
    )

    result = _parse_apev2_tags(mock_tags)

    assert result.get("genre") == ["Rock", "Pop", "Jazz"]


def test_parse_apev2_tags_null_separated_artists() -> None:
    """Test that APEv2 null-separated Artist field is parsed as multiple artists."""
    mock_tags = _create_mock_apev2_tags(
        {
            "Artist": "ave;new\x00佐倉紗織",
            "Album Artist": "Album Artist A\x00Album Artist B",
        }
    )

    result = _parse_apev2_tags(mock_tags)

    # Multiple null-separated values should be stored as "artists" (plural)
    assert result.get("artists") == ["ave;new", "佐倉紗織"]
    assert result.get("albumartists") == ["Album Artist A", "Album Artist B"]
    # Singular keys should not be set
    assert "artist" not in result
    assert "albumartist" not in result


def test_parse_apev2_tags_single_artist() -> None:
    """Test that APEv2 single Artist field is parsed as singular."""
    mock_tags = _create_mock_apev2_tags(
        {
            "Artist": "Single Artist",
            "Album Artist": "Single Album Artist",
        }
    )

    result = _parse_apev2_tags(mock_tags)

    # Single value should be stored as "artist" (singular)
    assert result.get("artist") == "Single Artist"
    assert result.get("albumartist") == "Single Album Artist"
    # Plural keys should not be set
    assert "artists" not in result
    assert "albumartists" not in result


def test_parse_apev2_tags_explicit_albumartists_beats_single_album_artist() -> None:
    """An explicit ALBUMARTISTS tag (Picard 3.0+) is read alongside a single Album Artist."""
    mock_tags = _create_mock_apev2_tags(
        {"Album Artist": "Artist A & Artist B", "ALBUMARTISTS": "Artist A\x00Artist B"}
    )

    result = _parse_apev2_tags(mock_tags)

    assert result.get("albumartist") == "Artist A & Artist B"
    assert result.get("albumartists") == ["Artist A", "Artist B"]


def test_parse_apev2_tags_explicit_albumartists_beats_multi_value_album_artist() -> None:
    """An explicit ALBUMARTISTS tag overwrites a null-separated Album Artist field."""
    mock_tags = _create_mock_apev2_tags(
        {"Album Artist": "Wrong A\x00Wrong B", "ALBUMARTISTS": "Artist A\x00Artist B"}
    )

    result = _parse_apev2_tags(mock_tags)

    assert result.get("albumartists") == ["Artist A", "Artist B"]
    assert "albumartist" not in result


def test_parse_apev2_tags_albumartists_key_is_case_insensitive() -> None:
    """APEv2 keys are case-insensitive, so any spelling of ALBUMARTISTS is read."""
    ape = APEv2()  # type: ignore[no-untyped-call]
    ape["AlbumArtists"] = "Artist A\x00Artist B"

    result = _parse_apev2_tags(ape)

    assert result.get("albumartists") == ["Artist A", "Artist B"]


def _create_id3_tags(
    albumartist: list[str],
    albumartists_desc: str | None = None,
    albumartists: list[str] | None = None,
) -> ID3:
    """
    Create in-memory ID3 tags with a TPE2 frame and an optional explicit album artists frame.

    :param albumartist: Values for the TPE2 (album artist) frame.
    :param albumartists_desc: TXXX description of the explicit album artists frame.
    :param albumartists: Values for the explicit frame, defaults to ["Artist A", "Artist B"].
    """
    id3 = ID3()  # type: ignore[no-untyped-call]
    id3.add(TPE2(encoding=3, text=albumartist))  # type: ignore[no-untyped-call]
    if albumartists_desc:
        id3.add(
            TXXX(  # type: ignore[no-untyped-call]
                encoding=3,
                desc=albumartists_desc,
                text=albumartists or ["Artist A", "Artist B"],
            )
        )
    return id3


@pytest.mark.parametrize("desc", ["ALBUMARTISTS", "Album Artists"])
def test_parse_id3_explicit_albumartists_beats_single_tpe2(desc: str) -> None:
    """An explicit TXXX album artists frame is read alongside a single TPE2 value."""
    result = _parse_id3_tags(_create_id3_tags(["Artist A & Artist B"], desc))

    assert result.get("albumartist") == "Artist A & Artist B"
    assert result.get("albumartists") == ["Artist A", "Artist B"]


def test_parse_id3_explicit_albumartists_beats_multi_value_tpe2() -> None:
    """TXXX:ALBUMARTISTS overwrites an ID3v2.4 null-separated TPE2."""
    result = _parse_id3_tags(_create_id3_tags(["Wrong A", "Wrong B"], "ALBUMARTISTS"))

    assert result.get("albumartists") == ["Artist A", "Artist B"]
    assert "albumartist" not in result


def test_parse_id3_without_explicit_albumartists() -> None:
    """Without an explicit frame, a single TPE2 stays the singular album artist."""
    result = _parse_id3_tags(_create_id3_tags(["Artist A & Artist B"]))

    assert result.get("albumartist") == "Artist A & Artist B"
    assert "albumartists" not in result


@pytest.mark.parametrize(
    ("parsed", "fmt"),
    [
        (_parse_id3_tags(_create_id3_tags(["Artist A & Artist B"], "ALBUMARTISTS")), "mp3"),
        # ID3v2.3 has no multi-value frames, so Picard joins the values with "; "
        (
            _parse_id3_tags(
                _create_id3_tags(["Artist A & Artist B"], "ALBUMARTISTS", ["Artist A; Artist B"])
            ),
            "mp3",
        ),
        (
            _parse_apev2_tags(
                _create_mock_apev2_tags(
                    {"Album Artist": "Artist A & Artist B", "ALBUMARTISTS": "Artist A\x00Artist B"}
                )
            ),
            "wv",
        ),
    ],
)
def test_explicit_albumartists_drive_album_artists(parsed: dict[str, Any], fmt: str) -> None:
    """The explicit album artists list wins over a combined album artist string without MBIDs."""
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format=fmt,
        bit_rate=None,
        duration=180.0,
        tags=parsed,
        has_cover_image=False,
        filename=f"test.{fmt}",
    )

    assert audio_tags.album_artists == ("Artist A", "Artist B")


def _create_mock_mp4_tags(tag_dict: dict[str, str | list[str | bytes]]) -> MagicMock:
    """
    Create a mock MP4 tags object.

    :param tag_dict: Dictionary mapping tag names to values.
    """
    mock = MagicMock()
    mock.__contains__ = lambda _, key: key in tag_dict
    mock.__getitem__ = lambda _, key: tag_dict[key]
    mock.keys = lambda: tag_dict.keys()
    mock.get = lambda key, default=None: tag_dict.get(key, default)
    return mock


def test_parse_mp4_multi_value_musicbrainz_albumtype() -> None:
    """Multi-value MP4 freeform album type entries are joined into a single value."""
    mock_tags = _create_mock_mp4_tags(
        {"----:com.apple.iTunes:MusicBrainz Album Type": [b"album", b"live"]}
    )
    result = _parse_mp4_tags(mock_tags)
    assert result.get("musicbrainzalbumtype") == "album;live"


def test_parse_id3_multi_value_musicbrainz_albumtype() -> None:
    """Multi-value TXXX:MusicBrainz Album Type frame entries are joined into a single value."""
    frame = MagicMock()
    frame.text = ["album", "live"]
    mock_tags = MagicMock()
    mock_tags.get = lambda key: frame if key == "TXXX:MusicBrainz Album Type" else None
    result = _parse_id3_tags(mock_tags)
    assert result.get("musicbrainzalbumtype") == "album;live"


def test_vorbis_multiple_artist_fields_semicolon_in_name() -> None:
    """
    Test that multiple ARTIST fields in Vorbis with semicolons are handled correctly.

    Regression test for the "ave;new" edge case per the Vorbis spec:
    - Japanese artist "ave;new" has a semicolon in their name
    - Vorbis allows multiple ARTIST (singular) fields for multi-artist tracks
    - The semicolon within "ave;new" must NOT cause additional splitting

    Correct Vorbis tagging (per https://xiph.org/vorbis/doc/v-comment.html):
        ARTIST=ave;new
        ARTIST=佐倉紗織
        MUSICBRAINZ_ARTISTID=2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba
        MUSICBRAINZ_ARTISTID=822c07bd-1f8a-4fef-acdb-8acfe82fbef5

    See: https://musicbrainz.org/artist/2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba
    """
    # Simulate Vorbis tags with multiple ARTIST fields (correct per Vorbis spec)
    mock_tags = _create_mock_vorbis_tags(
        {
            "TITLE": ["Call My Dears"],
            "ALBUM": ["Lovable"],
            "ARTIST": ["ave;new", "佐倉紗織"],  # Multiple ARTIST fields
            "ARTISTSORT": ["ave;new feat.Sakura, Saori"],
            "MUSICBRAINZ_ARTISTID": [
                "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
                "822c07bd-1f8a-4fef-acdb-8acfe82fbef5",
            ],
        }
    )

    result = _parse_vorbis_tags(mock_tags)

    # Multiple ARTIST fields should be stored as "artists" (plural key)
    assert result.get("artists") == ["ave;new", "佐倉紗織"]
    # MusicBrainz Artist IDs should be preserved
    assert result.get("musicbrainzartistid") == [
        "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
        "822c07bd-1f8a-4fef-acdb-8acfe82fbef5",
    ]

    # Now test that AudioTags.artists property correctly handles the multiple fields
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="flac",
        bit_rate=None,
        duration=180.0,
        tags=result,
        has_cover_image=False,
        filename="01 - ave;new feat.佐倉紗織 - Call My Dears.flac",
    )

    # The artists property must return exactly 2 artists
    assert audio_tags.artists == ("ave;new", "佐倉紗織")
    # The semicolon in "ave;new" must NOT cause it to be split
    assert "ave" not in audio_tags.artists
    assert "new" not in audio_tags.artists
    # MusicBrainz Artist IDs should match the artist count
    assert audio_tags.musicbrainz_artistids == (
        "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
        "822c07bd-1f8a-4fef-acdb-8acfe82fbef5",
    )
    assert len(audio_tags.artists) == len(audio_tags.musicbrainz_artistids)


async def test_flac_multiple_artist_fields_semicolon_e2e() -> None:
    """
    End-to-end test: FLAC with multiple ARTIST fields, one containing semicolon.

    Tests real file parsing to ensure the full pipeline correctly handles
    artist names with semicolons when using multiple ARTIST fields per Vorbis spec.

    See: https://xiph.org/vorbis/doc/v-comment.html
    See: https://musicbrainz.org/artist/2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba
    """
    audio_tags = await tags.async_parse_tags(FILE_FLAC_SEMICOLON)

    # Verify the artists are correctly parsed without splitting on semicolons
    assert audio_tags.artists == ("ave;new", "佐倉紗織")
    assert "ave" not in audio_tags.artists
    assert "new" not in audio_tags.artists

    # Verify MB Artist IDs match
    assert audio_tags.musicbrainz_artistids == (
        "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
        "822c07bd-1f8a-4fef-acdb-8acfe82fbef5",
    )
    assert len(audio_tags.artists) == len(audio_tags.musicbrainz_artistids)

    # Verify other tags
    assert audio_tags.title == "Call My Dears"
    assert audio_tags.album == "Lovable"


def test_id3_artist_tag_semicolon_single_mbid() -> None:
    """
    Test that single ARTIST tag with semicolon is not split when 1 MB ID exists.

    Regression test for formats without multi-value ARTISTS tag support (ID3, etc.):
    - Artist name "ave;new" contains a semicolon
    - Single MUSICBRAINZ_ARTISTID confirms this is one artist
    - The semicolon must NOT cause the name to be split into "ave" and "new"

    See: https://musicbrainz.org/artist/2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba
    """
    # Simulate ID3 tags: single ARTIST field with semicolon, single MB ID
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=None,
        duration=180.0,
        tags={
            "title": "Colorful",
            "album": "Lovable",
            "artist": "ave;new",
            "musicbrainzartistid": "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
        },
        has_cover_image=False,
        filename="01 - ave;new - Colorful.mp3",
    )

    # Single MB ID = single artist, no splitting
    assert audio_tags.artists == ("ave;new",)
    assert audio_tags.musicbrainz_artistids == ("2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",)
    # Verify the semicolon did NOT cause incorrect splitting
    assert "ave" not in audio_tags.artists
    assert "new" not in audio_tags.artists


def test_artists_tag_semicolon_single_mbid() -> None:
    """
    Test that ARTISTS tag with semicolon is not split when 1 MB ID exists.

    Regression test for the ARTISTS (plural) tag path:
    - Artist name "ave;new" contains a semicolon
    - Single MUSICBRAINZ_ARTISTID confirms this is one artist
    - The semicolon must NOT cause the name to be split

    Based on real tags from ave;new's "Lovable" album track "eve".
    See: https://musicbrainz.org/artist/2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba
    """
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="flac",
        bit_rate=None,
        duration=180.0,
        tags={
            "title": "eve",
            "album": "Lovable",
            "artist": "ave;new",
            "artists": "ave;new",  # ARTISTS tag with semicolon
            "artistsort": "ave;new",
            "musicbrainzartistid": "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
            "musicbrainzrecordingid": "0389384e-3015-45ba-8a09-d949ff68f9d9",
        },
        has_cover_image=False,
        filename="04 - ave;new - eve.flac",
    )

    # Single MB ID = single artist, ARTISTS tag should NOT be split on semicolon
    assert audio_tags.artists == ("ave;new",)
    assert audio_tags.musicbrainz_artistids == ("2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",)
    # Verify the semicolon did NOT cause incorrect splitting
    assert "ave" not in audio_tags.artists
    assert "new" not in audio_tags.artists


def test_id3_artist_tag_semicolon_multiple_mbids() -> None:
    """
    Test that ARTIST tag with semicolon IS split when multiple MB IDs exist.

    When multiple MusicBrainz Artist IDs are present, the semicolon should be
    treated as a separator between artists.
    """
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=None,
        duration=180.0,
        # musicbrainzartistid can be list[str] from mutagen (dict type is str for ffprobe compat)
        tags={
            "artist": "Artist A;Artist B",
            "musicbrainzartistid": ["id-a", "id-b"],
        },
        has_cover_image=False,
        filename="test.mp3",
    )

    # Multiple MB IDs = semicolon should split
    assert audio_tags.artists == ("Artist A", "Artist B")
    assert audio_tags.musicbrainz_artistids == ("id-a", "id-b")


def test_id3_albumartist_tag_semicolon_single_mbid() -> None:
    """Test that ALBUMARTIST tag with semicolon is not split when 1 MB Album Artist ID exists."""
    audio_tags = tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=None,
        duration=180.0,
        tags={
            "albumartist": "ave;new",
            "musicbrainzalbumartistid": "2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",
        },
        has_cover_image=False,
        filename="test.mp3",
    )

    # Single MB Album Artist ID = single artist, no splitting
    assert audio_tags.album_artists == ("ave;new",)
    assert audio_tags.musicbrainz_albumartistids == ("2ade7b3c-a6f1-4d00-b7f7-fc60abf25dba",)


def _read_replaygain_track_gain(path: str) -> str | None:
    """Read REPLAYGAIN_TRACK_GAIN from a file using mutagen (format-agnostic)."""
    audio = mutagen.File(path)
    if audio is None or audio.tags is None:
        return None
    tag_key_mp4 = "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"
    if tag_key_mp4 in audio.tags:
        val = audio.tags[tag_key_mp4][0]
        return val.decode("utf-8") if isinstance(val, bytes) else str(val)
    if "TXXX:REPLAYGAIN_TRACK_GAIN" in audio.tags:
        return str(audio.tags["TXXX:REPLAYGAIN_TRACK_GAIN"].text[0])
    if "REPLAYGAIN_TRACK_GAIN" in audio.tags:
        return str(audio.tags["REPLAYGAIN_TRACK_GAIN"][0])
    return None


@pytest.mark.parametrize(
    "source",
    [FILE_MP3, FILE_M4A, FILE_FLAC, FILE_WV],
)
async def test_write_replaygain_track_gain_roundtrip(tmp_path: pathlib.Path, source: str) -> None:
    """Write a REPLAYGAIN_TRACK_GAIN tag and verify the value is read back."""
    dest = tmp_path / pathlib.Path(source).name
    shutil.copy(source, dest)

    assert await write_replaygain_track_gain(str(dest), -5.3) is True
    assert _read_replaygain_track_gain(str(dest)) == "-5.30 dB"

    # verify overwrite replaces the previous value
    assert await write_replaygain_track_gain(str(dest), -2.1) is True
    assert _read_replaygain_track_gain(str(dest)) == "-2.10 dB"


async def test_write_replaygain_track_gain_missing_file(tmp_path: pathlib.Path) -> None:
    """Return False if the file does not exist or cannot be opened."""
    assert await write_replaygain_track_gain(str(tmp_path / "nope.mp3"), -5.0) is False


async def test_write_replaygain_track_gain_read_only(tmp_path: pathlib.Path) -> None:
    """Return False if the file cannot be written to."""
    dest = tmp_path / "readonly.mp3"
    shutil.copy(FILE_MP3, dest)
    dest.chmod(0o444)
    try:
        assert await write_replaygain_track_gain(str(dest), -5.0) is False
    finally:
        # restore permissions so tmp_path cleanup can remove the file
        dest.chmod(0o644)


VALID_MBID = "73c69a4b-1f9e-4c8c-b8bb-3ba903af1c3f"


def test_clean_mbid() -> None:
    """Test cleaning/canonicalizing MusicBrainz identifiers from file tags."""
    assert clean_mbid(VALID_MBID) == VALID_MBID
    # uppercase hex digits are canonicalized to lowercase
    assert clean_mbid(VALID_MBID.upper()) == VALID_MBID
    # trailing NUL bytes and surrounding whitespace are stripped
    assert clean_mbid(f"{VALID_MBID}\x00") == VALID_MBID
    assert clean_mbid(f"  {VALID_MBID} \n") == VALID_MBID
    # non-UUID values are rejected
    assert clean_mbid("CAAE0466 1G4B0N3 07800NE1") is None
    assert clean_mbid("abcdefg") is None
    assert clean_mbid("") is None
    assert clean_mbid(None) is None
    # non-string values (e.g. repeated NFO elements parsed as a list) are rejected
    assert clean_mbid([VALID_MBID, VALID_MBID]) is None  # type: ignore[arg-type]


def test_parse_id3_ufid_frame_binary_data() -> None:
    """A UFID frame with non-UTF-8 binary data must not break parsing of other tags."""
    ufid = UFID(  # type: ignore[no-untyped-call]
        owner="http://musicbrainz.org",
        data=bytes.fromhex("73c69a4b1f9e4c8cb8bb3ba903af1c3f"),
    )
    title_frame = MagicMock()
    title_frame.text = ["MyTitle"]
    frames = {"UFID:http://musicbrainz.org": ufid, "TIT2": title_frame}

    mock_tags = MagicMock()
    mock_tags.get = frames.get
    result = _parse_id3_tags(mock_tags)

    assert result.get("title") == "MyTitle"
    # the garbled identifier is rejected downstream by clean_mbid
    assert clean_mbid(result.get("musicbrainzrecordingid")) is None


async def test_parse_ufid_frame_with_dirty_payload(tmp_path: pathlib.Path) -> None:
    """
    A UFID payload with a NUL terminator must still yield a usable recording id.

    Regression test for https://github.com/music-assistant/support/issues/5906
    where such files failed to import with "Invalid MusicBrainz identifier".
    """
    dest = tmp_path / "ufid.mp3"
    shutil.copy(FILE_MP3, dest)
    id3 = ID3(str(dest))  # type: ignore[no-untyped-call]
    id3.add(  # type: ignore[no-untyped-call]
        UFID(owner="http://musicbrainz.org", data=f"{VALID_MBID}\x00".encode("ascii"))  # type: ignore[no-untyped-call]
    )
    id3.save()

    _tags = await tags.async_parse_tags(str(dest))
    assert clean_mbid(_tags.musicbrainz_recordingid) == VALID_MBID


RELEASE_TRACK_MBID = "0a2a7b1e-5c9d-4f6e-8b3a-1d4c7e9f2b5a"


def _tag_flac_musicbrainz_ids(path: str, release_track: bool) -> None:
    """Write the recording id, and optionally the release-track id, as Picard does in FLAC."""
    flac = FLAC(path)  # type: ignore[no-untyped-call]
    flac["MUSICBRAINZ_TRACKID"] = VALID_MBID
    if release_track:
        flac["MUSICBRAINZ_RELEASETRACKID"] = RELEASE_TRACK_MBID
    flac.save()


def _tag_mp3_musicbrainz_ids(path: str, release_track: bool) -> None:
    """Write the recording id, and optionally the release-track id, as Picard does in ID3."""
    id3 = ID3(path)  # type: ignore[no-untyped-call]
    id3.add(UFID(owner="http://musicbrainz.org", data=VALID_MBID.encode()))  # type: ignore[no-untyped-call]
    id3.delall("TXXX:MusicBrainz Release Track Id")  # type: ignore[no-untyped-call]
    if release_track:
        id3.add(  # type: ignore[no-untyped-call]
            TXXX(encoding=3, desc="MusicBrainz Release Track Id", text=[RELEASE_TRACK_MBID])  # type: ignore[no-untyped-call]
        )
    id3.save()


def _tag_m4a_musicbrainz_ids(path: str, release_track: bool) -> None:
    """Write the recording id, and optionally the release-track id, as Picard does in MP4."""
    mp4 = MP4(path)  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:MusicBrainz Track Id"] = [MP4FreeForm(VALID_MBID.encode())]  # type: ignore[no-untyped-call]
    if release_track:
        mp4["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [
            MP4FreeForm(RELEASE_TRACK_MBID.encode())  # type: ignore[no-untyped-call]
        ]
    mp4.save()  # type: ignore[no-untyped-call]


@pytest.mark.parametrize("release_track", [True, False], ids=["release_track", "recording_only"])
@pytest.mark.parametrize(
    ("source", "write_ids"),
    [
        (FILE_FLAC, _tag_flac_musicbrainz_ids),
        (FILE_MP3, _tag_mp3_musicbrainz_ids),
        (FILE_M4A, _tag_m4a_musicbrainz_ids),
    ],
    ids=["flac", "mp3", "m4a"],
)
async def test_release_track_id_is_told_apart_from_the_recording_id(
    tmp_path: pathlib.Path, source: str, write_ids: Callable[[str, bool], None], release_track: bool
) -> None:
    """Each tag format names the two ids differently; neither is ever taken for the other."""
    dest = tmp_path / pathlib.Path(source).name
    shutil.copy(source, dest)
    write_ids(str(dest), release_track)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.musicbrainz_recordingid == VALID_MBID
    assert _tags.musicbrainz_releasetrackid == (RELEASE_TRACK_MBID if release_track else None)


def test_release_track_id_is_read_from_a_wavpack_file(tmp_path: pathlib.Path) -> None:
    """
    APEv2 names the recording id MUSICBRAINZ_TRACKID, like Vorbis comments.

    Uses parse_tags_mutagen directly since the minimal WavPack fixture
    does not contain valid audio data for ffprobe to parse.
    """
    dest = tmp_path / "track.wv"
    shutil.copy(FILE_WV, dest)
    ape = APEv2(str(dest))  # type: ignore[no-untyped-call]
    ape["MUSICBRAINZ_TRACKID"] = VALID_MBID
    ape["MUSICBRAINZ_RELEASETRACKID"] = RELEASE_TRACK_MBID
    ape.save(str(dest))

    result = parse_tags_mutagen(str(dest))

    assert result.get("musicbrainzrecordingid") == VALID_MBID
    assert result.get("musicbrainzreleasetrackid") == RELEASE_TRACK_MBID
    assert "musicbrainztrackid" not in result


ACOUSTID = "9c4a2b1e-6f3d-4e8a-b5c7-2d1f0e9a8b7c"
ACOUSTID_FINGERPRINT = "AQADtEmUaEkSRZEGAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
ISRCS = ("USRC17607839", "GBAYE0601498", "NLA507100025", "DEUM71500123")


@pytest.mark.parametrize("source", [FILE_FLAC, FILE_MP3, FILE_M4A], ids=["flac", "mp3", "m4a"])
async def test_the_acoustid_written_to_a_file_is_read_back(
    tmp_path: pathlib.Path, source: str
) -> None:
    """The AcoustID is written under Picard's tag name in each format, and read back from it."""
    dest = tmp_path / pathlib.Path(source).name
    shutil.copy(source, dest)
    assert await write_identifier_tags(str(dest), acoustid=ACOUSTID)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.acoustid == ACOUSTID


def _tag_flac_acoustid_fingerprint(path: str) -> None:
    """Write only the AcoustID fingerprint, under Picard's tag name in FLAC."""
    flac = FLAC(path)  # type: ignore[no-untyped-call]
    flac["ACOUSTID_FINGERPRINT"] = ACOUSTID_FINGERPRINT
    flac.save()


def _tag_mp3_acoustid_fingerprint(path: str) -> None:
    """Write only the AcoustID fingerprint, under Picard's tag name in ID3."""
    id3 = ID3(path)  # type: ignore[no-untyped-call]
    id3.add(TXXX(encoding=3, desc="Acoustid Fingerprint", text=[ACOUSTID_FINGERPRINT]))  # type: ignore[no-untyped-call]
    id3.save()


def _tag_m4a_acoustid_fingerprint(path: str) -> None:
    """Write only the AcoustID fingerprint, under Picard's tag name in MP4."""
    mp4 = MP4(path)  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Acoustid Fingerprint"] = [
        MP4FreeForm(ACOUSTID_FINGERPRINT.encode())  # type: ignore[no-untyped-call]
    ]
    mp4.save()  # type: ignore[no-untyped-call]


@pytest.mark.parametrize(
    ("source", "write_fingerprint"),
    [
        (FILE_FLAC, _tag_flac_acoustid_fingerprint),
        (FILE_MP3, _tag_mp3_acoustid_fingerprint),
        (FILE_M4A, _tag_m4a_acoustid_fingerprint),
    ],
    ids=["flac", "mp3", "m4a"],
)
async def test_the_acoustid_fingerprint_is_never_taken_for_the_id(
    tmp_path: pathlib.Path, source: str, write_fingerprint: Callable[[str], None]
) -> None:
    """A file with a fingerprint but no AcoustID has no AcoustID."""
    dest = tmp_path / pathlib.Path(source).name
    shutil.copy(source, dest)
    write_fingerprint(str(dest))

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.acoustid is None


async def test_every_isrc_written_to_an_mp3_file_is_read_back(tmp_path: pathlib.Path) -> None:
    """ID3v2.4 holds several ISRCs in one null separated frame, and each of them is kept."""
    dest = tmp_path / "isrcs.mp3"
    shutil.copy(FILE_MP3, dest)
    assert await write_identifier_tags(str(dest), isrcs=list(ISRCS))

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.isrc == ISRCS


def _tags_with(raw_tags: dict[str, str]) -> tags.AudioTags:
    """Build an AudioTags instance carrying the given raw tags."""
    return tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="flac",
        bit_rate=None,
        duration=180.0,
        tags=raw_tags,
        has_cover_image=False,
        filename="track.flac",
    )


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        ({}, None),
        ({"discsubtitle": ""}, None),
        ({"discsubtitle": "   "}, None),
        ({"discsubtitle": "  Act I; Part A  "}, "Act I; Part A"),
        ({"tsst": "Act II"}, "Act II"),
    ],
)
def test_disc_subtitle(raw_tags: dict[str, str], expected: str | None) -> None:
    """Named discs are optional text, not a list of artists or a track subtitle."""
    assert _tags_with(raw_tags).disc_subtitle == expected


def test_disc_subtitle_tag_formats() -> None:
    """Read ID3v2.4, Vorbis comments, APEv2, ASF and Picard's MP4 freeform convention."""
    id3 = ID3()  # type: ignore[no-untyped-call]
    id3.add(TSST(encoding=3, text=["Act I"]))  # type: ignore[no-untyped-call]
    assert _parse_id3_tags(id3)["discsubtitle"] == "Act I"
    mp4 = {"----:com.apple.iTunes:DISCSUBTITLE": [MP4FreeForm(b"Act II")]}  # type: ignore[no-untyped-call]
    assert _parse_mp4_tags(mp4)["discsubtitle"] == "Act II"  # type: ignore[arg-type]
    vorbis = VCommentDict()  # type: ignore[no-untyped-call]
    vorbis["discsubtitle"] = ["Act III"]
    assert _parse_vorbis_tags(vorbis)["discsubtitle"] == "Act III"
    apev2 = APEv2()  # type: ignore[no-untyped-call]
    apev2["DiscSubtitle"] = "Act IV"
    assert _parse_apev2_tags(apev2)["discsubtitle"] == "Act IV"
    asf = ASFTags()
    asf["WM/SetSubTitle"] = ["Act V"]
    assert _parse_asf_tags(asf)["discsubtitle"] == "Act V"


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        # Vorbis comments and iTunes atoms, as used by FLAC, Ogg, Opus, WavPack and M4A
        ({"originaldate": "1978-06-01", "date": "2015-03-07"}, "1978-06-01"),
        ({"originalyear": "1978", "date": "2015-03-07"}, "1978-01-01"),
        # ffmpeg hands ID3 frames over under their raw frame name
        ({"tdor": "1978-06-01", "date": "2015-03-07"}, "1978-06-01"),
        ({"tory": "1978", "date": "2015-03-07"}, "1978-01-01"),
        # a full date beats a bare year, whichever tags they arrive in
        ({"originaldate": "1978-06-01", "originalyear": "1977"}, "1978-06-01"),
        ({"tdor": "1978-06-01", "tory": "1977"}, "1978-06-01"),
        ({"originaldate": "1978-06-01", "tory": "1977"}, "1978-06-01"),
        # a date tagged to the month keeps the month
        ({"originaldate": "1978-06"}, "1978-06-01"),
        # without an original date the release's own date is used
        ({"date": "2015-03-07"}, "2015-03-07"),
        ({"date": "2015"}, "2015-01-01"),
        # an unusable original date falls through instead of blocking
        ({"originaldate": "0000", "originalyear": "1978"}, "1978-01-01"),
        # nothing usable
        ({}, None),
        ({"date": "not a date"}, None),
    ],
)
def test_release_date(raw_tags: dict[str, str], expected: str | None) -> None:
    """The original release date wins over the date of the release the file came from."""
    release_date = _tags_with(raw_tags).release_date
    assert release_date == (
        datetime.fromisoformat(expected).replace(tzinfo=UTC) if expected else None
    )


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        # Plural always takes precedence
        ({"artists": ["A1", "A2"], "artist": "A1"}, ("A1", "A2")),
        # Plural undergoes splitting
        ({"artists": "A1; A2", "artist": "A1"}, ("A1", "A2")),
        # Plural undergoes splitting even as a (one-element) list
        ({"artists": ["A1; A2"], "artist": "A1"}, ("A1", "A2")),
        # We only split on semicolons
        ({"artists": "A1/A2", "artist": "A1"}, ("A1/A2",)),
        # Plural is not split by heuristics that should only show up in singular
        ({"artists": "A1 feat. A2", "artist": "A1"}, ("A1 feat. A2",)),
        # A single MB ID disables splitting
        ({"artists": "A1;A2", "musicbrainzartistid": "id"}, ("A1;A2",)),
        # A single MB ID does not override a list
        ({"artists": ["A1", "A2"], "musicbrainzartistid": "id"}, ("A1", "A2")),
        # Basic singular case
        ({"artist": "A1"}, ("A1",)),
        # Singular heuristic case
        ({"artist": "A1 feat. A2"}, ("A1", "A2")),
        # Singular standard splitting
        ({"artist": "A1; A2"}, ("A1", "A2")),
        # A single MB ID disables splitting for singular too
        ({"artist": "A1;A2", "musicbrainzartistid": "id"}, ("A1;A2",)),
    ],
)
def test_artist_and_artists_tags(raw_tags: dict[str, str], expected: tuple[str]) -> None:
    """Test interplay between plural and singular artist tags."""
    assert _tags_with(raw_tags).artists == expected


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        # Plural always takes precedence
        ({"albumartists": ["A1", "A2"], "albumartist": "A1"}, ("A1", "A2")),
        # Plural undergoes splitting
        ({"albumartists": "A1; A2", "albumartist": "A1"}, ("A1", "A2")),
        # Plural undergoes splitting even as a (one-element) list
        ({"albumartists": ["A1; A2"], "albumartist": "A1"}, ("A1", "A2")),
        # We only split on semicolons
        ({"albumartists": "A1/A2", "albumartist": "A1"}, ("A1/A2",)),
        # Plural is not split by heuristics that should only show up in singular
        ({"albumartists": "A1 feat. A2", "albumartist": "A1"}, ("A1 feat. A2",)),
        # A single MB ID disables splitting
        ({"albumartists": "A1;A2", "musicbrainzalbumartistid": "id"}, ("A1;A2",)),
        # A single MB ID does not override a list
        ({"albumartists": ["A1", "A2"], "musicbrainzalbumartistid": "id"}, ("A1", "A2")),
        # Basic singular case
        ({"albumartist": "A1"}, ("A1",)),
        # Singular heuristic case
        ({"albumartist": "A1 feat. A2"}, ("A1", "A2")),
        # Singular standard splitting
        ({"albumartist": "A1; A2"}, ("A1", "A2")),
        # A single MB ID disables splitting for singular too
        ({"albumartist": "A1;A2", "musicbrainzalbumartistid": "id"}, ("A1;A2",)),
    ],
)
def test_albumartist_and_albumartists_tags(raw_tags: dict[str, str], expected: tuple[str]) -> None:
    """Test interplay between plural and singular albumartist tags."""
    assert _tags_with(raw_tags).album_artists == expected


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        # the release's own date wins, whichever tag format it arrives in
        ({"date": "2015-03-07", "originaldate": "1978-06-01"}, 2015),
        ({"date": "2015-03-07", "tdor": "1978-06-01"}, 2015),
        ({"date": "2015-03-07", "originalyear": "1978"}, 2015),
        # without it, the original release is the best the file offers
        ({"originaldate": "1978-06-01"}, 1978),
        ({"tory": "1978"}, 1978),
        ({"originaldate": "1978-06-01", "originalyear": "1977"}, 1978),
        ({}, None),
    ],
)
def test_album_year(raw_tags: dict[str, str], expected: int | None) -> None:
    """The album year is the date of the release itself, not of the original."""
    assert _tags_with(raw_tags).year == expected


def test_a_compilation_dates_the_album_and_its_tracks_apart() -> None:
    """A track keeps its original release date while the album keeps the compilation's."""
    audio_tags = _tags_with({"date": "2015-03-07", "originaldate": "1978-06-01"})

    assert audio_tags.release_date == datetime(1978, 6, 1, tzinfo=UTC)
    assert audio_tags.year == 2015


async def test_original_release_date_is_read_from_an_id3_file(tmp_path: pathlib.Path) -> None:
    """The ID3 frame holding the original release date is the one ffmpeg does not map."""
    dest = tmp_path / "original_date.mp3"
    shutil.copy(FILE_MP3, dest)
    id3 = ID3(str(dest))  # type: ignore[no-untyped-call]
    id3.setall("TDRC", [TDRC(encoding=3, text=["2015-03-07"])])  # type: ignore[no-untyped-call]
    id3.setall("TDOR", [TDOR(encoding=3, text=["1978-06-01"])])  # type: ignore[no-untyped-call]
    id3.save(v2_version=4)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.release_date == datetime(1978, 6, 1, tzinfo=UTC)
    assert _tags.year == 2015


async def test_original_release_date_is_read_from_an_m4a_file(tmp_path: pathlib.Path) -> None:
    """The original date sits in an iTunes freeform atom, which ffprobe drops."""
    dest = tmp_path / "original_date.m4a"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["\xa9day"] = ["2015-03-07"]
    mp4["----:com.apple.iTunes:originaldate"] = [MP4FreeForm(b"1978-06-01")]  # type: ignore[no-untyped-call]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.release_date == datetime(1978, 6, 1, tzinfo=UTC)
    assert _tags.year == 2015


async def test_audiobook_credits_are_read_from_an_m4b_file(tmp_path: pathlib.Path) -> None:
    """The narrator and writer atoms of an m4b name every person, not just the first."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:NARRATOR"] = [
        MP4FreeForm(b"Jane Reader"),  # type: ignore[no-untyped-call]
        MP4FreeForm(b"John Voice"),  # type: ignore[no-untyped-call]
    ]
    mp4["----:com.apple.iTunes:WRITER"] = [
        MP4FreeForm(b"Jane Austen"),  # type: ignore[no-untyped-call]
        MP4FreeForm(b"John Writer"),  # type: ignore[no-untyped-call]
    ]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.authors == ("Jane Austen", "John Writer")
    assert _tags.narrators == ("Jane Reader", "John Voice")


async def test_audiobook_narrator_falls_back_to_the_composer_atom(tmp_path: pathlib.Path) -> None:
    """Audible style m4b files name the narrator in the composer atom."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["\xa9wrt"] = ["Jane Reader", "John Voice"]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.narrators == ("Jane Reader", "John Voice")


async def test_audiobook_credits_are_read_from_an_mp3_file(tmp_path: pathlib.Path) -> None:
    """A narrator frame wins over the composer frame, and both names survive."""
    dest = tmp_path / "book.mp3"
    shutil.copy(FILE_MP3, dest)
    id3 = ID3(str(dest))  # type: ignore[no-untyped-call]
    id3.add(TXXX(encoding=3, desc="NARRATOR", text=["Jane Reader", "John Voice"]))  # type: ignore[no-untyped-call]
    id3.add(TXXX(encoding=3, desc="WRITER", text=["Jane Austen", "John Writer"]))  # type: ignore[no-untyped-call]
    id3.add(TCOM(encoding=3, text=["Someone Else"]))  # type: ignore[no-untyped-call]
    id3.save(v2_version=4)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.authors == ("Jane Austen", "John Writer")
    assert _tags.narrators == ("Jane Reader", "John Voice")


async def test_audiobook_narrator_falls_back_to_the_composer_frame(tmp_path: pathlib.Path) -> None:
    """The composer frame is null separated, so both narrators have to come through."""
    dest = tmp_path / "book.mp3"
    shutil.copy(FILE_MP3, dest)
    id3 = ID3(str(dest))  # type: ignore[no-untyped-call]
    id3.add(TCOM(encoding=3, text=["Jane Reader", "John Voice"]))  # type: ignore[no-untyped-call]
    id3.save(v2_version=4)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.narrators == ("Jane Reader", "John Voice")


async def test_audiobook_credits_are_read_from_a_flac_file(tmp_path: pathlib.Path) -> None:
    """Vorbis comments repeat a field per name."""
    dest = tmp_path / "book.flac"
    shutil.copy(FILE_FLAC, dest)
    flac = FLAC(str(dest))  # type: ignore[no-untyped-call]
    flac["NARRATOR"] = ["Jane Reader", "John Voice"]
    flac["WRITER"] = ["Jane Austen", "John Writer"]
    flac.save()

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.authors == ("Jane Austen", "John Writer")
    assert _tags.narrators == ("Jane Reader", "John Voice")


def test_audiobook_credits_are_read_from_a_wavpack_file(tmp_path: pathlib.Path) -> None:
    """
    APEv2 separates the names with a null byte.

    Uses parse_tags_mutagen directly since the minimal WavPack fixture
    does not contain valid audio data for ffprobe to parse.
    """
    dest = tmp_path / "book.wv"
    shutil.copy(FILE_WV, dest)
    ape = APEv2(str(dest))  # type: ignore[no-untyped-call]
    ape["NARRATOR"] = ["Jane Reader", "John Voice"]
    ape["WRITER"] = ["Jane Austen", "John Writer"]
    ape.save(str(dest))

    result = parse_tags_mutagen(str(dest))

    assert result.get("narrators") == ["Jane Reader", "John Voice"]
    assert result.get("writers") == ["Jane Austen", "John Writer"]


def test_parse_tags_mutagen_through_a_descriptor_keeps_the_format(tmp_path: pathlib.Path) -> None:
    """A FLAC file with an ID3 header in front is read as FLAC, also through its descriptor."""
    dest = tmp_path / "id3-in-front.flac"
    shutil.copy(FILE_FLAC, dest)
    id3 = ID3()  # type: ignore[no-untyped-call]
    id3.add(TCOM(encoding=3, text="Composer"))  # type: ignore[no-untyped-call]
    id3.save(str(dest))
    expected = parse_tags_mutagen(str(dest))

    fd = os.open(dest, os.O_RDONLY)
    try:
        result = parse_tags_mutagen(str(dest), fd)
    finally:
        os.close(fd)

    assert expected
    assert result == expected


async def test_audiobook_author_falls_back_to_the_album_artist(tmp_path: pathlib.Path) -> None:
    """Taggers without a writer field reach for the album artist."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.authors == ("MyArtist",)
    assert _tags.narrators == ()


async def test_audiobook_author_is_not_invented_from_the_filename() -> None:
    """An author becomes a real artist, so an untagged book may not name one."""
    filename = str(RESOURCES_DIR.joinpath("MyArtist - MyTitle without Tags.mp3"))

    _tags = await tags.async_parse_tags(filename)

    assert _tags.artists == ("MyArtist",)
    assert _tags.authors == ()


async def test_audiobook_author_is_never_the_unknown_artist() -> None:
    """The unknown artist placeholder may not end up in the library as an author."""
    filename = str(RESOURCES_DIR.joinpath("test.mp3"))

    _tags = await tags.async_parse_tags(filename)

    assert _tags.artists == (UNKNOWN_ARTIST,)
    assert _tags.authors == ()


async def test_audiobook_series_is_read_from_an_m4b_file(tmp_path: pathlib.Path) -> None:
    """The series atoms of an m4b are freeform, which ffprobe only sometimes surfaces."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series"] = [MP4FreeForm(b"The Expanse")]  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series-Part"] = [MP4FreeForm(b"3")]  # type: ignore[no-untyped-call]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert (_tags.series, _tags.series_part) == ("The Expanse", 3.0)


async def test_audiobook_series_is_read_from_an_mp3_file(tmp_path: pathlib.Path) -> None:
    """MP3 keeps the series in user defined frames."""
    dest = tmp_path / "book.mp3"
    shutil.copy(FILE_MP3, dest)
    id3 = ID3(str(dest))  # type: ignore[no-untyped-call]
    id3.add(TXXX(encoding=3, desc="SERIES", text=["The Expanse"]))  # type: ignore[no-untyped-call]
    id3.add(TXXX(encoding=3, desc="SERIES-PART", text=["3"]))  # type: ignore[no-untyped-call]
    id3.save(v2_version=4)

    _tags = await tags.async_parse_tags(str(dest))

    assert (_tags.series, _tags.series_part) == ("The Expanse", 3.0)


async def test_audiobook_series_is_read_from_a_flac_file(tmp_path: pathlib.Path) -> None:
    """Vorbis comments name the series fields directly."""
    dest = tmp_path / "book.flac"
    shutil.copy(FILE_FLAC, dest)
    flac = FLAC(str(dest))  # type: ignore[no-untyped-call]
    flac["SERIES"] = ["The Expanse"]
    flac["SERIES-PART"] = ["3"]
    flac.save()

    _tags = await tags.async_parse_tags(str(dest))

    assert (_tags.series, _tags.series_part) == ("The Expanse", 3.0)


def test_audiobook_series_is_read_from_a_wavpack_file(tmp_path: pathlib.Path) -> None:
    """
    APEv2 names the series fields directly too.

    Uses parse_tags_mutagen directly since the minimal WavPack fixture
    does not contain valid audio data for ffprobe to parse.
    """
    dest = tmp_path / "book.wv"
    shutil.copy(FILE_WV, dest)
    ape = APEv2(str(dest))  # type: ignore[no-untyped-call]
    ape["SERIES"] = "The Expanse"
    ape["SERIES-PART"] = "3"
    ape.save(str(dest))

    result = parse_tags_mutagen(str(dest))

    assert result.get("series") == "The Expanse"
    assert result.get("seriespart") == "3"


async def test_audiobook_series_sequence_may_be_fractional(tmp_path: pathlib.Path) -> None:
    """A novella between two books is tagged 1.5."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series"] = [MP4FreeForm(b"The Expanse")]  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series-Part"] = [MP4FreeForm(b"1.5")]  # type: ignore[no-untyped-call]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.series_part == 1.5


async def test_audiobook_series_sequence_keeps_a_non_numeric_value(
    tmp_path: pathlib.Path,
) -> None:
    """Not every tagger numbers the parts."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series"] = [MP4FreeForm(b"Discworld")]  # type: ignore[no-untyped-call]
    mp4["----:com.apple.iTunes:Series-Part"] = [MP4FreeForm(b"Guards")]  # type: ignore[no-untyped-call]
    mp4.save()  # type: ignore[no-untyped-call]

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.series_part == "Guards"


async def test_audiobook_without_a_series_tag_has_none() -> None:
    """No series tag must not end up clearing what is stored."""
    _tags = await tags.async_parse_tags(FILE_M4A)

    assert (_tags.series, _tags.series_part) == (None, None)


@pytest.mark.parametrize(
    "input_file",
    [
        "concat:/etc/passwd|/etc/hosts",
        "rtsp://host/x",
        "https://host/cover.jpg\r\nX-Injected: 1\r\n",
    ],
)
async def test_get_embedded_image_refuses_non_file_input(input_file: str) -> None:
    """Anything other than an existing local file or a clean http(s) URL never reaches ffmpeg."""
    with patch("music_assistant.helpers.tags.AsyncProcess") as mock_process:
        assert await get_embedded_image(input_file) is None
    mock_process.assert_not_called()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
@pytest.mark.parametrize("over_http", [False, True], ids=["local", "http"])
async def test_get_embedded_image_extracts_cover_with_protocol_whitelist(
    tmp_path: pathlib.Path, over_http: bool
) -> None:
    """Embedded art is extracted with ffmpeg restricted to the protocols of its source."""
    track_path = str(tmp_path / "track.mp3")
    _create_mp3_with_cover(tmp_path, track_path)

    with patch("music_assistant.helpers.tags.AsyncProcess", wraps=AsyncProcess) as spy:
        if over_http:
            app = web.Application()
            app.router.add_static("/", str(tmp_path))
            async with TestServer(app) as server:
                img_data = await get_embedded_image(str(server.make_url("/track.mp3")))
        else:
            img_data = await get_embedded_image(track_path)

    assert img_data
    assert img_data.startswith(b"\xff\xd8")
    args = spy.call_args.args[0]
    assert args.index("-protocol_whitelist") < args.index("-i")
    expected_whitelist = "http,https,tcp,tls" if over_http else "file"
    assert args[args.index("-protocol_whitelist") + 1] == expected_whitelist
    if over_http:
        assert args[args.index("-user_agent") + 1] == MASS_USER_AGENT
        assert args.index("-user_agent") < args.index("-i")
    else:
        assert "-user_agent" not in args


@pytest.mark.parametrize("opener", [None, os.open], ids=["path", "descriptor"])
async def test_mp4_cover_art_without_an_image_type_is_found(
    tmp_path: pathlib.Path, opener: Callable[[str, int], int] | None
) -> None:
    """Chapter and Verse audiobooks store their cover without an image type, which FFmpeg skips."""
    dest = tmp_path / "book.m4b"
    shutil.copy(FILE_M4A, dest)
    cover = BytesIO()
    Image.new("RGB", (32, 32), (255, 0, 0)).save(cover, "JPEG")
    mp4 = MP4(str(dest))  # type: ignore[no-untyped-call]
    mp4["covr"] = [MP4Cover(cover.getvalue(), AtomDataType.IMPLICIT)]  # type: ignore[no-untyped-call]
    mp4.save()  # type: ignore[no-untyped-call]

    assert (await tags.async_parse_tags(str(dest))).has_cover_image
    assert await get_embedded_image(str(dest), opener=opener) == cover.getvalue()


def _create_mp3_with_cover(tmp_path: pathlib.Path, track_path: str) -> None:
    """Create a short mp3 file with a generated cover image embedded."""
    cover_path = str(tmp_path / "cover.png")
    Image.new("RGB", (32, 32), (255, 0, 0)).save(cover_path, "PNG")
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-t",
            "0.1",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-i",
            cover_path,
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "libmp3lame",
            "-c:v",
            "mjpeg",
            "-id3v2_version",
            "3",
            track_path,
        ],
        check=True,
        capture_output=True,
    )


def _audio_tags_with(raw_tags: dict[str, Any]) -> tags.AudioTags:
    return tags.AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="flac",
        bit_rate=None,
        duration=180.0,
        tags=raw_tags,
        has_cover_image=False,
        filename="track.flac",
    )


@pytest.mark.parametrize(
    ("value", "expected_gain"),
    [
        ("-9.75 dB", -9.75),
        ("-9.75dB", -9.75),
        ("-9.75DB", -9.75),
        ("+3.20 dB", 3.2),
        ("-9.75", -9.75),
        (" -9.75 dB ", -9.75),
    ],
)
def test_replaygain_gain_tags_accept_unit_variants(value: str, expected_gain: float) -> None:
    """ReplayGain track and album gain tags parse with or without a space before dB."""
    audio_tags = _audio_tags_with({"replaygaintrackgain": value, "replaygainalbumgain": value})
    assert audio_tags.track_loudness == pytest.approx(-18 - expected_gain)
    assert audio_tags.track_album_loudness == pytest.approx(-18 - expected_gain)


@pytest.mark.parametrize("value", ["dB", "loud", ""])
def test_replaygain_gain_tags_without_number_are_ignored(value: str) -> None:
    """A ReplayGain gain tag without a number yields no loudness."""
    audio_tags = _audio_tags_with({"replaygaintrackgain": value, "replaygainalbumgain": value})
    assert audio_tags.track_loudness is None
    assert audio_tags.track_album_loudness is None


def test_split_items_splits_on_nul() -> None:
    """A NUL-separated tag value (ID3v2.4 style, also seen in Vorbis comments) is split."""
    assert split_items("Rock\x00Disco;Funk", allow_unsafe_splitters=True) == (
        "Rock",
        "Disco",
        "Funk",
    )


WMA_ARTIST_MBIDS = ("b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d", "0383dadf-2a4e-4d10-a46a-e9e041da8eb3")


def _make_wma(path: pathlib.Path) -> None:
    """Create a short WMA file without tags."""
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.5",
            "-c:a", "wmav2", "-fflags", "+bitexact", "-map_metadata", "-1", str(path),
        ],
        check=True,
    )  # fmt: skip


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_wma_tags_written_by_picard_are_read_in_full(tmp_path: pathlib.Path) -> None:
    """The tags Picard writes to a WMA file are read in full, also those ffprobe drops."""
    dest = tmp_path / "track.wma"
    _make_wma(dest)
    asf = ASF(str(dest))  # type: ignore[no-untyped-call]
    asf["Author"] = "Artist One & Artist Two"
    asf["WM/ARTISTS"] = ["Artist One", "Artist Two"]
    asf["MusicBrainz/Artist Id"] = list(WMA_ARTIST_MBIDS)
    asf["WM/Genre"] = ["Rock", "Pop"]
    asf["WM/Year"] = "2015-03-07"
    asf["WM/OriginalReleaseTime"] = "1978-06-01"
    asf["WM/ISRC"] = "USRC17607839"
    asf["WM/Barcode"] = "012345678905"
    asf["WM/Lyrics"] = "Some lyrics"
    asf["WM/IsCompilation"] = "1"
    asf["WM/TitleSortOrder"] = "Title, The"
    asf["WM/ArtistSortOrder"] = ["One, Artist", "Two, Artist"]
    asf.save()

    _tags = await tags.async_parse_tags(str(dest))

    assert _tags.artists == ("Artist One", "Artist Two")
    assert _tags.musicbrainz_artistids == WMA_ARTIST_MBIDS
    assert _tags.genres == ("Rock", "Pop")
    assert _tags.year == 2015
    assert _tags.release_date == datetime(1978, 6, 1, tzinfo=UTC)
    assert _tags.isrc == ("USRC17607839",)
    assert _tags.barcode == "0012345678905"
    assert _tags.lyrics == "Some lyrics"
    assert _tags.is_compilation
    assert _tags.title_sort == "Title, The"
    assert _tags.artist_sort_names == ("One, Artist", "Two, Artist")


def test_parse_asf_tags_multi_value_author_and_album_artist() -> None:
    """Several values of Author or WM/AlbumArtist name one artist each."""
    asf_tags = ASFTags()
    asf_tags["Author"] = ["Artist One", "Artist Two"]
    asf_tags["WM/AlbumArtist"] = ["Album Artist One", "Album Artist Two"]

    result = _parse_asf_tags(asf_tags)

    assert result["artists"] == ["Artist One", "Artist Two"]
    assert result["albumartists"] == ["Album Artist One", "Album Artist Two"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("0", False),
        (True, True),
        (False, False),
    ],
)
def test_parse_asf_tags_compilation_flag(value: str | bool, expected: bool) -> None:
    """The compilation flag is read as the text Picard writes and as the bool ASF defines."""
    asf_tags = ASFTags()
    asf_tags["WM/IsCompilation"] = [value]

    assert _tags_with(_parse_asf_tags(asf_tags)).is_compilation is expected


def test_work_and_bpm_properties() -> None:
    """Work and BPM tags surface as typed properties, unset when absent."""
    parsed = _tags_with({"work": "Symphony No. 9", "bpm": "128"})
    assert parsed.work == "Symphony No. 9"
    assert parsed.bpm == 128.0
    parsed = _tags_with({})
    assert parsed.work is None
    assert parsed.bpm is None


@pytest.mark.parametrize(
    ("raw_tags", "expected_work", "expected_bpm"),
    [
        ({"work": "  Moonlight Sonata  ", "bpm": "72"}, "Moonlight Sonata", 72.0),
        ({"work": "", "bpm": ""}, None, None),
        ({"bpm": "not-a-number"}, None, None),
        ({"bpm": "0"}, None, None),
        ({"bpm": "-5"}, None, None),
        ({"bpm": "128.5"}, None, 128.5),
    ],
)
def test_work_and_bpm_edge_cases(
    raw_tags: dict[str, str], expected_work: str | None, expected_bpm: float | None
) -> None:
    """Blank and unparsable work/BPM values read as unset, never as errors."""
    parsed = _tags_with(raw_tags)
    assert parsed.work == expected_work
    assert parsed.bpm == expected_bpm


def test_id3_work_and_bpm_parsed() -> None:
    """ID3 TIT1 (work) and TBPM (bpm) land in the tags dict."""
    frames = {
        "TIT1": TIT1(encoding=3, text=["Ember Work"]),
        "TBPM": TBPM(encoding=3, text=["128"]),
    }
    mock_tags = MagicMock()
    mock_tags.get = lambda key: frames.get(key)
    mock_tags.getall = lambda _frame: []
    result = _parse_id3_tags(mock_tags)
    assert result.get("work") == "Ember Work"
    assert result.get("bpm") == "128"


def test_vorbis_work_and_bpm_parsed() -> None:
    """Vorbis WORK and BPM comments land in the tags dict."""
    mock_tags = _create_mock_vorbis_tags({"WORK": ["Ember Field"], "BPM": ["98"]})
    result = _parse_vorbis_tags(mock_tags)
    assert result.get("work") == "Ember Field"
    assert result.get("bpm") == "98"


def test_mp4_work_and_bpm_parsed() -> None:
    """MP4 wrk atom (work) and tmpo atom (bpm) land in the tags dict."""
    mock_tags = _create_mock_mp4_tags({"\u00a9wrk": ["Ember Atom"], "tmpo": [120]})
    result = _parse_mp4_tags(mock_tags)
    assert result.get("work") == "Ember Atom"
    assert result.get("bpm") == 120
