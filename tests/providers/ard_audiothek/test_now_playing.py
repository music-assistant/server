"""Test what the ARD Sounds provider shows for a radio station that plays now."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.streams.audio import STREAMDETAILS_HLS_START_SECONDS_KEY
from music_assistant.controllers.streams.constants import (
    HLS_RADIO_LIVE_START_SECONDS,
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
)
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.providers.ard_audiothek import (
    SHOWN_NOW_PLAYING_KEY,
    SUPPORTED_FEATURES,
    ARDAudiothek,
    _listener_delay,
)
from music_assistant.providers.ard_audiothek.now_playing import (
    BETWEEN_SONGS_INTERVAL,
    FAILED_UPDATE_INTERVAL,
    LIVE_EDGE_LATENCY,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
    NOW_PLAYING_RATE_LIMIT,
    NOW_PLAYING_RATE_PERIOD,
    UPDATE_AFTER_CHANGE_SECONDS,
    OnAirHistory,
    find_station_entry,
    parse_on_air_items,
)
from tests.common import use_real_create_task

STATION = "urn:ard:permanent-livestream:767b059329029e26"
OTHER_STATION = "urn:ard:permanent-livestream:other"
SONG_START = datetime(2026, 11, 30, 6, 10, 0, tzinfo=UTC)
SONG_COVER = (
    "https://programm-api.ard.de/radioimages/cover/h/hA1n4vzRkdLPubZwX_elAw_1_1.png?w={width}"
)
DEFAULT_COVER = "https://programm-api.ard.de/radioimages/cover_defaults/music.png?w={width}"
PROGRAM_IMAGE = "https://programm-api.ard.de/radioimages/c8kgz53F6wJcyBjleM03Kw_1_1.png?w={width}"
PROGRAM = "MausRadio - Die Maus am Morgen"
PROGRAM_START = datetime(2026, 11, 30, 5, 0, 0, tzinfo=UTC)


def _service_time(value: datetime) -> str:
    """Return a time as the service writes it."""
    return value.strftime("%Y-%m-%dT%H:%M:%S%z")


def _entry(
    clip: dict[str, Any] | None = None,
    images: list[Any] | None = None,
    program_start: datetime = PROGRAM_START,
) -> dict[str, Any]:
    """Return an entry of the program service as it answers for the MausRadio."""
    return {
        "fresh": False,
        "clip": clip,
        "end": _service_time(program_start + timedelta(hours=2)),
        "images": images or [],
        "livestreamId": STATION,
        "start": _service_time(program_start),
        "subTitle": "Der allerallerbeste Start in den Tag",
        "title": PROGRAM,
    }


def _song(
    title: str = "Satisfaction skank",
    start: datetime = SONG_START,
    seconds: int = 200,
    image_url: str = SONG_COVER,
    clip_type: str = "music",
) -> dict[str, Any]:
    """Return a clip of the program service, with times as the service writes them."""
    return {
        "artist": "Fatboy Slim & The Rolling Stones",
        "end": _service_time(start + timedelta(seconds=seconds)),
        "image": {"ratio": "1:1", "type": "cover", "url": image_url},
        "start": _service_time(start),
        "title": title,
        "type": clip_type,
    }


def _history(*entries: dict[str, Any], heard_at: datetime = SONG_START) -> OnAirHistory:
    """Return the history after the service announced the entries in turn."""
    history = OnAirHistory()
    for entry in entries:
        history.add(parse_on_air_items(entry), heard_at)
    return history


def test_song_with_cover() -> None:
    """A song shows with its artist, its cover and the progress the listener hears."""
    heard_at = SONG_START + timedelta(seconds=62)

    on_air = _history(_entry(_song())).on_air(heard_at)

    assert on_air is not None
    assert on_air.is_song
    assert on_air.has_cover
    now = heard_at + timedelta(seconds=30)
    metadata = on_air.metadata(heard_at, now)
    assert metadata.title == "Satisfaction skank"
    assert metadata.artist == "Fatboy Slim & The Rolling Stones"
    assert metadata.image_url == SONG_COVER.replace("{width}", "600")
    assert metadata.duration == 200
    assert metadata.elapsed_time == 62
    # the elapsed time counts on from now, not from the earlier time the listener hears
    assert metadata.elapsed_time_last_updated == now.timestamp()


def test_song_progress_keeps_its_fraction() -> None:
    """The progress the listener hears keeps its fraction of a second."""
    heard_at = SONG_START + timedelta(seconds=62.5)

    on_air = _history(_entry(_song())).on_air(heard_at)

    assert on_air is not None
    assert on_air.metadata(heard_at, heard_at).elapsed_time == 62.5


def test_song_with_default_cover_shows_program_image() -> None:
    """The generic note picture is no cover, the program picture shows until one is found."""
    entry = _entry(_song(image_url=DEFAULT_COVER), images=[{"url": PROGRAM_IMAGE}])

    on_air = _history(entry).on_air(SONG_START)

    assert on_air is not None
    assert on_air.is_song
    assert not on_air.has_cover
    assert on_air.image_url == PROGRAM_IMAGE.replace("{width}", "600")


def test_listener_keeps_hearing_the_last_song_after_the_studio_moved_on() -> None:
    """The next song shows only when the listener reaches it, not when the studio does."""
    next_start = SONG_START + timedelta(seconds=200)
    history = _history(_entry(_song()), _entry(_song(title="Next song", start=next_start)))

    before = history.on_air(next_start - timedelta(seconds=1))
    after = history.on_air(next_start)

    assert before is not None
    assert before.title == "Satisfaction skank"
    assert after is not None
    assert after.title == "Next song"


def test_program_shows_between_songs() -> None:
    """While the presenter talks after a song, the program shows."""
    history = _history(_entry(_song()))

    on_air = history.on_air(SONG_START + timedelta(seconds=210))

    assert on_air is not None
    assert not on_air.is_song
    assert on_air.title == PROGRAM
    assert on_air.artist is None
    metadata = on_air.metadata(SONG_START, SONG_START)
    assert metadata.description == "Der allerallerbeste Start in den Tag"
    assert metadata.duration is None


@pytest.mark.parametrize("clip_type", ["live", "traffic", "audio"])
def test_spoken_clip_shows_program(clip_type: str) -> None:
    """A presenter, the traffic news or a spoken piece show the program."""
    on_air = _history(_entry(_song(clip_type=clip_type))).on_air(SONG_START)

    assert on_air is not None
    assert not on_air.is_song
    assert on_air.title == PROGRAM


def test_song_without_end_shows_program() -> None:
    """A song without an end would stay through the talk after it, so the program shows."""
    clip = _song()
    del clip["end"]

    on_air = _history(_entry(clip)).on_air(SONG_START + timedelta(minutes=30))

    assert on_air is not None
    assert not on_air.is_song


def test_station_without_program_data() -> None:
    """A station the service knows nothing about shows the station itself."""
    assert parse_on_air_items(None) == []
    assert parse_on_air_items({"livestreamId": STATION, "clip": None}) == []
    assert _history().on_air(SONG_START) is None


def test_old_items_are_forgotten() -> None:
    """Songs the listener heard long ago leave the history."""
    history = _history(_entry(_song()))

    history.add(parse_on_air_items(_entry()), SONG_START + timedelta(minutes=20))

    assert [item.is_song for item in history.items.values()] == [False]


def test_find_station_entry() -> None:
    """The entry is found by its livestream, and an answer without it gives nothing."""
    other = {**_entry(), "livestreamId": "urn:ard:permanent-livestream:other"}

    assert find_station_entry([other, _entry()], STATION) == _entry()
    assert find_station_entry([None], STATION) is None
    assert find_station_entry({"error": "bad request"}, STATION) is None


def test_next_update_interval() -> None:
    """Ask again when the studio or the listener reaches the next change, within limits."""
    history = _history(_entry(_song()))
    studio_now = SONG_START + timedelta(seconds=180)

    # the listener is 30 seconds behind: the studio reaches the song end first
    assert history.next_update_interval(studio_now, studio_now - timedelta(seconds=30)) == (
        20 + UPDATE_AFTER_CHANGE_SECONDS
    )
    # the studio is between songs, the next one is asked for often
    between = SONG_START + timedelta(seconds=260)
    assert history.next_update_interval(between, between - timedelta(seconds=30)) == (
        BETWEEN_SONGS_INTERVAL
    )
    # the studio moved on, the listener reaches the end of the song next
    after_end = SONG_START + timedelta(seconds=220)
    assert history.next_update_interval(after_end, after_end - timedelta(seconds=30)) == (
        10 + UPDATE_AFTER_CHANGE_SECONDS
    )
    assert history.next_update_interval(SONG_START, SONG_START - timedelta(seconds=1)) == (
        MIN_UPDATE_INTERVAL
    )
    assert _history().next_update_interval(SONG_START, SONG_START) == MAX_UPDATE_INTERVAL


def test_listener_delay() -> None:
    """HLS plays as far behind as MA started it, other streams only the player buffer."""
    started = Mock(spec=StreamDetails)
    started.data = {STREAMDETAILS_HLS_START_SECONDS_KEY: 16.0}
    not_started = Mock(spec=StreamDetails)
    not_started.data = {}
    not_started.stream_type = StreamType.HTTP
    not_started.path = "https://wdr-radio.ard-mcdn.de/wdr/radio/diemaus/hls/master.m3u8"
    icy = Mock(spec=StreamDetails)
    icy.data = {}
    icy.stream_type = StreamType.HTTP
    icy.path = "https://wdr-diemaus-live.icecast.wdr.de/wdr/diemaus/live/mp3/128/stream.mp3"

    assert _listener_delay(started) == 16.0 + LIVE_EDGE_LATENCY
    assert _listener_delay(not_started) == HLS_RADIO_LIVE_START_SECONDS + LIVE_EDGE_LATENCY
    assert _listener_delay(icy) == LIVE_EDGE_LATENCY


def _provider(answer: Any = None, error: Exception | None = None) -> ARDAudiothek:
    """Return a provider whose program service gives the answer or raises the error."""
    provider = ARDAudiothek.__new__(ARDAudiothek)
    provider.mass = Mock()
    provider.logger = Mock()
    provider._fetch_now_playing = AsyncMock(return_value=answer, side_effect=error)  # type: ignore[method-assign]
    return provider


def _stream_details() -> StreamDetails:
    """Return the stream details of a station as the provider builds them, playing ICY."""
    stream_details = Mock(spec=StreamDetails)
    stream_details.item_id = STATION
    stream_details.stream_type = StreamType.HTTP
    stream_details.path = "https://wdr-diemaus-live.icecast.wdr.de/stream.mp3"
    stream_details.data = {STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True}
    stream_details.stream_metadata = None
    return stream_details


def _shown(stream_details: StreamDetails) -> StreamMetadata | None:
    """Return the metadata the stream shows now."""
    return stream_details.stream_metadata


async def test_update_keeps_found_cover_while_the_song_plays() -> None:
    """A repeat of the same song does not replace the cover the lookup found."""
    now = datetime.now(UTC)
    song = _song(image_url=DEFAULT_COVER, start=now - timedelta(minutes=1))
    provider = _provider([_entry(song, program_start=now - timedelta(hours=1))])
    create_task = Mock()
    provider.mass.create_task = create_task  # type: ignore[method-assign]
    stream_details = _stream_details()

    await provider._update_stream_metadata(stream_details, 0)

    shown = _shown(stream_details)
    assert shown is not None
    assert shown.title == "Satisfaction skank"
    assert stream_details.data[SHOWN_NOW_PLAYING_KEY].startswith("song|")
    create_task.assert_called_once()
    found = StreamMetadata(title="Satisfaction skank", image_url="https://found/cover.jpg")
    stream_details.stream_metadata = found

    await provider._update_stream_metadata(stream_details, 0)

    assert _shown(stream_details) is found
    create_task.assert_called_once()


async def test_update_waits_for_the_listener_to_reach_a_new_song() -> None:
    """A song the studio just started shows only once the listener hears it."""
    now = datetime.now(UTC)
    song = _song(start=now - timedelta(seconds=2))
    provider = _provider([_entry(song, program_start=now - timedelta(hours=1))])
    stream_details = _stream_details()

    await provider._update_stream_metadata(stream_details, 0)

    shown = _shown(stream_details)
    assert shown is not None
    assert shown.title == PROGRAM
    # asked again about when the listener reaches the song
    assert stream_details.stream_metadata_update_interval <= LIVE_EDGE_LATENCY


async def test_update_with_unknown_station_shows_station() -> None:
    """A station the service has nothing for shows the station."""
    provider = _provider([None])
    stream_details = _stream_details()
    stream_details.stream_metadata = StreamMetadata(title="old")
    stream_details.data[SHOWN_NOW_PLAYING_KEY] = "song|old"

    await provider._update_stream_metadata(stream_details, 0)

    assert _shown(stream_details) is None
    assert SHOWN_NOW_PLAYING_KEY not in stream_details.data
    assert stream_details.stream_metadata_update_interval == MAX_UPDATE_INTERVAL


async def test_update_keeps_metadata_when_the_service_fails() -> None:
    """A failed request says nothing about what plays, so the last metadata stays."""
    provider = _provider(error=aiohttp.ClientError("down"))
    stream_details = _stream_details()
    shown = StreamMetadata(title="Satisfaction skank")
    stream_details.stream_metadata = shown

    await provider._update_stream_metadata(stream_details, 0)

    assert _shown(stream_details) is shown
    assert stream_details.stream_metadata_update_interval == FAILED_UPDATE_INTERVAL


async def test_update_waits_as_long_as_the_service_asks() -> None:
    """When the service asks to wait, the station is not asked again before that."""
    too_many = aiohttp.ClientResponseError(
        Mock(), (), status=429, headers=CIMultiDictProxy(CIMultiDict({"Retry-After": "300"}))
    )
    provider = _provider(error=too_many)
    stream_details = _stream_details()

    await provider._update_stream_metadata(stream_details, 0)

    assert stream_details.stream_metadata_update_interval == 300


def _real_stream_details(shown: StreamMetadata, shown_key: str) -> StreamDetails:
    """Return real stream details of a station that shows a song, as the cover lookup copies them."""
    return StreamDetails(
        provider="ard_audiothek",
        item_id=STATION,
        audio_format=AudioFormat(content_type=ContentType.AAC),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HTTP,
        path="https://wdr-diemaus-live.icecast.wdr.de/stream.mp3",
        data={SHOWN_NOW_PLAYING_KEY: shown_key},
        stream_metadata=shown,
    )


def _cover_lookup(provider: ARDAudiothek, found: StreamMetadata) -> AsyncMock:
    """Let the cover lookup of the core find the given metadata."""

    async def lookup(stream_details: StreamDetails) -> None:
        stream_details.stream_metadata = found

    update = AsyncMock(side_effect=lookup)
    provider.mass.metadata.update_radio_stream_artwork = update  # type: ignore[method-assign]
    return update


async def test_found_cover_shows_and_keeps_the_progress() -> None:
    """A found cover replaces the program picture, the progress of the song stays."""
    provider = _provider()
    shown = StreamMetadata(title="Satisfaction skank", artist="Fatboy Slim", duration=200)
    stream_details = _real_stream_details(shown, "song|a")
    _cover_lookup(
        provider,
        StreamMetadata(
            title="Satisfaction skank", artist="Fatboy Slim", image_url="https://found/cover.jpg"
        ),
    )

    await provider._show_found_cover(stream_details, "song|a")

    result = _shown(stream_details)
    assert result is not None
    assert result.image_url == "https://found/cover.jpg"
    assert result.duration == 200


async def test_found_cover_of_an_earlier_song_is_ignored() -> None:
    """A slow lookup does not put the cover of an earlier song on the next one."""
    provider = _provider()
    shown = StreamMetadata(title="Next song", artist="Someone")
    stream_details = _real_stream_details(shown, "song|next")
    _cover_lookup(
        provider, StreamMetadata(title="Satisfaction skank", image_url="https://found/cover.jpg")
    )

    await provider._show_found_cover(stream_details, "song|a")

    assert _shown(stream_details) is shown


def _service_provider(status: int, headers: dict[str, str]) -> tuple[ARDAudiothek, Mock]:
    """Return a provider that really asks a program service answering with this status."""
    config = Mock(instance_id="ard_audiothek--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: (
        "INFO" if key == "log_level" else default
    )
    provider = ARDAudiothek(Mock(), Mock(domain="ard_audiothek"), config, SUPPORTED_FEATURES)
    provider.mass.cache = Mock(
        get_with_freshness=AsyncMock(return_value=(None, False, False)), set=AsyncMock()
    )
    use_real_create_task(provider.mass)
    provider._now_playing_throttler = ThrottlerManager(
        rate_limit=NOW_PLAYING_RATE_LIMIT,
        period=NOW_PLAYING_RATE_PERIOD,
        foreground_waits_out_cooldown=False,
    )
    response = Mock(status=status, headers=CIMultiDictProxy(CIMultiDict(headers)))
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(
        Mock(), (), status=status, headers=response.headers
    )
    # an __aexit__ answering True would swallow the error of the answer
    request = Mock(
        __aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False)
    )
    provider.mass.http_session.get = Mock(return_value=request)  # type: ignore[method-assign]
    return provider, provider.mass.http_session.get


async def test_wait_asked_by_the_service_holds_every_station() -> None:
    """While the service asks to wait, no station and no player asks it again."""
    provider, get = _service_provider(429, {"Retry-After": "300"})
    first = _stream_details()
    other = _stream_details()
    other.item_id = OTHER_STATION
    same_station = _stream_details()

    await provider._update_stream_metadata(first, 0)
    await provider._update_stream_metadata(other, 0)
    await provider._update_stream_metadata(same_station, 0)

    get.assert_called_once()
    assert first.stream_metadata_update_interval == 300
    # the other streams wait out what is left of it
    assert 290 <= other.stream_metadata_update_interval <= 300
    assert 290 <= same_station.stream_metadata_update_interval <= 300


async def test_failure_without_a_wait_holds_no_other_station() -> None:
    """A failure without a wait from the service does not keep other stations from asking."""
    provider, get = _service_provider(500, {})
    other = _stream_details()
    other.item_id = OTHER_STATION

    await provider._update_stream_metadata(_stream_details(), 0)
    await provider._update_stream_metadata(other, 0)

    assert get.call_count == 2
    assert other.stream_metadata_update_interval == FAILED_UPDATE_INTERVAL
