"""Tests for the seasonal wrap of the current user's listening."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_CACHE,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_GENRES,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACKS,
)
from music_assistant.controllers.statistics.wrap import (
    _last_finished_season,
    _longest_streak,
    _season_bounds,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.json import serialize_to_json
from music_assistant.mass import MusicAssistant

if TYPE_CHECKING:
    from music_assistant_models.auth import User

ARTIST_A = {"item_id": "101", "provider": "library", "name": "Artist A"}
ARTIST_B = {"item_id": "102", "provider": "library", "name": "Artist B"}
ARTIST_C = {"item_id": "artist-c", "provider": "test-provider", "name": "Artist C"}
ARTIST_D = {"item_id": "103", "provider": "library", "name": "Artist D"}


@contextmanager
def _as_user(user: User | None) -> Iterator[None]:
    """Set and clear the authenticated-user context around a statistics call."""
    set_current_user(user)
    try:
        yield
    finally:
        set_current_user(None)


@contextmanager
def _frozen_now(timestamp: str) -> Iterator[None]:
    """Pin the current time the wrap picks its season from to a UTC instant."""
    with patch(
        "music_assistant.controllers.statistics.wrap.utc",
        return_value=datetime.fromisoformat(timestamp).replace(tzinfo=UTC),
    ):
        yield


def _utc(timestamp: str) -> float:
    """Return the Unix time of a UTC instant."""
    return datetime.fromisoformat(timestamp).replace(tzinfo=UTC).timestamp()


async def _insert_plays(
    mass: MusicAssistant,
    user: User,
    item_id: str,
    timestamp: str,
    count: int = 1,
    artists: list[dict[str, str]] | None = None,
    media_type: MediaType = MediaType.TRACK,
    duration: int | None = None,
) -> None:
    """Insert completed plays of an item on the test music source, a second apart."""
    for index in range(count):
        await mass.music.database.insert(
            DB_TABLE_PLAY_HISTORY,
            {
                "item_id": item_id,
                "provider": "test-provider",
                "media_type": media_type.value,
                "userid": user.user_id,
                "name": item_id,
                "timestamp": _utc(timestamp) + index,
                "artists": serialize_to_json(artists) if artists else None,
                "duration": duration,
            },
        )


async def _add_library_track(
    mass: MusicAssistant, provider_item_id: str, duration: int, year: int, genre: str
) -> int:
    """Add a library track on its own album and genre, mapped to the test music source."""
    database = mass.music.database
    track_id = await database.insert(
        DB_TABLE_TRACKS,
        {
            "name": provider_item_id,
            "sort_name": provider_item_id,
            "duration": duration,
            "metadata": "{}",
            "search_name": provider_item_id,
            "search_sort_name": provider_item_id,
        },
    )
    await database.insert(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "media_type": MediaType.TRACK.value,
            "item_id": track_id,
            "provider_domain": "test",
            "provider_instance": "test-provider",
            "provider_item_id": provider_item_id,
            "audio_format": serialize_to_json(AudioFormat().to_dict()),
        },
    )
    album_id = await database.insert(
        DB_TABLE_ALBUMS,
        {
            "name": f"Album {year}",
            "sort_name": f"album {year}",
            "album_type": "album",
            "year": year,
            "metadata": "{}",
            "search_name": f"album {year}",
            "search_sort_name": f"album {year}",
        },
    )
    await database.insert(
        DB_TABLE_ALBUM_TRACKS,
        {"track_id": track_id, "album_id": album_id, "disc_number": 1, "track_number": 1},
    )
    genre_id = await database.insert(
        DB_TABLE_GENRES,
        {
            "name": genre,
            "sort_name": genre.casefold(),
            "metadata": "{}",
            "search_name": genre.casefold(),
            "search_sort_name": genre.casefold(),
        },
    )
    await database.insert(
        DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
        {"genre_id": genre_id, "media_id": track_id, "media_type": MediaType.TRACK.value},
    )
    return track_id


async def _seed_winter_season(mass: MusicAssistant, user: User) -> tuple[int, int]:
    """Seed 50 plays in the season from 1 December 2026, and plays just outside it."""
    track_one = await _add_library_track(mass, "track-1", 200, 1995, "Rock")
    track_two = await _add_library_track(mass, "track-2", 100, 2005, "Pop")
    for item_id, timestamp, count, artists in (
        ("track-1", "2026-12-01T00:00:00", 5, [ARTIST_A]),
        ("track-1", "2026-12-02T10:00:00", 5, [ARTIST_A]),
        ("track-2", "2026-12-03T10:00:00", 5, [ARTIST_B, ARTIST_A]),
        ("track-2", "2026-12-10T10:00:00", 10, [ARTIST_B, ARTIST_A]),
        ("track-1", "2027-02-28T10:00:00", 20, [ARTIST_A]),
        ("track-3", "2027-02-28T23:59:00", 5, [ARTIST_C]),
        # the season ends at the start of 1 March
        ("track-1", "2027-03-01T00:00:00", 1, [ARTIST_A]),
    ):
        await _insert_plays(mass, user, item_id, timestamp, count, artists)
    return track_one, track_two


async def _wait_for_cached(mass: MusicAssistant, key: str) -> None:
    """Wait until the background store of a cached result has written its row."""
    database = mass.cache.database
    assert database is not None
    for _ in range(200):
        if await database.get_row(DB_TABLE_CACHE, {"provider": "statistics", "key": key}):
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"cache row for {key} was never written")


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 12, 17), date(2026, 9, 1)),
        (date(2027, 1, 15), date(2026, 9, 1)),
        (date(2027, 2, 28), date(2026, 9, 1)),
        (date(2027, 3, 1), date(2026, 12, 1)),
        (date(2027, 5, 31), date(2026, 12, 1)),
        (date(2027, 6, 1), date(2027, 3, 1)),
        (date(2027, 12, 1), date(2027, 9, 1)),
    ],
)
def test_last_finished_season(today: date, expected: date) -> None:
    """The last finished season is the three whole months before the current season."""
    assert _last_finished_season(today) == expected


@pytest.mark.parametrize(
    ("season_start", "timezone", "expected"),
    [
        (date(2026, 12, 1), "UTC", ("2026-12-01T00:00:00", "2027-03-01T00:00:00")),
        (date(2026, 12, 1), "Pacific/Auckland", ("2026-11-30T11:00:00", "2027-02-28T11:00:00")),
        # the season from 1 March starts in winter time and ends in summer time
        (date(2027, 3, 1), "Europe/Berlin", ("2027-02-28T23:00:00", "2027-05-31T22:00:00")),
        (date(2027, 9, 1), "America/New_York", ("2027-09-01T04:00:00", "2027-12-01T05:00:00")),
    ],
)
def test_season_bounds_follow_local_midnight(
    season_start: date, timezone: str, expected: tuple[str, str]
) -> None:
    """A season runs from local midnight of its first day to that of the next season."""
    assert _season_bounds(season_start, ZoneInfo(timezone)) == (
        _utc(expected[0]),
        _utc(expected[1]),
    )


def test_longest_streak_counts_consecutive_days() -> None:
    """The longest streak runs over consecutive days, across a month and year boundary."""
    days = [date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 3)]

    assert _longest_streak(days) == 3
    assert _longest_streak([date(2027, 1, 3)]) == 1


@pytest.mark.parametrize(("timezone", "has_wrap"), [("UTC", False), ("Europe/Berlin", True)])
async def test_wrap_starts_with_the_season_from_december_2026(
    mass: MusicAssistant, timezone: str, has_wrap: bool
) -> None:
    """The client's timezone picks the season; seasons before 1 December 2026 have no wrap."""
    user = await mass.webserver.auth.create_user("wrap-first-season")
    # enough plays in both seasons, so only its start keeps the earlier one from a wrap
    for timestamp in ("2026-10-15T12:00:00", "2026-12-15T12:00:00"):
        await _insert_plays(mass, user, "track-1", timestamp, 50)

    # already 1 March in Berlin, still 28 February in UTC
    with _as_user(user), _frozen_now("2027-02-28T23:30:00"):
        wrap = await mass.statistics.get_seasonal_wrap(timezone=timezone)

    assert (wrap is not None) is has_wrap
    if wrap is not None:
        assert wrap.summary.period == "2026-12-01"
        assert wrap.summary.period_start == _utc("2026-11-30T23:00:00")
        assert wrap.summary.period_end == _utc("2027-02-28T23:00:00")


@pytest.mark.parametrize(("plays", "has_wrap"), [(49, False), (50, True)])
async def test_wrap_needs_fifty_completed_track_plays(
    mass: MusicAssistant, plays: int, has_wrap: bool
) -> None:
    """A season with fewer than 50 completed track plays has no wrap, other plays aside."""
    user = await mass.webserver.auth.create_user("wrap-threshold")
    await _insert_plays(mass, user, "track-1", "2027-01-15T12:00:00", plays)
    await mass.music.database.insert(
        DB_TABLE_PLAY_HISTORY,
        {
            "item_id": "radio-1",
            "provider": "test-provider",
            "media_type": MediaType.RADIO.value,
            "userid": user.user_id,
            "name": "Radio",
            "timestamp": _utc("2027-01-15T12:00:00"),
        },
    )

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()

    assert (wrap is not None) is has_wrap
    if wrap is not None:
        assert wrap.summary.total_plays == plays


@pytest.mark.parametrize(
    ("history_start", "has_history"),
    [("2026-09-01T00:00:00", True), ("2026-10-15T12:00:00", False)],
)
async def test_wrap_recaps_the_season(
    mass: MusicAssistant, history_start: str, has_history: bool
) -> None:
    """A wrap sums the season's plays; the comparison needs history from the season before."""
    user = await mass.webserver.auth.create_user("wrap-season")
    track_one, track_two = await _seed_winter_season(mass, user)
    # the previous season only holds plays of artist C
    for timestamp in (history_start, "2026-11-30T23:59:59"):
        await _insert_plays(mass, user, "track-3", timestamp, 1, [ARTIST_C])

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    summary = wrap.summary
    assert (summary.period, summary.total_plays, summary.total_listening_seconds) == (
        "2026-12-01",
        50,
        30 * 200 + 15 * 100,
    )
    # track-3 and its artist are outside the library, and have no album
    assert (summary.unique_tracks, summary.unique_albums, summary.unique_artists) == (3, 2, 3)
    assert summary.top_genre == "Rock"
    assert (wrap.days_listened, wrap.longest_streak) == (5, 3)
    assert (wrap.busiest_day.timestamp, wrap.busiest_day.value) == ("2027-02-28", 25)
    assert [
        (entry.item.item_id, entry.play_count, entry.listening_seconds)
        for entry in wrap.top_artists
    ] == [("101", 45, 7500), ("102", 15, 1500), ("artist-c", 5, None)]
    assert [
        (
            entry.item.item_id,
            entry.play_count,
            [artist.name for artist in entry.artists or []],
        )
        for entry in wrap.top_tracks
    ] == [
        (str(track_one), 30, ["Artist A"]),
        (str(track_two), 15, ["Artist B", "Artist A"]),
        ("track-3", 5, ["Artist C"]),
    ]
    assert [(genre.name, genre.value) for genre in wrap.genres] == [("Rock", 30), ("Pop", 15)]
    assert [(decade.name, decade.value) for decade in wrap.decades] == [
        ("2000s", 15),
        ("1990s", 30),
    ]
    assert sum(point.value for point in wrap.listening_activity) == 50
    if has_history:
        assert wrap.previous_summary is not None
        assert (wrap.previous_summary.period, wrap.previous_summary.total_plays) == (
            "2026-09-01",
            2,
        )
        assert wrap.new_artists == 2
        assert wrap.top_new_artist is not None
        assert (wrap.top_new_artist.item.item_id, wrap.top_new_artist.play_count) == ("101", 45)
    else:
        assert wrap.previous_summary is None
        assert wrap.new_artists is None
        assert wrap.top_new_artist is None


@pytest.mark.parametrize(
    ("timezone", "expected"),
    [("UTC", (2, 2, "2027-01-15", 25)), ("Europe/Berlin", (1, 1, "2027-01-16", 50))],
)
async def test_wrap_days_count_track_plays_on_local_days(
    mass: MusicAssistant, timezone: str, expected: tuple[int, int, str, int]
) -> None:
    """The days of a wrap count completed track plays on the client's local days."""
    user = await mass.webserver.auth.create_user("wrap-days")
    # 00:30 on 16 January in Berlin
    await _insert_plays(mass, user, "track-1", "2027-01-15T23:30:00", 25)
    await _insert_plays(mass, user, "track-1", "2027-01-16T10:00:00", 25)
    await _insert_plays(mass, user, "radio-1", "2027-01-20T10:00:00", 60, None, MediaType.RADIO)

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap(timezone=timezone)

    assert wrap is not None
    assert (
        wrap.days_listened,
        wrap.longest_streak,
        wrap.busiest_day.timestamp,
        wrap.busiest_day.value,
    ) == expected
    # the heatmap shows when the user listens, to radio as well
    assert sum(point.value for point in wrap.listening_activity) == 110


async def test_wrap_new_artists_are_artists_first_played_in_the_season(
    mass: MusicAssistant,
) -> None:
    """New artists are the season's artists first played in it, in the library or not."""
    user = await mass.webserver.auth.create_user("wrap-new-artists")
    await _add_library_track(mass, "track-1", 200, 1995, "Rock")
    # the season's most played artist was already heard before it
    await _insert_plays(mass, user, "track-1", "2026-09-01T00:00:00", 1, [ARTIST_A])
    await _insert_plays(mass, user, "track-1", "2027-01-14T12:00:00", 40, [ARTIST_A])
    await _insert_plays(mass, user, "track-1", "2027-01-15T12:00:00", 10, [ARTIST_B])
    # a track outside the library, and a first play after the season
    await _insert_plays(mass, user, "track-3", "2027-01-16T12:00:00", 1, [ARTIST_C])
    await _insert_plays(mass, user, "track-1", "2027-03-05T12:00:00", 1, [ARTIST_D])

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    assert (wrap.summary.unique_artists, wrap.new_artists) == (3, 2)
    assert wrap.top_artists[0].item.item_id == ARTIST_A["item_id"]
    assert wrap.top_new_artist is not None
    assert wrap.top_new_artist.item.item_id == ARTIST_B["item_id"]


async def test_wrap_counts_tracks_and_artists_as_their_rankings(mass: MusicAssistant) -> None:
    """The unique tracks and artists match their rankings, also for plays outside the library."""
    user = await mass.webserver.auth.create_user("wrap-unique-counts")
    await _insert_plays(mass, user, "track-3", "2027-01-15T12:00:00", 30, [ARTIST_C])
    await _insert_plays(mass, user, "track-4", "2027-01-16T12:00:00", 20, [ARTIST_C, ARTIST_D])
    start_timestamp, end_timestamp = _season_bounds(date(2026, 12, 1), ZoneInfo("UTC"))

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()
    tracks = await mass.statistics._get_top_items(
        MediaType.TRACK, [user.user_id], start_timestamp, end_timestamp, 0
    )
    artists = await mass.statistics._get_season_artist_rows(
        [user.user_id], start_timestamp, end_timestamp
    )

    assert wrap is not None
    summary = wrap.summary
    assert (summary.unique_tracks, summary.unique_artists) == (len(tracks), len(artists)) == (2, 2)
    assert (summary.unique_albums, summary.total_listening_seconds) == (0, 0)


async def test_wrap_listening_time_covers_tracks_outside_the_library(
    mass: MusicAssistant,
) -> None:
    """The library length of a track goes first, and a play stores the length of any other."""
    user = await mass.webserver.auth.create_user("wrap-listening-time")
    await _add_library_track(mass, "track-1", 200, 1995, "Rock")
    await _add_library_track(mass, "track-2", 0, 2005, "Pop")
    january = "2027-01-15T12:00:00"
    await _insert_plays(mass, user, "track-1", january, 20, [ARTIST_A], duration=190)
    await _insert_plays(mass, user, "track-2", january, 10, [ARTIST_A], duration=100)
    await _insert_plays(mass, user, "track-3", january, 10, [ARTIST_C], duration=300)
    # plays of the same track from before its length was stored, crediting the artist
    # with other details
    old_credit = {**ARTIST_C, "name": "Artist C (old)"}
    await _insert_plays(mass, user, "track-3", "2027-01-14T12:00:00", 5, [old_credit])
    await _insert_plays(mass, user, "track-4", january, 5, [ARTIST_D])

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    assert (wrap.summary.total_plays, wrap.summary.unique_tracks) == (50, 4)
    assert wrap.summary.total_listening_seconds == 20 * 200 + 10 * 100 + 15 * 300
    assert {entry.item.item_id: entry.listening_seconds for entry in wrap.top_artists} == {
        ARTIST_A["item_id"]: 20 * 200 + 10 * 100,
        ARTIST_C["item_id"]: 15 * 300,
        ARTIST_D["item_id"]: None,
    }


async def test_wrap_holds_every_genre(mass: MusicAssistant) -> None:
    """The genres cover the whole season, so that a share can be taken from their sum."""
    user = await mass.webserver.auth.create_user("wrap-genres")
    for index in range(12):
        await _add_library_track(mass, f"track-{index}", 200, 1995, f"Genre {index}")
        await _insert_plays(mass, user, f"track-{index}", f"2027-01-{index + 1:02}T12:00:00", 5)

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    assert len(wrap.genres) == 12
    assert sum(genre.value for genre in wrap.genres) == wrap.summary.total_plays == 60


async def test_wrap_is_cached_per_user(mass: MusicAssistant) -> None:
    """A user's wrap is kept for its season, and another user never gets it."""
    alice = await mass.webserver.auth.create_user("wrap-cache-alice")
    bob = await mass.webserver.auth.create_user("wrap-cache-bob")
    await _insert_plays(mass, alice, "track-1", "2027-01-15T12:00:00", 50)

    with _frozen_now("2027-03-10T12:00:00"):
        with _as_user(alice):
            first = await mass.statistics.get_seasonal_wrap()
        await _wait_for_cached(mass, f"_get_seasonal_wrap.{alice.user_id}.2026-12-01.UTC")
        await _insert_plays(mass, alice, "track-1", "2027-01-16T12:00:00", 5)
        with _as_user(alice):
            cached = await mass.statistics.get_seasonal_wrap()
        with _as_user(bob):
            other = await mass.statistics.get_seasonal_wrap()

    assert first is not None
    assert cached is not None
    assert cached.summary.total_plays == first.summary.total_plays == 50
    assert other is None


@pytest.mark.parametrize("eviction_fails", [False, True], ids=["normal", "cache-unavailable"])
async def test_import_refreshes_cached_wraps_for_the_importing_user(
    mass: MusicAssistant, eviction_fails: bool
) -> None:
    """An import refreshes the user's cached misses in all time zones without affecting others."""
    alice = await mass.webserver.auth.create_user("wrap-import-alice")
    bob = await mass.webserver.auth.create_user("wrap-import-bob")
    track_id = await _add_library_track(mass, "import-track", 200, 1995, "Pop")
    await _insert_plays(mass, alice, "existing-track", "2027-01-15T12:00:00", 49)
    await _insert_plays(mass, bob, "existing-track", "2027-01-15T12:00:00", 50)
    timezones = ("UTC", "Europe/Berlin")

    with (
        _frozen_now("2027-03-10T12:00:00"),
        patch(
            "music_assistant.controllers.statistics.history.time.time",
            return_value=_utc("2027-03-10T12:00:00"),
        ),
    ):
        with _as_user(bob):
            wrap = await mass.statistics.get_seasonal_wrap()
            assert wrap is not None
            assert wrap.summary.total_plays == 50
        await _wait_for_cached(mass, f"_get_seasonal_wrap.{bob.user_id}.2026-12-01.UTC")
        await _insert_plays(mass, bob, "existing-track", "2027-01-16T12:00:00")
        with _as_user(alice):
            for timezone in timezones:
                assert await mass.statistics.get_seasonal_wrap(timezone=timezone) is None
                await _wait_for_cached(
                    mass, f"_get_seasonal_wrap.{alice.user_id}.2026-12-01.{timezone}"
                )
            with patch.object(
                mass.cache, "delete_prefix", wraps=mass.cache.delete_prefix
            ) as delete_prefix:
                if eviction_fails:
                    delete_prefix.side_effect = OperationalError("Cache is busy")
                assert (
                    await mass.statistics.import_track_play(
                        str(track_id), _utc("2027-01-20T12:00:00"), dry_run=False
                    )
                    == "imported"
                )
            for timezone in timezones:
                wrap = await mass.statistics.get_seasonal_wrap(timezone=timezone)
                assert wrap is not None
                assert wrap.summary.total_plays == 50
        with _as_user(bob):
            wrap = await mass.statistics.get_seasonal_wrap()
            assert wrap is not None
            assert wrap.summary.total_plays == 50


async def test_cancelled_history_import_finishes_wrap_invalidation(mass: MusicAssistant) -> None:
    """Dropping the request does not interrupt the cache update for a committed play."""
    user = await mass.webserver.auth.create_user("cancelled-wrap-import")
    track_id = await _add_library_track(mass, "import-track", 200, 1995, "Pop")
    delete_prefix = mass.cache.delete_prefix
    deleting = asyncio.Event()
    resume = asyncio.Event()
    deleted = asyncio.Event()

    async def pause_delete(prefix: str, provider: str, category: int = 0) -> None:
        deleting.set()
        await resume.wait()
        await delete_prefix(prefix, provider, category)
        deleted.set()

    with _as_user(user), patch.object(mass.cache, "delete_prefix", side_effect=pause_delete):
        async with asyncio.timeout(5):
            request = asyncio.create_task(
                mass.statistics.import_track_play(str(track_id), 1_000, dry_run=False)
            )
            try:
                await deleting.wait()
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            finally:
                resume.set()
            await deleted.wait()
    plays = await mass.music.database.get_rows(DB_TABLE_PLAY_HISTORY, {"userid": user.user_id})
    assert len(plays) == 1


async def test_cached_wrap_shows_current_availability(mass: MusicAssistant) -> None:
    """A cached wrap's artists and tracks show whether their provider is available now."""
    user = await mass.webserver.auth.create_user("wrap-availability")
    await _insert_plays(mass, user, "track-3", "2027-01-15T12:00:00", 50, [ARTIST_C])

    with _as_user(user), _frozen_now("2027-03-10T12:00:00"):
        await set_global_cache_values({"available_providers": set()})
        await mass.statistics.get_seasonal_wrap()
        await _wait_for_cached(mass, f"_get_seasonal_wrap.{user.user_id}.2026-12-01.UTC")
        await set_global_cache_values({"available_providers": {"test-provider"}})
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    assert wrap.top_artists[0].item.available
    assert wrap.top_tracks[0].item.available
    assert all(artist.available for artist in wrap.top_tracks[0].artists or [])


@pytest.mark.parametrize("timezone", ["UTC", "Europe/Berlin"])
async def test_rolling_commands_keep_plays_stamped_after_now(
    mass: MusicAssistant, timezone: str
) -> None:
    """The rolling periods have no end, so a play stamped in the future still counts."""
    user = await mass.webserver.auth.create_user("wrap-open-end")
    await _insert_plays(mass, user, "track-1", "2027-01-10T12:00:00")
    await _insert_plays(mass, user, "track-1", "2027-01-20T12:00:00")
    now = _utc("2027-01-15T12:00:00")

    with _as_user(user), patch("music_assistant.controllers.statistics.base.time.time") as clock:
        clock.return_value = now
        top_items = await mass.statistics.get_top_items(
            MediaType.TRACK, period="week", timezone=timezone
        )
        series = await mass.statistics.get_plays_over_time(period="week", timezone=timezone)
        activity = await mass.statistics.get_listening_activity(period="week", timezone=timezone)
        play_count = await mass.statistics.get_play_count(
            "track-1", "test-provider", MediaType.TRACK
        )

    assert [entry.play_count for entry in top_items] == [2]
    assert series[-1].timestamp == "2027-01-20"
    assert sum(point.value for point in series) == 2
    assert sum(point.value for point in activity) == 2
    assert play_count == 2


@pytest.mark.parametrize("timezone", ["UTC", "Europe/Berlin"])
async def test_wrap_queries_range_scan_the_play_history_index(
    mass: MusicAssistant, timezone: str
) -> None:
    """Every play history read of a wrap searches the user and timestamp index."""
    user = await mass.webserver.auth.create_user("wrap-query-plan")
    await _seed_winter_season(mass, user)
    # 50 plays in the Berlin season as well, which ends an hour before the UTC one
    await _insert_plays(mass, user, "track-1", "2027-01-15T12:00:00", 5, [ARTIST_A])
    await _insert_plays(mass, user, "track-3", "2026-08-01T00:00:00", 1, [ARTIST_C])
    database = mass.music.database
    # without planner statistics SQLite assumes large tables, as on a real install
    await database.execute("ANALYZE")
    await database.execute("DELETE FROM sqlite_stat1")
    await database.execute("ANALYZE sqlite_master")

    fetched: list[tuple[str, Any]] = []
    streamed: list[tuple[str, Any]] = []
    original_fetchall = database._db.execute_fetchall
    original_iter = database.iter_rows_from_query

    async def _spy_fetchall(sql: str, params: Any = None) -> Any:
        fetched.append((sql, params))
        return await original_fetchall(sql, params)

    async def _spy_iter(sql: str, params: Any = None) -> AsyncIterator[Any]:
        streamed.append((sql, params))
        async for row in original_iter(sql, params):
            yield row

    with (
        _as_user(user),
        _frozen_now("2027-03-10T12:00:00"),
        patch.object(database._db, "execute_fetchall", _spy_fetchall),
        patch.object(database, "iter_rows_from_query", _spy_iter),
    ):
        wrap = await mass.statistics.get_seasonal_wrap(timezone=timezone)

    assert wrap is not None
    assert wrap.previous_summary is not None
    captured = [
        (sql, params)
        for sql, params in (*fetched, *streamed)
        if DB_TABLE_PLAY_HISTORY in sql and sql.lstrip().startswith(("SELECT", "WITH"))
    ]
    # the local days, and in a timezone the activity too, are streamed
    assert len([sql for sql, _ in streamed if DB_TABLE_PLAY_HISTORY in sql]) == (
        1 if timezone == "UTC" else 2
    )
    for sql, params in captured:
        # only the lookup of the user's first play reads outside a range
        ranged = "userid = :user_id" not in sql
        assert ("timestamp < :end_timestamp" in sql) is ranged, sql
        plan = await database.get_rows_from_query(f"EXPLAIN QUERY PLAN {sql}", params, limit=0)
        reads = [row["detail"] for row in plan if f" {DB_TABLE_PLAY_HISTORY} " in row["detail"]]
        assert reads, sql
        for detail in reads:
            assert "play_history_user_timestamp_cov_idx" in detail, detail
            if ranged:
                assert "timestamp>? AND timestamp<?" in detail, detail
