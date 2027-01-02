"""Tests for what hiding a track leaves out of the statistics, and what it does not."""

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.helpers import set_global_cache_values

from music_assistant.constants import (
    DB_TABLE_LISTENING_SESSIONS,
    DB_TABLE_PLAY_HISTORY,
)
from music_assistant.helpers.datetime import utc_timestamp
from music_assistant.helpers.json import serialize_to_json
from music_assistant.mass import MusicAssistant

from .test_wrap import _add_library_track, _as_user, _frozen_now, _utc

# local times in Europe/Amsterdam are an hour later
HIT_PLAYED_AT = "2026-12-14T10:00:00"
OTHER_PLAYED_AT = "2026-12-15T11:00:00"
RADIO_PLAYED_AT = "2026-12-16T12:00:00"


async def _insert_play(
    mass: MusicAssistant,
    user: User,
    item_id: str,
    provider: str,
    timestamp: str = HIT_PLAYED_AT,
    media_type: MediaType = MediaType.TRACK,
    artist: str | None = None,
    name: str = "Track",
) -> None:
    """Insert one completed play."""
    credit = {"item_id": artist, "provider": "test-provider", "name": artist}
    await mass.music.database.insert(
        DB_TABLE_PLAY_HISTORY,
        {
            "item_id": item_id,
            "provider": provider,
            "media_type": media_type.value,
            "userid": user.user_id,
            "name": name,
            "timestamp": _utc(timestamp),
            "artists": serialize_to_json([credit]) if artist else None,
        },
    )


async def _seed_hit_and_other(mass: MusicAssistant, hider: User, listener: User) -> int:
    """
    Seed a hit that wins every statistic of its hider, and another track both users play.

    The hider plays the hit 5 times and the other track 3 times, the listener plays the hit
    once. A radio station that shares the library id of the hit is played once.

    :return: The library id of the hit.
    """
    hit_id = await _add_library_track(mass, "hit", 600, 1985, "Rock")
    other_id = await _add_library_track(mass, "other", 60, 1995, "Pop")
    # the hit plays under both its library id and its id on the music source
    for user, item_id, provider in (
        *((hider, str(hit_id), "library"),) * 3,
        *((hider, "hit", "test-provider"),) * 2,
        (listener, "hit", "test-provider"),
    ):
        await _insert_play(mass, user, item_id, provider, artist="Hit Artist", name="hit")
    for _ in range(3):
        await _insert_play(
            mass,
            hider,
            str(other_id),
            "library",
            OTHER_PLAYED_AT,
            artist="Other Artist",
            name="other",
        )
    await _insert_play(mass, hider, str(hit_id), "library", RADIO_PLAYED_AT, MediaType.RADIO)
    await mass.music.database.insert(
        DB_TABLE_LISTENING_SESSIONS,
        {
            "item_id": str(hit_id),
            "provider": "library",
            "media_type": MediaType.RADIO.value,
            "userid": hider.user_id,
            "queue_id": "queue",
            "timestamp": _utc(RADIO_PLAYED_AT),
            "seconds": 120,
            "name": "Station",
        },
    )
    return hit_id


def _named(attribute: str) -> Callable[[list[Any]], list[tuple[str, float]]]:
    """Return a reader of the name and the given value of ranked results."""

    def read(results: list[Any]) -> list[tuple[str, float]]:
        return [
            (result.item.name if hasattr(result, "play_count") else result.name, value)
            for result in results
            if (value := getattr(result, attribute)) is not None
        ]

    return read


def _buckets(results: list[Any]) -> list[tuple[str, int]]:
    """Return the non-empty buckets of a time series."""
    return [(point.timestamp, point.value) for point in results if point.value]


def _hours(results: list[Any]) -> list[tuple[int, int, int]]:
    """Return the weekday, hour and value of an activity heatmap."""
    return [(point.weekday, point.hour, point.value) for point in results]


# Each statistic for the hider and the listener together: of the hit only the one play of the
# listener is left, so the other track wins.
@pytest.mark.parametrize(
    ("query", "read", "expected"),
    [
        pytest.param(
            lambda stats, **users: stats.get_top_items(MediaType.TRACK, "all_time", **users),
            _named("play_count"),
            [("other", 3), ("hit", 1)],
            id="top tracks",
        ),
        pytest.param(
            lambda stats, **users: stats.get_top_items(MediaType.ALBUM, "all_time", **users),
            _named("play_count"),
            [("Album 1995", 3), ("Album 1985", 1)],
            id="top albums",
        ),
        pytest.param(
            lambda stats, **users: stats.get_top_items(MediaType.ARTIST, "all_time", **users),
            _named("play_count"),
            [("Other Artist", 3), ("Hit Artist", 1)],
            id="top artists",
        ),
        pytest.param(
            lambda stats, **users: stats.get_genre_distribution("all_time", **users),
            _named("value"),
            [("Pop", 3), ("Rock", 1)],
            id="genre distribution",
        ),
        pytest.param(
            lambda stats, **users: stats.get_decade_distribution("all_time", **users),
            _named("value"),
            [("1990s", 3), ("1980s", 1)],
            id="decade distribution",
        ),
        pytest.param(
            lambda stats, **users: stats.get_plays_over_time("all_time", **users),
            _buckets,
            [("2026-12-14", 1), ("2026-12-15", 3), ("2026-12-16", 1)],
            id="plays over time",
        ),
        pytest.param(
            lambda stats, **users: stats.get_plays_over_time(
                "all_time", timezone="Europe/Amsterdam", **users
            ),
            _buckets,
            [("2026-12-14", 1), ("2026-12-15", 3), ("2026-12-16", 1)],
            id="plays over time, local",
        ),
        pytest.param(
            lambda stats, **users: stats.get_listening_activity("all_time", **users),
            _hours,
            [(0, 10, 1), (1, 11, 3), (2, 12, 1)],
            id="listening activity",
        ),
        pytest.param(
            lambda stats, **users: stats.get_listening_activity(
                "all_time", "Europe/Amsterdam", **users
            ),
            _hours,
            [(0, 11, 1), (1, 12, 3), (2, 13, 1)],
            id="listening activity, local",
        ),
        pytest.param(
            lambda stats, **users: stats.get_listening_time_activity("all_time", **users),
            _hours,
            [(0, 10, 600), (1, 11, 180), (2, 12, 120)],
            id="listening time by weekday and hour",
        ),
        pytest.param(
            lambda stats, **users: stats.get_listening_time("all_time", "artist", **users),
            _named("minutes"),
            [("Hit Artist", 10), ("Other Artist", 3)],
            id="listening time per artist",
        ),
        pytest.param(
            lambda stats, **users: stats.get_listening_time("all_time", "genre", **users),
            _named("minutes"),
            [("Rock", 10), ("Pop", 3)],
            id="listening time per genre",
        ),
        pytest.param(
            lambda stats, **users: stats.get_play_count(
                "hit", "test-provider", MediaType.TRACK, **users
            ),
            int,
            1,
            id="play count",
        ),
        # a station is not the track it shares its library id with
        pytest.param(
            lambda stats, **users: stats.get_listening_time("all_time", "radio", **users),
            _named("minutes"),
            [("Station", 2)],
            id="radio listening time",
        ),
    ],
)
async def test_hidden_track_is_left_out_for_its_hider_only(
    mass: MusicAssistant,
    query: Callable[..., Awaitable[Any]],
    read: Callable[[Any], Any],
    expected: Any,
) -> None:
    """A statistic of several users leaves the hit out for the user who hid it."""
    hider = await mass.webserver.auth.create_user("hider", role=UserRole.ADMIN)
    listener = await mass.webserver.auth.create_user("listener")
    hit_id = await _seed_hit_and_other(mass, hider, listener)

    with _as_user(hider):
        await mass.statistics.hide_track(str(hit_id), "library", "hit")
        result = await query(mass.statistics, users=[hider.user_id, listener.user_id])

    assert read(result) == expected


async def test_hidden_track_is_left_out_of_every_part_of_the_wrap(mass: MusicAssistant) -> None:
    """The wrap of a season describes the listening without the hidden track."""
    hider = await mass.webserver.auth.create_user("hider")
    listener = await mass.webserver.auth.create_user("listener")
    hit_id = await _seed_hit_and_other(mass, hider, listener)
    # history from before the previous season, so the wrap has its comparison with that season
    await _insert_play(mass, hider, "old", "test-provider", "2026-08-01T10:00:00", artist="Old")

    with (
        _as_user(hider),
        _frozen_now("2027-03-15T12:00:00"),
        patch("music_assistant.controllers.statistics.wrap.MIN_WRAP_PLAYS", 1),
    ):
        await mass.statistics.hide_track(str(hit_id), "library", "hit")
        wrap = await mass.statistics.get_seasonal_wrap()

    assert wrap is not None
    assert (wrap.summary.total_plays, wrap.summary.total_listening_seconds) == (3, 180)
    assert (wrap.summary.unique_tracks, wrap.summary.unique_artists) == (1, 1)
    assert wrap.days_listened == 1
    assert [entry.item.name for entry in wrap.top_tracks] == ["other"]
    assert [entry.item.name for entry in wrap.top_artists] == ["Other Artist"]
    assert [genre.name for genre in wrap.genres] == ["Pop"]
    assert wrap.new_artists == 1


async def test_hidden_track_stays_in_the_play_history(mass: MusicAssistant) -> None:
    """The plain list of plays keeps the plays of a hidden track."""
    user = await mass.webserver.auth.create_user("hider")
    await _insert_play(mass, user, "hit", "test-provider")

    with _as_user(user):
        await mass.statistics.hide_track("hit", "test-provider", "hit")
        history = await mass.statistics.get_play_history()

    assert [item.item_id for item in history] == ["hit"]


async def test_list_hidden_tracks_reports_time_and_availability(mass: MusicAssistant) -> None:
    """A hidden track outside the library is available while its music source is loaded."""
    user = await mass.webserver.auth.create_user("hider")

    with _as_user(user):
        earliest = int(utc_timestamp())
        await mass.statistics.hide_track("hit", "test-provider", "hit")
        await set_global_cache_values({"available_providers": set()})
        [unloaded] = await mass.statistics.list_hidden_tracks()
        await set_global_cache_values({"available_providers": {"test-provider"}})
        [loaded] = await mass.statistics.list_hidden_tracks()

    assert not unloaded.item.available
    assert loaded.item.available
    assert isinstance(loaded.hidden_at, int)
    assert earliest <= loaded.hidden_at <= utc_timestamp()
