"""Seasonal wrap: a recap of the current user's listening over the last finished season."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Any

from music_assistant_models.auth import Scope
from music_assistant_models.enums import MediaType
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import ItemMapping
from music_assistant_models.media_items.metadata import MediaItemImage
from music_assistant_models.statistics import (
    ListeningSummary,
    SeasonalWrap,
    TimeSeriesPoint,
    TopItemResult,
)

from music_assistant.constants import DB_TABLE_PLAY_HISTORY, DB_TABLE_TRACKS
from music_assistant.controllers.cache import forget_cached, use_cache
from music_assistant.controllers.statistics.base import MAX_STATISTICS_RESULT_LIMIT
from music_assistant.controllers.statistics.queries import (
    PLAY_SECONDS,
    PLAYED_ITEM_KEY_COLUMNS,
    PLAYED_ITEM_MAPPING_JOIN,
    TRACK_ALBUMS_CTE,
    TRACK_ARTISTS_CTE,
    TRACK_HISTORY_CTE,
)
from music_assistant.controllers.statistics.rankings import RankingsMixin
from music_assistant.controllers.statistics.time_series import TimeSeriesMixin
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.datetime import get_timezone, utc
from music_assistant.helpers.json import json_loads

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from music_assistant.mass import MusicAssistant

FIRST_WRAP_SEASON = date(2026, 12, 1)
SEASON_MONTHS = 3
MIN_WRAP_PLAYS = 50
WRAP_TOP_ARTISTS = 5
WRAP_TOP_TRACKS = 10
WRAP_DECADES = 10


class WrapMixin(RankingsMixin, TimeSeriesMixin):
    """Seasonal wrap of the current user's listening."""

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize state for invalidations that still need to reach the cache."""
        super().__init__(mass)
        self._pending_wrap_invalidations: dict[str, object] = {}

    @api_command("statistics/seasonal_wrap", required_scope=Scope.LIBRARY_READ)
    async def get_seasonal_wrap(self, timezone: str = "UTC") -> SeasonalWrap | None:
        """
        Get the current user's wrap of the last finished season.

        A season is three whole calendar months, starting 1 December, 1 March, 1 June or
        1 September. Returns None when that season has no wrap: it starts before
        1 December 2026, or it holds fewer than 50 completed track plays.

        :param timezone: IANA timezone for the season boundaries and local days; defaults to UTC.
        """
        if (user := get_current_user()) is None:
            return None
        season_start = _last_finished_season(utc().astimezone(get_timezone(timezone)).date())
        if season_start < FIRST_WRAP_SEASON:
            return None
        await self._flush_wrap_invalidation(user.user_id)
        wrap = await self._get_seasonal_wrap(user.user_id, season_start, timezone)
        if wrap is not None:
            await self._refresh_wrap_references(wrap)
        return wrap

    async def invalidate_seasonal_wrap(self, user_id: str) -> None:
        """Drop all cached wraps for the user after a change to their play history."""
        self._pending_wrap_invalidations[user_id] = object()
        try:
            await self._flush_wrap_invalidation(user_id)
        except OperationalError:
            self.logger.exception("Could not invalidate seasonal wrap; will retry on next request")

    async def _flush_wrap_invalidation(self, user_id: str) -> None:
        """Retry a pending eviction before reading from the cache."""
        if (pending := self._pending_wrap_invalidations.get(user_id)) is None:
            return
        await forget_cached(self._get_seasonal_wrap, user_id)
        # An overlapping import may have queued a newer eviction while this one ran.
        if self._pending_wrap_invalidations.get(user_id) is pending:
            del self._pending_wrap_invalidations[user_id]

    # the cache keys on the call arguments, so the user is one of them
    @use_cache()
    async def _get_seasonal_wrap(
        self, user_id: str, season_start: date, timezone: str
    ) -> SeasonalWrap | None:
        """Return the wrap of a user's season, None when the season holds too few plays."""
        zone = get_timezone(timezone)
        user_ids = [user_id]
        start_timestamp, end_timestamp = _season_bounds(season_start, zone)
        summary = await self._get_listening_summary(
            user_ids, season_start, start_timestamp, end_timestamp
        )
        if summary.total_plays < MIN_WRAP_PLAYS:
            return None

        artist_rows = await self._get_season_artist_rows(user_ids, start_timestamp, end_timestamp)
        top_artists = [_artist_result(row) for row in artist_rows[:WRAP_TOP_ARTISTS]]
        top_tracks = await self._get_top_items(
            MediaType.TRACK, user_ids, start_timestamp, end_timestamp, WRAP_TOP_TRACKS
        )
        await self._set_track_artists(top_tracks, user_ids, start_timestamp, end_timestamp)
        # clients show a genre as its share of all genres, so none is left out
        genres = await self._get_genre_distribution(
            user_ids, start_timestamp, end_timestamp, MAX_STATISTICS_RESULT_LIMIT
        )
        summary.top_genre = genres[0].name if genres else None

        day_counts: dict[date, int] = {}
        async for local_time, count in self._iter_local_play_counts(
            user_ids, start_timestamp, end_timestamp, timezone, (MediaType.TRACK.value,)
        ):
            day_counts[local_time.date()] = day_counts.get(local_time.date(), 0) + count
        busiest_day = min(day_counts, key=lambda day: (-day_counts[day], day))

        wrap = SeasonalWrap(
            summary=summary,
            days_listened=len(day_counts),
            longest_streak=_longest_streak(day_counts),
            busiest_day=TimeSeriesPoint(
                timestamp=busiest_day.isoformat(), value=day_counts[busiest_day]
            ),
            top_artists=top_artists,
            top_tracks=top_tracks,
            genres=genres,
            decades=await self._get_decade_distribution(
                user_ids, start_timestamp, end_timestamp, WRAP_DECADES
            ),
            # every kind of play counts here, as in the heatmap of the statistics page
            listening_activity=await self._get_listening_activity(
                user_ids, start_timestamp, end_timestamp, timezone
            ),
        )

        previous_start = _month_start(season_start, -SEASON_MONTHS)
        previous_start_timestamp, _ = _season_bounds(previous_start, zone)
        first_played = await self._get_first_play_timestamp(user_id)
        # the comparison and the discoveries need history that covers the season before
        if first_played is not None and first_played <= previous_start_timestamp:
            previous_summary = await self._get_listening_summary(
                user_ids, previous_start, previous_start_timestamp, start_timestamp
            )
            previous_genres = await self._get_genre_distribution(
                user_ids, previous_start_timestamp, start_timestamp, 1
            )
            previous_summary.top_genre = previous_genres[0].name if previous_genres else None
            wrap.previous_summary = previous_summary
            new_artist_keys = await self._get_new_artist_keys(
                user_ids, start_timestamp, end_timestamp
            )
            wrap.new_artists = len(new_artist_keys)
            wrap.top_new_artist = next(
                (
                    _artist_result(row)
                    for row in artist_rows
                    if (row["item_id"], row["provider"]) in new_artist_keys
                ),
                None,
            )
        return wrap

    async def _get_listening_summary(
        self, user_ids: list[str], period: date, start_timestamp: float, end_timestamp: float
    ) -> ListeningSummary:
        """Return the completed track plays, listening time and unique counts of a period."""
        # tracks and artists count as in their rankings; the history holds no album, so
        # albums only cover plays of library tracks
        query = f"""
            WITH {TRACK_HISTORY_CTE}, {TRACK_ALBUMS_CTE}, {TRACK_ARTISTS_CTE}, played_items AS (
                SELECT {PLAYED_ITEM_KEY_COLUMNS}, played_pairs.play_count, played_pairs.duration
                FROM played_pairs
                {PLAYED_ITEM_MAPPING_JOIN}
            )
            SELECT
                (SELECT COALESCE(SUM(play_count), 0) FROM played_pairs) AS total_plays,
                (
                    SELECT COALESCE(
                        SUM(played_items.play_count * {PLAY_SECONDS.format(plays="played_items")}), 0
                    )
                    FROM played_items
                    LEFT JOIN {DB_TABLE_TRACKS} AS tracks
                        ON played_items.provider = 'library'
                        AND tracks.item_id = CAST(played_items.item_id AS INTEGER)
                ) AS total_listening_seconds,
                (
                    SELECT COUNT(*) FROM (SELECT DISTINCT item_id, provider FROM played_items)
                ) AS unique_tracks,
                (SELECT COUNT(DISTINCT item_id) FROM track_albums) AS unique_albums,
                (
                    SELECT COUNT(*) FROM (SELECT DISTINCT item_id, provider FROM track_artists)
                ) AS unique_artists
        """
        params = {
            "user_ids": user_ids,
            "media_type": MediaType.TRACK.value,
            "cutoff_timestamp": start_timestamp,
            "end_timestamp": end_timestamp,
        }
        row = (await self.mass.music.database.get_rows_from_query(query, params, limit=1))[0]
        return ListeningSummary(
            period=period.isoformat(),
            period_start=start_timestamp,
            period_end=end_timestamp,
            total_listening_seconds=float(row["total_listening_seconds"]),
            total_plays=row["total_plays"],
            unique_tracks=row["unique_tracks"],
            unique_albums=row["unique_albums"],
            unique_artists=row["unique_artists"],
        )

    async def _get_season_artist_rows(
        self, user_ids: list[str], start_timestamp: float, end_timestamp: float
    ) -> list[Mapping[str, Any]]:
        """Return every artist played in the range with plays and listening time, most first."""
        query = f"""
            WITH {TRACK_ARTISTS_CTE}
            SELECT
                track_artists.item_id,
                track_artists.provider,
                MAX(track_artists.name) AS name,
                MAX(track_artists.image) AS image,
                SUM(track_artists.play_count) AS play_count,
                SUM(
                    track_artists.play_count * {PLAY_SECONDS.format(plays="track_artists")}
                ) AS listening_seconds
            FROM track_artists
            LEFT JOIN {DB_TABLE_TRACKS} AS tracks
                ON tracks.item_id = track_artists.track_id
            GROUP BY track_artists.item_id, track_artists.provider
            ORDER BY play_count DESC, track_artists.provider, track_artists.item_id
        """
        params = {
            "user_ids": user_ids,
            "cutoff_timestamp": start_timestamp,
            "end_timestamp": end_timestamp,
        }
        return await self.mass.music.database.get_rows_from_query(query, params, limit=0)

    async def _set_track_artists(
        self,
        top_tracks: list[TopItemResult],
        user_ids: list[str],
        start_timestamp: float,
        end_timestamp: float,
    ) -> None:
        """Set on each top track the artists credited on its plays in the range."""
        params: dict[str, Any] = {
            "user_ids": user_ids,
            "cutoff_timestamp": start_timestamp,
            "end_timestamp": end_timestamp,
        }
        track_keys: list[str] = []
        for index, entry in enumerate(top_tracks):
            params[f"track_item_id_{index}"] = entry.item.item_id
            params[f"track_provider_{index}"] = entry.item.provider
            track_keys.append(f"(:track_item_id_{index}, :track_provider_{index})")
        # a track is identified as the track ranking resolves its plays
        query = f"""
            WITH {TRACK_ARTISTS_CTE}, credits AS (
                SELECT
                    COALESCE(CAST(track_id AS TEXT), played_item_id) AS track_item_id,
                    CASE
                        WHEN track_id IS NOT NULL THEN 'library' ELSE played_provider
                    END AS track_provider,
                    item_id,
                    provider,
                    name,
                    image,
                    credit_index
                FROM normalized_artist_credits
            ), top_tracks(track_item_id, track_provider) AS (
                VALUES {", ".join(track_keys)}
            )
            SELECT
                track_item_id,
                track_provider,
                item_id,
                provider,
                MAX(name) AS name,
                MAX(image) AS image
            FROM credits
            INNER JOIN top_tracks USING (track_item_id, track_provider)
            GROUP BY track_item_id, track_provider, item_id, provider
            ORDER BY track_item_id, track_provider, MIN(credit_index), provider, item_id
        """
        rows = await self.mass.music.database.get_rows_from_query(query, params, limit=0)
        artists_by_track: dict[tuple[str, str], list[ItemMapping]] = {}
        for row in rows:
            artists_by_track.setdefault((row["track_item_id"], row["track_provider"]), []).append(
                _artist_mapping(row)
            )
        for entry in top_tracks:
            entry.artists = artists_by_track.get((entry.item.item_id, entry.item.provider), [])

    async def _get_new_artist_keys(
        self, user_ids: list[str], start_timestamp: float, end_timestamp: float
    ) -> set[tuple[str, str]]:
        """Return the artists first played in the range, as (item_id, provider)."""
        query = f"""
            WITH {TRACK_ARTISTS_CTE}
            SELECT item_id, provider
            FROM track_artists
            GROUP BY item_id, provider
            HAVING MIN(first_played) >= :start_timestamp
        """
        params = {
            "user_ids": user_ids,
            "cutoff_timestamp": 0,
            "end_timestamp": end_timestamp,
            "start_timestamp": start_timestamp,
        }
        rows = await self.mass.music.database.get_rows_from_query(query, params, limit=0)
        return {(row["item_id"], row["provider"]) for row in rows}

    async def _get_first_play_timestamp(self, user_id: str) -> float | None:
        """Return when the user's play history starts, None without history."""
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT MIN(timestamp) AS first_played FROM {DB_TABLE_PLAY_HISTORY} "
            "WHERE userid = :user_id",
            {"user_id": user_id},
            limit=1,
        )
        return rows[0]["first_played"] if rows else None

    async def _refresh_wrap_references(self, wrap: SeasonalWrap) -> None:
        """Set the current availability on the artists and tracks of a wrap."""
        items = [
            *(entry.item for entry in wrap.top_artists),
            *(entry.item for entry in wrap.top_tracks),
            *(artist for entry in wrap.top_tracks for artist in entry.artists or []),
            *([wrap.top_new_artist.item] if wrap.top_new_artist else []),
        ]
        available_providers = ("library", *get_global_cache_value("available_providers", []))
        # the cached flags date from when the wrap was computed, and the refresh only narrows them
        for item in items:
            item.available = item.provider in available_providers
        await self._refresh_item_references(items)


def _last_finished_season(today: date) -> date:
    """Return the first day of the last season that ended on or before the given day."""
    return _month_start(today, -(today.month % SEASON_MONTHS) - SEASON_MONTHS)


def _season_bounds(season_start: date, zone: ZoneInfo) -> tuple[float, float]:
    """Return the Unix start and exclusive end of the season starting on the given day."""
    season_end = _month_start(season_start, SEASON_MONTHS)
    return (
        datetime.combine(season_start, time(), tzinfo=zone).timestamp(),
        datetime.combine(season_end, time(), tzinfo=zone).timestamp(),
    )


def _month_start(day: date, months: int) -> date:
    """Return the first day of the month the given number of months after the day's month."""
    month_index = day.year * 12 + day.month - 1 + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def _longest_streak(days: Iterable[date]) -> int:
    """Return the length of the longest run of consecutive days."""
    longest = current = 0
    previous: date | None = None
    for day in sorted(days):
        current = current + 1 if previous == day - timedelta(days=1) else 1
        longest = max(longest, current)
        previous = day
    return longest


def _artist_result(row: Mapping[str, Any]) -> TopItemResult:
    """Return the ranking entry of an artist row, without listening time when none is known."""
    listening_seconds = row["listening_seconds"]
    return TopItemResult(
        item=_artist_mapping(row),
        play_count=row["play_count"],
        listening_seconds=None if listening_seconds is None else float(listening_seconds),
    )


def _artist_mapping(row: Mapping[str, Any]) -> ItemMapping:
    """Return the item reference of an artist row."""
    image = None
    if row["image"] and (image_dict := json_loads(row["image"])):
        image = MediaItemImage.from_dict(image_dict)
    return ItemMapping(
        item_id=row["item_id"],
        provider=row["provider"],
        media_type=MediaType.ARTIST,
        name=row["name"],
        image=image,
    )
