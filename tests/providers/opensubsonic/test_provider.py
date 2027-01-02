"""Tests for OpenSonicProvider business logic."""

from __future__ import annotations

import asyncio
import copy
import pathlib
import ssl
from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientConnectorCertificateError, ClientConnectorSSLError
from libopensonic import Extensions as OpenSubsonicExtensions
from libopensonic.errors import DataNotFoundError, SonicError
from libopensonic.media import OpenSubsonicExtension, PodcastChannel, StructuredLyrics
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ContentType, ImageType, MediaType, StreamType
from music_assistant_models.errors import LoginFailed, MediaNotFoundError, MusicAssistantError

from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.util import collect_cooperatively
from music_assistant.providers.opensubsonic.parsers import EP_CHAN_SEP
from music_assistant.providers.opensubsonic.sonic_provider import CONF_BASE_URL, OpenSonicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


async def test_resolve_image_translates_subsonic_error(provider: OpenSonicProvider) -> None:
    """Artwork callers can handle a server error without depending on libopensonic."""
    provider.conn = Mock()
    error = SonicError("cover endpoint failed")
    provider.conn.get_cover_art = AsyncMock(side_effect=error)

    with pytest.raises(MusicAssistantError, match="could not retrieve cover art") as exc:
        await provider.resolve_image("cover-id")

    assert exc.value.__cause__ is error


def test_provider_says_its_items_carry_a_rating(provider: OpenSonicProvider) -> None:
    """A source whose parsers store the user's rating says so."""
    assert provider.provides_ratings is True


def _make_task_capturer() -> tuple[list[asyncio.Future[Any]], Mock]:
    """Return (tasks, mock) that captures coroutines passed to mass.create_task."""
    tasks: list[asyncio.Future[Any]] = []

    # accept create_task's keyword-only options (task_id, abort_existing, ...) so the stub
    # keeps matching its signature
    def _schedule(coro: Any, *_args: Any, **_kwargs: Any) -> asyncio.Future[Any]:
        task: asyncio.Future[Any] = asyncio.ensure_future(coro)
        tasks.append(task)
        return task

    return tasks, Mock(side_effect=_schedule)


def _force_cache_miss(provider: OpenSonicProvider) -> list[asyncio.Future[Any]]:
    """Make a @use_cache method run its body, capturing the background store task."""
    tasks, task_mock = _make_task_capturer()
    provider.mass.cache.get_with_freshness = AsyncMock(  # type: ignore[method-assign]
        return_value=(None, False, False)
    )
    provider.mass.cache.set = AsyncMock()  # type: ignore[method-assign]
    provider.mass.create_task = task_mock  # type: ignore[method-assign]
    return tasks


def _make_sonic_item(
    *,
    item_id: str = "tr-1",
    title: str = "Test Track",
    content_type: str | None = "audio/flac",
    transcoded_content_type: str | None = None,
    sampling_rate: int | None = None,
    bit_depth: int | None = None,
    channel_count: int | None = None,
    duration: int = 120,
    replay_gain: object = None,
    cover_art: str | None = None,
) -> Mock:
    item = Mock()
    item.id = item_id
    item.title = title
    item.content_type = content_type
    item.transcoded_content_type = transcoded_content_type
    item.sampling_rate = sampling_rate
    item.bit_depth = bit_depth
    item.channel_count = channel_count
    item.duration = duration
    item.replay_gain = replay_gain
    item.cover_art = cover_art
    # remaining fields consulted by parse_track when it isn't stubbed out; keep them falsy
    # so tests exercising the real parser don't need to fake a full album/artist context
    item.album_id = None
    item.album = None
    item.parent = None
    item.explicit_status = None
    item.genre = None
    item.genres = None
    item.moods = None
    item.user_rating = None
    item.contributors = None
    item.disc_number = None
    item.starred = False
    item.bit_rate = None
    item.track = None
    item.music_brainz_id = None
    item.path = None
    item.sort_name = None
    item.artist_id = None
    item.artists = None
    item.artist = None
    return item


def _stub_conn(provider: OpenSonicProvider, item: Mock) -> None:
    provider.conn = Mock()
    provider.conn.get_song = AsyncMock(return_value=item)
    provider.conn.get_stream_url = Mock(return_value=("http://server/stream", {}))


# ---------------------------------------------------------------------------
# _set_loudness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_loudness_computes_lufs(provider: OpenSonicProvider) -> None:
    """track_gain and album_gain are each converted to LUFS via -18 - gain."""
    rg = Mock()
    rg.track_gain = 2.0
    rg.album_gain = -1.0
    item = _make_sonic_item(item_id="tr-1", replay_gain=rg)

    provider.mass.streams.audio_analysis.set_track_loudness = AsyncMock()  # type: ignore[method-assign]
    tasks, task_mock = _make_task_capturer()
    provider.mass.create_task = task_mock  # type: ignore[method-assign]

    provider._set_loudness(item)
    await asyncio.gather(*tasks)

    provider.mass.streams.audio_analysis.set_track_loudness.assert_awaited_once_with(
        "tr-1", provider.instance_id, -20.0, -17.0
    )


@pytest.mark.asyncio
async def test_set_loudness_no_album_gain_passes_none(provider: OpenSonicProvider) -> None:
    """album_loudness is None when the item carries no album_gain."""
    rg = Mock()
    rg.track_gain = 0.0
    rg.album_gain = None
    item = _make_sonic_item(item_id="tr-2", replay_gain=rg)

    provider.mass.streams.audio_analysis.set_track_loudness = AsyncMock()  # type: ignore[method-assign]
    tasks, task_mock = _make_task_capturer()
    provider.mass.create_task = task_mock  # type: ignore[method-assign]

    provider._set_loudness(item)
    await asyncio.gather(*tasks)

    provider.mass.streams.audio_analysis.set_track_loudness.assert_awaited_once_with(
        "tr-2", provider.instance_id, -18.0, None
    )


def test_set_loudness_no_track_gain_skips_task(provider: OpenSonicProvider) -> None:
    """No task is scheduled when track_gain is None."""
    rg = Mock()
    rg.track_gain = None
    item = _make_sonic_item(replay_gain=rg)

    provider.mass.create_task = Mock()  # type: ignore[method-assign]
    provider._set_loudness(item)

    provider.mass.create_task.assert_not_called()


def test_set_loudness_no_replay_gain_skips_task(provider: OpenSonicProvider) -> None:
    """No task is scheduled when the item has no replay_gain at all."""
    item = _make_sonic_item(replay_gain=None)

    provider.mass.create_task = Mock()  # type: ignore[method-assign]
    provider._set_loudness(item)

    provider.mass.create_task.assert_not_called()


# ---------------------------------------------------------------------------
# get_stream_details
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_details_audio_format_fallbacks(provider: OpenSonicProvider) -> None:
    """Missing sampling_rate, bit_depth, channel_count fall back to safe defaults."""
    item = _make_sonic_item(sampling_rate=None, bit_depth=None, channel_count=None)
    _stub_conn(provider, item)

    sd = await provider.get_stream_details("tr-1", MediaType.TRACK)

    assert sd.audio_format.sample_rate == 44100
    assert sd.audio_format.bit_depth == 16
    assert sd.audio_format.channels == 2


@pytest.mark.asyncio
async def test_stream_details_prefers_transcoded_content_type(
    provider: OpenSonicProvider,
) -> None:
    """transcoded_content_type takes precedence over content_type for the mime type."""
    item = _make_sonic_item(content_type="audio/flac", transcoded_content_type="audio/ogg")
    _stub_conn(provider, item)

    sd = await provider.get_stream_details("tr-1", MediaType.TRACK)

    assert sd.audio_format.content_type == ContentType.try_parse("audio/ogg")


@pytest.mark.asyncio
async def test_stream_details_falls_back_to_content_type(provider: OpenSonicProvider) -> None:
    """content_type is used when transcoded_content_type is absent."""
    item = _make_sonic_item(content_type="audio/flac", transcoded_content_type=None)
    _stub_conn(provider, item)

    sd = await provider.get_stream_details("tr-1", MediaType.TRACK)

    assert sd.audio_format.content_type == ContentType.try_parse("audio/flac")


@pytest.mark.asyncio
async def test_stream_details_stream_type_and_seek_flags(provider: OpenSonicProvider) -> None:
    """StreamDetails must expose HTTP stream type with seeking enabled."""
    item = _make_sonic_item()
    _stub_conn(provider, item)

    sd = await provider.get_stream_details("tr-1", MediaType.TRACK)

    assert sd.stream_type == StreamType.HTTP
    assert sd.can_seek is True
    assert sd.allow_seek is True


@pytest.mark.asyncio
async def test_stream_details_raises_media_not_found(provider: OpenSonicProvider) -> None:
    """DataNotFoundError from the server is translated to MediaNotFoundError."""
    provider.conn = Mock()
    provider.conn.get_song = AsyncMock(side_effect=DataNotFoundError("not found"))

    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("tr-missing", MediaType.TRACK)


@pytest.mark.asyncio
async def test_get_library_radios_returns_parsed_radios(provider: OpenSonicProvider) -> None:
    """Internet radio stations are pulled from the server and parsed into MA radios."""
    radio_station = Mock()
    radio_station.id = "radio-1"
    radio_station.name = "Sample Radio"
    radio_station.stream_url = "https://example.com/stream"
    radio_station.home_page_url = "https://example.com"
    radio_station.cover_art = "/cover.jpg"

    provider.conn = Mock()
    provider.conn.get_internet_radio_stations = AsyncMock(return_value=[radio_station])

    radios = await collect_cooperatively(provider.get_library_radios())

    assert len(radios) == 1
    assert radios[0].item_id == "radio-1"
    assert radios[0].name == "Sample Radio"
    assert radios[0].uri == "https://example.com/stream"


@pytest.mark.asyncio
async def test_get_radio_returns_matching_station(provider: OpenSonicProvider) -> None:
    """Lookup by provider id resolves the requested radio station."""
    radio_station = Mock()
    radio_station.id = "radio-1"
    radio_station.name = "Sample Radio"
    radio_station.stream_url = "https://example.com/stream"
    radio_station.home_page_url = "https://example.com"
    radio_station.cover_art = None

    provider.conn = Mock()
    provider.conn.get_internet_radio_stations = AsyncMock(return_value=[radio_station])

    radio = await provider.get_radio("radio-1")

    assert radio.item_id == "radio-1"
    assert radio.name == "Sample Radio"


@pytest.mark.asyncio
async def test_stream_details_for_radio(provider: OpenSonicProvider) -> None:
    """Radio stream details point to the station stream URL and disable seeking."""
    radio_station = Mock()
    radio_station.id = "radio-1"
    radio_station.name = "Sample Radio"
    radio_station.stream_url = "https://example.com/stream"
    radio_station.home_page_url = "https://example.com"
    radio_station.cover_art = None

    provider.conn = Mock()
    provider.conn.get_internet_radio_stations = AsyncMock(return_value=[radio_station])

    sd = await provider.get_stream_details("radio-1", MediaType.RADIO)

    assert sd.stream_type == StreamType.HTTP
    assert sd.path == "https://example.com/stream"
    assert sd.can_seek is False
    assert sd.allow_seek is False


# ---------------------------------------------------------------------------
# on_played
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_played_non_podcast_makes_no_calls(provider: OpenSonicProvider) -> None:
    """on_played is a no-op for non-podcast media types."""
    provider.conn = Mock()
    provider.conn.delete_bookmark = AsyncMock()
    provider.conn.create_bookmark = AsyncMock()

    await provider.on_played(MediaType.TRACK, "tr-1", True, 60, Mock())

    provider.conn.delete_bookmark.assert_not_awaited()
    provider.conn.create_bookmark.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_played_fully_played_deletes_bookmark(provider: OpenSonicProvider) -> None:
    """Fully played podcast episode removes the server-side bookmark."""
    provider.conn = Mock()
    provider.conn.delete_bookmark = AsyncMock()

    await provider.on_played(MediaType.PODCAST_EPISODE, f"pd-1{EP_CHAN_SEP}ep-1", True, 0, Mock())

    provider.conn.delete_bookmark.assert_awaited_once_with(mid="ep-1")


@pytest.mark.asyncio
async def test_on_played_in_progress_stores_position_in_milliseconds(
    provider: OpenSonicProvider,
) -> None:
    """Resume position is stored as milliseconds (MA seconds * 1000)."""
    provider.conn = Mock()
    provider.conn.create_bookmark = AsyncMock()

    await provider.on_played(MediaType.PODCAST_EPISODE, f"pd-1{EP_CHAN_SEP}ep-1", False, 45, Mock())

    provider.conn.create_bookmark.assert_awaited_once_with(
        mid="ep-1",
        position=45000,
        comment="Music Assistant Bookmark",
    )


# ---------------------------------------------------------------------------
# get_resume_position
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_resume_position_non_podcast_raises(provider: OpenSonicProvider) -> None:
    """Non-podcast media type raises NotImplementedError."""
    with pytest.raises(NotImplementedError):
        await provider.get_resume_position("tr-1", MediaType.TRACK)


@pytest.mark.asyncio
async def test_get_resume_position_returns_matching_bookmark(
    provider: OpenSonicProvider,
) -> None:
    """When a bookmark exists for the episode, its position and timestamp are returned."""
    bookmark = Mock()
    bookmark.entry.id = "ep-1"
    bookmark.position = 90000
    bookmark.created = "2026-07-25T10:00:00"
    bookmark.changed = "2026-07-26T12:30:00"

    provider.conn = Mock()
    provider.conn.get_bookmarks = AsyncMock(return_value=[bookmark])

    fully_played, position, last_played = await provider.get_resume_position(
        f"pd-1{EP_CHAN_SEP}ep-1", MediaType.PODCAST_EPISODE
    )

    assert not fully_played
    assert position == 90000
    assert last_played == datetime.fromisoformat(bookmark.changed)


@pytest.mark.asyncio
async def test_get_resume_position_no_bookmark_returns_zero(
    provider: OpenSonicProvider,
) -> None:
    """When no bookmark exists, position is 0 and created is None."""
    provider.conn = Mock()
    provider.conn.get_bookmarks = AsyncMock(return_value=[])

    fully_played, position, created = await provider.get_resume_position(
        f"pd-1{EP_CHAN_SEP}ep-1", MediaType.PODCAST_EPISODE
    )

    assert not fully_played
    assert position == 0
    assert created is None


# ---------------------------------------------------------------------------
# get_track_lyrics
# ---------------------------------------------------------------------------


def _structured_lyrics(
    *,
    kind: str,
    synced: bool,
    text: str,
    start_ms: int | None = None,
    cues: bool = False,
) -> StructuredLyrics:
    """Return a structured lyrics row for provider tests."""
    line: dict[str, Any] = {"value": text}
    if synced and start_ms is not None:
        line["start"] = start_ms
    data: dict[str, Any] = {
        "lang": "en",
        "synced": synced,
        "kind": kind,
        "line": [line],
    }
    if cues and start_ms is not None:
        data["cueLine"] = [
            {
                "index": 0,
                "start": start_ms,
                "end": start_ms + 1000,
                "value": text,
                "cue": [
                    {
                        "start": start_ms,
                        "end": start_ms + 1000,
                        "byteStart": 0,
                        "byteEnd": len(text.encode()) - 1,
                        "value": text,
                    }
                ],
            }
        ]
    return StructuredLyrics.from_dict(data)


def test_lyrics_extension_enables_enhanced_only_for_version_2(
    provider: OpenSonicProvider,
) -> None:
    """Word timings are requested only from servers offering songLyrics v2."""
    provider._apply_extensions(
        [
            OpenSubsonicExtension.from_dict(
                {"name": OpenSubsonicExtensions.SONG_LYRICS, "versions": [1]}
            )
        ]
    )
    assert provider._id_lyrics is True
    assert provider._id_lyrics_enhanced is False

    provider._apply_extensions(
        [
            OpenSubsonicExtension.from_dict(
                {"name": OpenSubsonicExtensions.SONG_LYRICS, "versions": [1, 2]}
            )
        ]
    )
    assert provider._id_lyrics_enhanced is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("synced", "expected_lrc", "expected_plain"),
    [
        (True, "[00:02.00]Main line", None),
        (False, None, "Main line"),
    ],
)
async def test_get_track_lyrics_selects_main_and_returns_word_timings(
    provider: OpenSonicProvider,
    synced: bool,
    expected_lrc: str | None,
    expected_plain: str | None,
) -> None:
    """The main lyrics are chosen over a translation and returned with word cues."""
    provider._id_lyrics = True
    provider._id_lyrics_enhanced = True
    translation = _structured_lyrics(
        kind="translation", synced=True, text="Hauptzeile", start_ms=2000
    )
    main = _structured_lyrics(
        kind="main", synced=synced, text="Main line", start_ms=2000, cues=True
    )
    provider.conn = Mock()
    provider.conn.get_lyrics_by_song_id = AsyncMock(return_value=[translation, main])

    result = await provider.get_track_lyrics(_make_sonic_item(item_id="tr-1"))

    provider.conn.get_lyrics_by_song_id.assert_awaited_once_with("tr-1", enhanced=True)
    assert result is not None
    assert result.plain == expected_plain
    assert result.lrc == expected_lrc
    assert result.word is not None
    assert len(result.word) == 1
    line = result.word[0].lines[0]
    assert line.text == "Main line"
    assert line.start == 2.0
    assert line.words is not None
    assert (line.words[0].start, line.words[0].end) == (2.0, 3.0)


@pytest.mark.asyncio
async def test_get_track_lyrics_does_not_request_word_timings_without_v2(
    provider: OpenSonicProvider,
) -> None:
    """A version 1 lyrics server is queried without the enhanced parameter."""
    provider._id_lyrics = True
    provider._id_lyrics_enhanced = False
    provider.conn = Mock()
    provider.conn.get_lyrics_by_song_id = AsyncMock(return_value=[])

    assert await provider.get_track_lyrics(_make_sonic_item(item_id="tr-1")) is None

    provider.conn.get_lyrics_by_song_id.assert_awaited_once_with("tr-1", enhanced=False)


# ---------------------------------------------------------------------------
# get_playlist_tracks
# ---------------------------------------------------------------------------


def _parse_track_stub(*_args: Any, **_kwargs: Any) -> Mock:
    """Return a lightweight stand-in Track (parse_track is covered by test_parsers)."""
    return Mock(position=0)


@pytest.mark.asyncio
async def test_get_playlist_tracks_avoids_per_track_metadata_fetch(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enqueuing a playlist must not fetch album or lyrics per track (avoids N+1 requests)."""
    sonic_playlist = Mock()
    sonic_playlist.entry = [_make_sonic_item(item_id=f"tr-{i}") for i in range(3)]

    provider.conn = Mock()
    provider.conn.get_playlist = AsyncMock(return_value=sonic_playlist)
    provider.conn.get_album = AsyncMock()
    provider.conn.get_album_info2 = AsyncMock()
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()

    tasks = _force_cache_miss(provider)

    # parse_track has its own coverage in test_parsers; isolate the fetch behaviour here
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.parse_track",
        _parse_track_stub,
    )

    result = await provider.get_playlist_tracks("pl-1")
    await asyncio.gather(*tasks)

    assert len(result) == 3
    assert [track.position for track in result] == [1, 2, 3]
    provider.conn.get_playlist.assert_awaited_once_with("pl-1")
    provider.conn.get_album.assert_not_awaited()
    provider.conn.get_album_info2.assert_not_awaited()
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_playlist_tracks_sets_track_image_from_cover_art(
    provider: OpenSonicProvider,
) -> None:
    """Playlist tracks must carry their own cover art, since album is no longer fetched."""
    sonic_playlist = Mock()
    sonic_playlist.entry = [
        _make_sonic_item(item_id=f"tr-{i}", cover_art=f"cover-{i}") for i in range(3)
    ]

    provider.conn = Mock()
    provider.conn.get_playlist = AsyncMock(return_value=sonic_playlist)
    provider.conn.get_album = AsyncMock()
    provider.conn.get_album_info2 = AsyncMock()
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()

    tasks = _force_cache_miss(provider)

    result = await provider.get_playlist_tracks("pl-1")
    await asyncio.gather(*tasks)

    assert len(result) == 3
    for i, track in enumerate(result):
        images = track.metadata.images
        assert images is not None
        assert len(images) == 1
        assert images[0].type == ImageType.THUMB
        assert images[0].path == f"cover-{i}"
        assert images[0].provider == provider.instance_id
        assert images[0].remotely_accessible is False
    provider.conn.get_album.assert_not_awaited()
    provider.conn.get_album_info2.assert_not_awaited()
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


# ---------------------------------------------------------------------------
# search / get_artist_toptracks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_avoids_per_track_lyrics_fetch(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Searching must not fetch lyrics per hit (avoids N+1 requests)."""
    provider._music_folder_id = 1
    answer = Mock()
    answer.artist = None
    answer.album = None
    answer.song = [_make_sonic_item(item_id=f"tr-{i}") for i in range(3)]

    provider.conn = Mock()
    provider.conn.search3 = AsyncMock(return_value=answer)
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()

    tasks = _force_cache_miss(provider)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.parse_track",
        _parse_track_stub,
    )

    result = await provider.search("query", [MediaType.TRACK], limit=3)
    await asyncio.gather(*tasks)

    assert len(result.tracks) == 3
    provider.conn.search3.assert_awaited_once_with(
        query="query",
        artist_count=0,
        artist_offset=0,
        album_count=0,
        album_offset=0,
        song_count=3,
        song_offset=0,
        music_folder_id=1,
    )
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_library_requests_use_music_folder(provider: OpenSonicProvider) -> None:
    """Library listing requests include the configured music folder."""
    provider._music_folder_id = 1
    provider.conn = Mock()
    provider.conn.get_artists = AsyncMock(return_value=Mock(index=[]))
    provider.conn.get_indexes = AsyncMock(return_value=Mock(index=[]))
    provider.conn.get_album_list2 = AsyncMock(return_value=[])
    provider.conn.search3 = AsyncMock(return_value=Mock(song=[]))

    await collect_cooperatively(provider.get_library_artists())
    await collect_cooperatively(provider.get_library_albums())
    await collect_cooperatively(provider.get_library_tracks())

    provider.conn.get_artists.assert_awaited_once_with(music_folder_id="1")
    provider.conn.get_indexes.assert_not_awaited()
    provider.conn.get_album_list2.assert_awaited_once_with(
        ltype="alphabeticalByArtist",
        size=provider._pagination_size,
        offset=0,
        music_folder_id=1,
    )
    provider.conn.search3.assert_awaited_once_with(
        query="",
        artist_count=0,
        album_count=0,
        song_offset=0,
        song_count=provider._pagination_size,
        music_folder_id=1,
    )


@pytest.mark.asyncio
async def test_library_artists_without_music_folder_use_get_artists(
    provider: OpenSonicProvider,
) -> None:
    """The default artist listing uses the artist API."""
    provider._music_folder_id = None
    provider.conn = Mock()
    provider.conn.get_indexes = AsyncMock(return_value=Mock(index=[]))
    provider.conn.get_artists = AsyncMock(return_value=Mock(index=[]))

    await collect_cooperatively(provider.get_library_artists())

    provider.conn.get_indexes.assert_not_awaited()
    provider.conn.get_artists.assert_awaited_once_with(music_folder_id=None)


@pytest.mark.asyncio
async def test_get_artist_toptracks_avoids_per_track_lyrics_fetch(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening an artist must not fetch lyrics per top track."""
    provider.conn = Mock()
    provider.conn.get_artist = AsyncMock(return_value=Mock(name="an-artist"))
    provider.conn.get_top_songs = AsyncMock(
        return_value=[_make_sonic_item(item_id=f"tr-{i}") for i in range(3)]
    )
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()

    tasks = _force_cache_miss(provider)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.parse_track",
        _parse_track_stub,
    )

    result = await provider.get_artist_toptracks("ar-1")
    await asyncio.gather(*tasks)

    assert len(result) == 3
    provider.conn.get_top_songs.assert_awaited_once()
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


# ---------------------------------------------------------------------------
# get_library_tracks / get_album_tracks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_library_tracks_avoids_per_track_lyrics_fetch(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library sync must not fetch lyrics per track (avoids N+1 requests)."""
    songs = [_make_sonic_item(item_id=f"tr-{i}") for i in range(3)]
    for song in songs:
        song.album_id = "al-1"
    first_page = Mock(song=songs)
    last_page = Mock(song=[])

    provider.conn = Mock()
    provider.conn.search3 = AsyncMock(side_effect=[first_page, last_page])
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()
    get_album = AsyncMock(return_value=Mock(item_id="al-1"))
    monkeypatch.setattr(provider, "get_album", get_album)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.parse_track",
        _parse_track_stub,
    )

    result = await collect_cooperatively(provider.get_library_tracks())

    assert len(result) == 3
    assert provider.conn.search3.await_count == 2
    get_album.assert_awaited_once_with(prov_album_id="al-1")
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_album_tracks_avoids_per_track_lyrics_fetch(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing an album's tracks must not fetch lyrics per track."""
    sonic_album = Mock()
    sonic_album.song = [_make_sonic_item(item_id=f"tr-{i}") for i in range(3)]

    provider.conn = Mock()
    provider.conn.get_album = AsyncMock(return_value=sonic_album)
    provider.conn.get_lyrics = AsyncMock()
    provider.conn.get_lyrics_by_song_id = AsyncMock()

    tasks = _force_cache_miss(provider)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.parse_track",
        _parse_track_stub,
    )

    result = await provider.get_album_tracks("al-1")
    await asyncio.gather(*tasks)

    assert len(result) == 3
    provider.conn.get_album.assert_awaited_once_with("al-1")
    provider.conn.get_lyrics.assert_not_awaited()
    provider.conn.get_lyrics_by_song_id.assert_not_awaited()


async def test_podcast_episodes_positioned_by_publish_date(provider: OpenSonicProvider) -> None:
    """The newest episode gets the highest position, whatever order the server lists them in."""
    fixture = pathlib.Path(__file__).parent / "fixtures" / "podcasts" / "gonic-sample.podcast.json"
    channel = PodcastChannel.from_json(fixture.read_text(encoding="utf-8"))
    provider._enable_podcasts = True
    provider.conn = Mock()
    provider.conn.get_podcasts = AsyncMock(return_value=[channel])

    episodes = await collect_cooperatively(provider.get_podcast_episodes("chan-1"))

    # the fixture lists newest-first, so the positions run the other way
    positions = {ep.item_id.split(EP_CHAN_SEP)[1]: ep.position for ep in episodes}
    assert positions == {"pe-4805": 5, "pe-1857": 4, "pe-1858": 3, "pe-1859": 2, "pe-1860": 1}


async def test_played_episode_is_listed_as_played_and_skipped(
    provider: OpenSonicProvider, music_mass: MusicAssistant
) -> None:
    """A played episode shows as played, and autoplay passes it, also on a second account."""
    fixture = pathlib.Path(__file__).parent / "fixtures" / "podcasts" / "gonic-sample.podcast.json"
    channel = PodcastChannel.from_json(fixture.read_text(encoding="utf-8"))
    await music_mass.cache._setup_database()
    provider.mass = music_mass
    provider._enable_podcasts = True
    provider.conn = Mock()
    provider.conn.get_podcasts = AsyncMock(return_value=[channel])
    provider.conn.get_bookmarks = AsyncMock(return_value=[])
    # the account the provider domain resolves to
    first_account = copy.copy(provider)
    first_account.config = Mock(instance_id="opensubsonic--first")
    set_current_user(User(user_id="user_1", username="user_1", role=UserRole.USER))

    with patch.object(
        music_mass,
        "get_provider",
        side_effect=lambda provider_id, *_args, **_kwargs: (
            provider if provider_id == provider.instance_id else first_account
        ),
    ):
        # listed newest first
        episodes = await music_mass.music.podcasts.episodes("chan-1", provider.instance_id)
        await music_mass.music.mark_item_played(episodes[3])
        after = await music_mass.music.podcasts.episodes("chan-1", provider.instance_id)
        next_episode = await MediaResolver(Mock(mass=music_mass)).get_next_podcast_episode(
            episodes[4]
        )

    assert [episode.fully_played for episode in after] == [None, None, None, True, None]
    assert next_episode is not None
    assert next_episode.uri == episodes[2].uri


async def test_legacy_auth_follows_setup_data(
    provider: OpenSonicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy auth choice made in the setup flow reaches the connection."""
    setup_data = {
        "base_url": "https://sonic.local",
        "username": "user",
        "password": "secret",
        "enable_legacy_auth": True,
    }
    monkeypatch.setattr(
        provider, "get_setup_value", lambda key, default=None: setup_data.get(key, default)
    )
    connection = Mock()
    connection.return_value.ping = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.SonicConnection", connection
    )

    with pytest.raises(LoginFailed):
        await provider.handle_async_init()

    assert connection.call_args.kwargs["legacy_auth"] is True


@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        (
            ClientConnectorSSLError(
                Mock(), ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")
            ),
            "secure_connection_failed",
        ),
        (
            ClientConnectorCertificateError(
                Mock(), ssl.SSLCertVerificationError("self-signed certificate")
            ),
            "certificate_not_trusted",
        ),
    ],
)
async def test_tls_failures_raise_translated_login_failed(
    provider: OpenSonicProvider,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    translation_key: str,
) -> None:
    """A failed TLS connection surfaces as a translated LoginFailed naming the server."""
    setup_data = {CONF_BASE_URL: "https://sonic.local", "api_key": "key"}
    monkeypatch.setattr(
        provider, "get_setup_value", lambda key, default=None: setup_data.get(key, default)
    )
    connection = Mock()
    connection.return_value.ping = AsyncMock(side_effect=error)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.SonicConnection", connection
    )

    with pytest.raises(LoginFailed) as exc_info:
        await provider.handle_async_init()

    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_args == ["https://sonic.local"]
    assert exc_info.value.__cause__ is error


@pytest.mark.parametrize(
    ("base_url", "port", "expected_port"),
    [
        ("http://sonic.local", None, 80),
        ("https://sonic.local", None, 443),
        ("sonic.local", None, 443),
        ("http://sonic.local", 4533, 4533),
    ],
)
async def test_port_defaults_to_the_url_scheme(
    provider: OpenSonicProvider,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    port: int | None,
    expected_port: int,
) -> None:
    """Without a configured port the connection uses the default port of the url scheme."""
    setup_data = {CONF_BASE_URL: base_url, "api_key": "key", "port": port}
    monkeypatch.setattr(
        provider, "get_setup_value", lambda key, default=None: setup_data.get(key, default)
    )
    connection = Mock()
    connection.return_value.ping = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "music_assistant.providers.opensubsonic.sonic_provider.SonicConnection", connection
    )

    with pytest.raises(LoginFailed):
        await provider.handle_async_init()

    assert connection.call_args.kwargs["port"] == expected_port


@pytest.mark.parametrize("path", ["al-0a1b2c_5f3e", "mf-abc123", "12345", "a/b", ".hidden"])
def test_accepts_stored_image_path_cover_ids(provider: OpenSonicProvider, path: str) -> None:
    """Any cover art id is accepted as a stored image path, whatever its shape."""
    assert provider.accepts_stored_image_path(path)


def test_accepts_stored_image_path_refuses_empty(provider: OpenSonicProvider) -> None:
    """An empty stored image path is not a cover art id."""
    assert not provider.accepts_stored_image_path("")
