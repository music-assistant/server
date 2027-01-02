"""Test we can parse Open Subsonic models into Music Assistant models."""

import json
import logging
import pathlib
from typing import TYPE_CHECKING

import aiofiles
import pytest
from libopensonic.media import (
    AlbumID3,
    AlbumInfo,
    ArtistID3,
    ArtistInfo2,
    Child,
    Lyrics,
    Playlist,
    PodcastChannel,
    PodcastEpisode,
    StructuredLyrics,
)
from libopensonic.media.media_types import InternetRadioStation

from music_assistant.helpers.lyrics import TrackLyrics
from music_assistant.providers.opensubsonic.parsers import (
    parse_album,
    parse_artist,
    parse_epsiode,
    parse_playlist,
    parse_podcast,
    parse_radio,
    parse_structured_lyrics,
    parse_track,
    parse_word_lyrics,
)

if TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures"
ARTIST_FIXTURES = list(FIXTURES_DIR.glob("artists/*.artist.json"))
ALBUM_FIXTURES = list(FIXTURES_DIR.glob("albums/*.album.json"))
PLAYLIST_FIXTURES = list(FIXTURES_DIR.glob("playlists/*.playlist.json"))
PODCAST_FIXTURES = list(FIXTURES_DIR.glob("podcasts/*.podcast.json"))
EPISODE_FIXTURES = list(FIXTURES_DIR.glob("episodes/*.episode.json"))
TRACK_FIXTURES = list(FIXTURES_DIR.glob("tracks/*.track.json"))
LYRICS_FIXTURES = list(FIXTURES_DIR.glob("lyrics/*.lyrics.json"))
STRUCTURED_LYRICS_FIXTURES = list(FIXTURES_DIR.glob("structured-lyrics/*.structured-lyrics.json"))

_LOGGER = logging.getLogger(__name__)


@pytest.mark.parametrize("example", ARTIST_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_artists(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse artists."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        artist = ArtistID3.from_json(await fp.read())

    parsed = parse_artist("xx-instance-id-xx", artist).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed

    # Find the corresponding info file
    example_info = example.with_suffix("").with_suffix(".info.json")
    async with aiofiles.open(example_info, encoding="utf-8") as fp:
        artist_info = ArtistInfo2.from_json(await fp.read())

    parsed = parse_artist("xx-instance-id-xx", artist, artist_info).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", ALBUM_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_albums(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse albums."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        album = AlbumID3.from_json(await fp.read())

    parsed = parse_album(_LOGGER, "xx-instance-id-xx", album).to_dict()
    # sort external Ids and genres to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    parsed["metadata"]["genres"].sort()
    assert snapshot == parsed

    # Find the corresponding info file
    example_info = example.with_suffix("").with_suffix(".info.json")
    async with aiofiles.open(example_info, encoding="utf-8") as fp:
        album_info = AlbumInfo.from_json(await fp.read())

    parsed = parse_album(_LOGGER, "xx-instance-id-xx", album, album_info).to_dict()
    # sort external Ids and genres to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    parsed["metadata"]["genres"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", PLAYLIST_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_playlist(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse Playlists."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        playlist = Playlist.from_json(await fp.read())

    parsed = parse_playlist("xx-instance-id-xx", playlist).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", PODCAST_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_podcast(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse Podcasts."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        podcast = PodcastChannel.from_json(await fp.read())

    parsed = parse_podcast("xx-instance-id-xx", podcast).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", EPISODE_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_episode(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse Podcast Episodes."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        episode = PodcastEpisode.from_json(await fp.read())

    example_channel = example.with_suffix("").with_suffix(".podcast.json")
    async with aiofiles.open(example_channel, encoding="utf-8") as fp:
        channel = PodcastChannel.from_json(await fp.read())

    parsed = parse_epsiode("xx-instance-id-xx", episode, channel).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


def test_parse_radio() -> None:
    """Test we can parse an internet radio station into a Music Assistant radio item."""
    station = InternetRadioStation(
        id="station-1",
        name="Sample Station",
        stream_url="https://example.com/stream",
        home_page_url="https://example.com",
        cover_art="/cover.jpg",
    )

    parsed = parse_radio("xx-instance-id-xx", station)
    images = parsed.metadata.images
    assert parsed.item_id == "station-1"
    assert parsed.name == "Sample Station"
    assert parsed.provider == "xx-instance-id-xx"
    assert parsed.uri == "https://example.com/stream"
    assert images is not None
    assert images[0].path == "/cover.jpg"
    assert parsed.provider_mappings


@pytest.mark.parametrize("example", TRACK_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_track(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test we can parse Tracks."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        song = Child.from_json(await fp.read())

    parsed = parse_track(_LOGGER, "xx-instance-id-xx", song).to_dict()
    # sort external Ids, genres, and performers to ensure they are always in the same
    # order for snapshot testing
    parsed["external_ids"].sort()
    parsed["metadata"]["genres"].sort()
    parsed["metadata"]["performers"].sort()
    assert snapshot == parsed

    example_album = example.with_suffix("").with_suffix(".album.json")
    async with aiofiles.open(example_album, encoding="utf-8") as fp:
        album = AlbumID3.from_json(await fp.read())

    parsed = parse_track(
        _LOGGER, "xx-instance-id-xx", song, parse_album(_LOGGER, "xx-instance-id-xx", album)
    ).to_dict()
    # sort external Ids, genres, and performers to ensure they are always in the same
    # order for snapshot testing
    parsed["external_ids"].sort()
    parsed["metadata"]["genres"].sort()
    parsed["metadata"]["performers"].sort()
    if parsed.get("album"):
        parsed["album"]["external_ids"].sort()
        parsed["album"]["metadata"]["genres"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", LYRICS_FIXTURES, ids=lambda val: str(val.stem))
async def test_lyrics(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test that we can handle unstructured lyrics."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        lyrics = Lyrics.from_json(await fp.read())

    example_track = example.with_suffix("").with_suffix(".track.json")
    async with aiofiles.open(example_track, encoding="utf-8") as fp:
        track = Child.from_json(await fp.read())

    parsed = parse_track(
        _LOGGER, "xx-instance-id-xx", track, None, TrackLyrics(plain=lyrics.value)
    ).to_dict()
    parsed["external_ids"].sort()
    parsed["metadata"]["genres"].sort()
    parsed["metadata"]["performers"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", STRUCTURED_LYRICS_FIXTURES, ids=lambda val: str(val.stem))
async def test_structured_lyrics(example: pathlib.Path, snapshot: SnapshotAssertion) -> None:
    """Test that we can handle structured lyrics."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        lyrics = StructuredLyrics.from_json(await fp.read())

    parsed, _ = parse_structured_lyrics(lyrics)
    assert snapshot == parsed


async def test_parse_track_with_bracketed_album_name() -> None:
    """Test a track on Navidrome's "[Unknown Album]" keeps its plain title."""
    async with aiofiles.open(FIXTURES_DIR / "tracks/no-version.album.json", encoding="utf-8") as fp:
        album_data = json.loads(await fp.read())
    album_data["name"] = "[Unknown Album]"
    album = parse_album(_LOGGER, "xx-instance-id-xx", AlbumID3.from_dict(album_data))

    async with aiofiles.open(FIXTURES_DIR / "tracks/no-version.track.json", encoding="utf-8") as fp:
        song = Child.from_json(await fp.read())
    track = parse_track(_LOGGER, "xx-instance-id-xx", song, album)

    assert (album.name, album.version) == ("[Unknown Album]", "")
    assert (track.name, track.version) == ('"polar expedition"', "")


def test_parse_word_lyrics() -> None:
    """Test that cues become word-level lyrics with their agent and timing."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "kind": "main",
            "agents": [{"id": "lead", "role": "main"}],
            "line": [{"start": 18890, "value": "We're no strangers to love"}],
            "cueLine": [
                {
                    "index": 0,
                    "start": 18890,
                    "end": 22820,
                    "agentId": "lead",
                    "value": "We're no strangers to love",
                    "cue": [
                        {
                            "start": 18890,
                            "end": 19250,
                            "byteStart": 0,
                            "byteEnd": 5,
                            "value": "We're ",
                        },
                        {
                            "start": 19250,
                            "end": 22820,
                            "byteStart": 6,
                            "byteEnd": 27,
                            "value": "no strangers to love",
                        },
                    ],
                }
            ],
        }
    )

    document = parse_word_lyrics(lyrics)

    assert document is not None
    assert document.kind == "main"
    assert document.language == "en"
    assert document.agents is not None
    assert document.agents[0].id == "lead"
    line = document.lines[0]
    assert line.start == 18.89
    assert line.end == 22.82
    assert line.agent_id == "lead"
    assert line.words is not None
    assert [word.text for word in line.words] == ["We're ", "no strangers to love"]
    assert [word.start for word in line.words] == [18.89, 19.25]
    assert "".join(word.text for word in line.words) == line.text


def test_parse_word_lyrics_without_cues() -> None:
    """Test that line-only lyrics do not become a word-level document."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "line": [{"start": 1000, "value": "line"}],
        }
    )
    assert parse_word_lyrics(lyrics) is None


def test_parse_word_lyrics_applies_positive_offset_sooner() -> None:
    """Test that a positive OpenSubsonic offset moves word timing earlier."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "offset": 500,
            "line": [{"start": 1000, "end": 2000, "value": "hello"}],
            "cueLine": [
                {
                    "index": 0,
                    "start": 1000,
                    "end": 2000,
                    "value": "hello",
                    "cue": [
                        {
                            "start": 1000,
                            "end": 2000,
                            "byteStart": 0,
                            "byteEnd": 4,
                            "value": "hello",
                        }
                    ],
                }
            ],
        }
    )

    document = parse_word_lyrics(lyrics)

    assert document is not None
    line = document.lines[0]
    assert line.start == 0.5
    assert line.end == 1.5
    assert line.words is not None
    assert line.words[0].start == 0.5
    assert line.words[0].end == 1.5


def test_parse_structured_lyrics_applies_positive_offset_sooner() -> None:
    """Test that line-level lyrics use the same positive-offset direction."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "offset": 500,
            "line": [{"start": 1000, "value": "hello"}],
        }
    )
    parsed, _ = parse_structured_lyrics(lyrics)
    assert parsed == "[00:00.50]hello"


def test_parse_word_lyrics_keeps_parallel_agents() -> None:
    """Test that a backing cueLine sharing an index becomes its own line."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "agents": [
                {"id": "lead", "role": "main"},
                {"id": "backing", "role": "bg"},
            ],
            "line": [{"start": 1000, "value": "Hello echo"}],
            "cueLine": [
                {
                    "index": 0,
                    "start": 1000,
                    "end": 3000,
                    "agentId": "lead",
                    "value": "Hello",
                    "cue": [
                        {
                            "start": 1000,
                            "end": 3000,
                            "byteStart": 0,
                            "byteEnd": 4,
                            "value": "Hello",
                        }
                    ],
                },
                {
                    "index": 0,
                    "start": 1000,
                    "end": 3000,
                    "agentId": "backing",
                    "value": "echo",
                    "cue": [
                        {
                            "start": 2000,
                            "end": 2500,
                            "byteStart": 0,
                            "byteEnd": 3,
                            "value": "echo",
                        }
                    ],
                },
            ],
        }
    )

    document = parse_word_lyrics(lyrics)

    assert document is not None
    assert len(document.lines) == 2
    assert document.lines[0].agent_id == "lead"
    assert document.lines[0].text == "Hello"
    assert document.lines[0].words is not None
    assert [word.text for word in document.lines[0].words] == ["Hello"]
    assert document.lines[1].agent_id == "backing"
    assert document.lines[1].text == "echo"
    assert document.lines[1].start == 1.0


def test_parse_word_lyrics_keeps_untimed_text_between_cues() -> None:
    """Test that untimed text between cues stays in the rendered line."""
    lyrics = StructuredLyrics.from_dict(
        {
            "lang": "en",
            "synced": True,
            "line": [{"start": 0, "value": "Oh love love me tonight"}],
            "cueLine": [
                {
                    "index": 0,
                    "start": 0,
                    "end": 2400,
                    "value": "Oh love love me tonight",
                    "cue": [
                        {"start": 0, "end": 300, "byteStart": 0, "byteEnd": 1, "value": "Oh"},
                        {
                            "start": 900,
                            "end": 1300,
                            "byteStart": 8,
                            "byteEnd": 11,
                            "value": "love",
                        },
                        {
                            "start": 1300,
                            "end": 1600,
                            "byteStart": 13,
                            "byteEnd": 14,
                            "value": "me",
                        },
                        {
                            "start": 1600,
                            "end": 2400,
                            "byteStart": 16,
                            "byteEnd": 22,
                            "value": "tonight",
                        },
                    ],
                }
            ],
        }
    )

    document = parse_word_lyrics(lyrics)

    assert document is not None
    line = document.lines[0]
    assert line.words is not None
    assert [word.text for word in line.words] == [
        "Oh",
        " love ",
        "love",
        " ",
        "me",
        " ",
        "tonight",
    ]
    assert "".join(word.text for word in line.words) == line.text
