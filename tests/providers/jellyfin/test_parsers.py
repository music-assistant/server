"""Test we can parse Jellyfin models into Music Assistant models."""

import json
import logging
import pathlib
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING, Any, cast

import aiofiles
import aiohttp
import pytest
from aiojellyfin import Artist, Connection
from aiojellyfin import Track as JellyTrack
from aiojellyfin.session import SessionConfiguration
from mashumaro.codecs.json import JSONDecoder
from music_assistant_models.enums import ContentType

from music_assistant.providers.jellyfin.const import (
    ITEM_KEY_CONTAINER,
    ITEM_KEY_MEDIA_CHANNELS,
    ITEM_KEY_MEDIA_CODEC,
    ITEM_KEY_MEDIA_SOURCES,
    ITEM_KEY_MEDIA_STREAM_TYPE,
    ITEM_KEY_MEDIA_STREAMS,
)
from music_assistant.providers.jellyfin.parsers import (
    audio_format,
    parse_album,
    parse_artist,
    parse_loudness,
    parse_lyrics,
    parse_track,
)

if TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures"
ARTIST_FIXTURES = list(FIXTURES_DIR.glob("artists/*.json"))
ALBUM_FIXTURES = list(FIXTURES_DIR.glob("albums/*.json"))
TRACK_FIXTURES = list(FIXTURES_DIR.glob("tracks/*.json"))

ARTIST_DECODER = JSONDecoder(Artist)

_LOGGER = logging.getLogger(__name__)


@pytest.fixture
async def connection() -> AsyncGenerator[Connection]:
    """Spin up a dummy connection."""
    async with aiohttp.ClientSession() as session:
        session_config = SessionConfiguration(
            session=session,
            url="http://localhost:1234",
            app_name="X",
            app_version="0.0.0",
            device_id="X",
            device_name="localhost",
        )
        yield Connection(session_config, "USER_ID", "ACCESS_TOKEN")


@pytest.mark.parametrize("example", ARTIST_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_artists(
    example: pathlib.Path, connection: Connection, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse artists."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        raw_data = ARTIST_DECODER.decode(await fp.read())
    parsed = parse_artist(_LOGGER, "xx-instance-id-xx", connection, raw_data).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", ALBUM_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_albums(
    example: pathlib.Path, connection: Connection, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse albums."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        raw_data = ARTIST_DECODER.decode(await fp.read())
    parsed = parse_album(_LOGGER, "xx-instance-id-xx", connection, raw_data).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"].sort()
    assert snapshot == parsed


@pytest.mark.parametrize("example", TRACK_FIXTURES, ids=lambda val: str(val.stem))
async def test_parse_tracks(
    example: pathlib.Path, connection: Connection, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse tracks."""
    async with aiofiles.open(example, encoding="utf-8") as fp:
        raw_data = ARTIST_DECODER.decode(await fp.read())
    parsed = parse_track(_LOGGER, "xx-instance-id-xx", connection, raw_data).to_dict()
    # sort external Ids to ensure they are always in the same order for snapshot testing
    parsed["external_ids"]
    assert snapshot == parsed


@pytest.mark.parametrize("parse", [parse_artist, parse_album, parse_track])
async def test_parse_without_provider_ids(
    parse: Callable[..., Any], connection: Connection
) -> None:
    """Test an item that comes without the ProviderIds key is parsed without external ids."""
    item = {"Id": "1", "Name": "Name", "ImageTags": {}, "ArtistItems": [], "CanDownload": True}
    assert not parse(_LOGGER, "xx-instance-id-xx", connection, item).external_ids


async def test_parse_loudness_from_fixture() -> None:
    """Test track loudness is derived from the fixture's ReplayGain track gain."""
    # plain json keeps the float gain that aiojellyfin's decoder would truncate
    fixture = FIXTURES_DIR / "tracks" / "do_i_wanna_know.json"
    async with aiofiles.open(fixture, encoding="utf-8") as fp:
        raw_data = json.loads(await fp.read())
    result = parse_loudness(cast("JellyTrack", raw_data))
    assert result is not None
    assert result[0] == pytest.approx(-9.6)
    assert result[1] is None


@pytest.mark.parametrize(
    ("track", "expected"),
    [
        ({"NormalizationGain": -8.4}, (-9.6, None)),
        ({"NormalizationGain": -8.4, "AlbumNormalizationGain": -10.0}, (-9.6, -8.0)),
        ({"NormalizationGain": -11}, (-7.0, None)),
    ],
)
def test_parse_loudness(track: dict[str, Any], expected: tuple[float, float | None]) -> None:
    """Test ReplayGain gains are converted to loudness relative to -18 LUFS."""
    result = parse_loudness(cast("JellyTrack", track))
    assert result is not None
    assert result[0] == pytest.approx(expected[0])
    assert result[1] == (pytest.approx(expected[1]) if expected[1] is not None else None)


@pytest.mark.parametrize("track", [{"AlbumNormalizationGain": -10.0}, {"NormalizationGain": None}])
def test_parse_loudness_without_gain(track: dict[str, Any]) -> None:
    """Test no loudness is returned when Jellyfin has no track gain."""
    assert parse_loudness(cast("JellyTrack", track)) is None


async def test_parse_track_does_not_leak_access_token(connection: Connection) -> None:
    """Parsed tracks must not expose the Jellyfin access token to API clients."""
    async with aiofiles.open(FIXTURES_DIR / "tracks/do_i_wanna_know.json", encoding="utf-8") as fp:
        raw_data = ARTIST_DECODER.decode(await fp.read())
    track = parse_track(_LOGGER, "xx-instance-id-xx", connection, raw_data)
    urls = [mapping.url for mapping in track.provider_mappings]
    urls += [image.path for image in track.metadata.images or []]
    assert urls
    assert not any("ACCESS_TOKEN" in str(url) for url in urls)


def test_audio_format_empty_mediastreams() -> None:
    """Test audio_format handles empty MediaStreams array."""
    # Track with empty MediaStreams
    track: dict[str, Any] = {
        ITEM_KEY_MEDIA_STREAMS: [],
    }
    result = audio_format(track)  # type: ignore[arg-type]

    # Verify no exception is raised and result has expected attributes
    assert result is not None
    assert hasattr(result, "content_type")


@pytest.mark.parametrize("channels", [{}, {ITEM_KEY_MEDIA_CHANNELS: 0}])
def test_audio_format_missing_channels(channels: dict[str, int]) -> None:
    """Test audio_format applies default when Channels is missing or reported as zero."""
    track: dict[str, Any] = {
        ITEM_KEY_MEDIA_SOURCES: [{ITEM_KEY_CONTAINER: "mp3"}],
        ITEM_KEY_MEDIA_STREAMS: [
            {
                ITEM_KEY_MEDIA_STREAM_TYPE: "Audio",
                ITEM_KEY_MEDIA_CODEC: "mp3",
                "SampleRate": 48000,
                "BitDepth": 16,
                "BitRate": 320000,
                **channels,
            }
        ],
    }
    result = audio_format(track)  # type: ignore[arg-type]

    # Verify defaults are applied correctly
    assert result is not None
    assert result.channels == 2  # Default stereo
    assert result.sample_rate == 48000
    assert result.bit_depth == 16
    assert result.bit_rate == 320  # AudioFormat converts bps to kbps automatically


def test_audio_format_wav_container_not_treated_as_raw_pcm() -> None:
    """A WAV/PCM source must report the container so ffmpeg does not read it as raw PCM."""
    # content_type must be the container (wav), not the codec (pcm_s24le): a PCM content_type
    # makes the ffmpeg pipeline read the stream as headerless raw PCM, so the WAV header and
    # embedded cover art get decoded as samples -> white noise. The embedded cover art is also
    # why the audio stream is not first: the parser must pick the stream by Type, not index 0.
    track: dict[str, Any] = {
        ITEM_KEY_MEDIA_SOURCES: [{ITEM_KEY_CONTAINER: "wav"}],
        ITEM_KEY_MEDIA_STREAMS: [
            {ITEM_KEY_MEDIA_STREAM_TYPE: "Video", ITEM_KEY_MEDIA_CODEC: "mjpeg"},
            {
                ITEM_KEY_MEDIA_STREAM_TYPE: "Audio",
                ITEM_KEY_MEDIA_CODEC: "pcm_s24le",
                ITEM_KEY_MEDIA_CHANNELS: 2,
                "SampleRate": 48000,
                "BitDepth": 24,
            },
        ],
    }
    result = audio_format(track)  # type: ignore[arg-type]

    assert result.content_type == ContentType.WAV
    assert not result.content_type.is_pcm()
    assert result.codec_type == ContentType.PCM_S24LE
    assert result.sample_rate == 48000
    assert result.bit_depth == 24
    assert result.channels == 2


@pytest.mark.parametrize(
    ("codec", "expected_content_type", "expected_codec_type"),
    [
        ("wmalossless", ContentType.WMA, ContentType.WMALOSSLESS),
        ("wmapro", ContentType.WMA, ContentType.WMAPRO),
        ("wmav2", ContentType.WMA, ContentType.WMAV2),
        ("mp3", ContentType.UNKNOWN, ContentType.MP3),
    ],
)
def test_audio_format_asf_container(
    codec: str, expected_content_type: ContentType, expected_codec_type: ContentType
) -> None:
    """Jellyfin's asf container is reported as WMA only when it carries a WMA codec."""
    track: dict[str, Any] = {
        ITEM_KEY_MEDIA_SOURCES: [{ITEM_KEY_CONTAINER: "asf"}],
        ITEM_KEY_MEDIA_STREAMS: [
            {
                ITEM_KEY_MEDIA_STREAM_TYPE: "Audio",
                ITEM_KEY_MEDIA_CODEC: codec,
                ITEM_KEY_MEDIA_CHANNELS: 2,
                "SampleRate": 44100,
                "BitDepth": 16,
            },
        ],
    }
    result = audio_format(track)  # type: ignore[arg-type]

    assert result.content_type == expected_content_type
    assert result.codec_type == expected_codec_type


def test_parse_lyrics_synced() -> None:
    """Synced Jellyfin lyrics produce plain text and LRC."""
    raw = {
        "Metadata": {},
        "Lyrics": [
            {"Text": "First line", "Start": 12_340_000},
            {"Text": "Second line", "Start": 654_500_000},
        ],
    }
    plain, lrc = parse_lyrics(raw)
    assert plain == "First line\nSecond line"
    assert lrc == "[00:01.23]First line\n[01:05.45]Second line"


def test_parse_lyrics_unsynced() -> None:
    """Unsynced Jellyfin lyrics (no Start) produce plain text only."""
    plain, lrc = parse_lyrics({"Lyrics": [{"Text": "One"}, {"Text": "Two"}]})
    assert plain == "One\nTwo"
    assert lrc is None


def test_parse_lyrics_empty() -> None:
    """A response without cues yields no lyrics."""
    assert parse_lyrics({}) == (None, None)
    assert parse_lyrics({"Lyrics": []}) == (None, None)
