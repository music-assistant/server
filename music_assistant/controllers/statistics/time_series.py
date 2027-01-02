"""Calendar buckets, listening activity and listening-time statistics."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from music_assistant_models.auth import Scope
from music_assistant_models.enums import ArtistType, MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import ItemMapping
from music_assistant_models.media_items.metadata import MediaItemImage
from music_assistant_models.statistics import (
    HeatmapPoint,
    ListeningTimeItem,
    TimeSeriesPoint,
)

from music_assistant.constants import (
    DB_TABLE_ARTISTS,
    DB_TABLE_AUDIOBOOK_ARTISTS,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_GENRES,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_TRACKS,
)
from music_assistant.controllers.statistics.base import (
    OPEN_END_TIMESTAMP,
    _StatisticsBase,
    genre_name_key,
    validate_statistics_limit,
)
from music_assistant.controllers.statistics.queries import (
    LISTENED_ITEMS_CTE,
    LISTENING_ACTIVITY_QUERY,
    LISTENING_EVENTS_QUERY,
    PLAY_EVENTS_QUERY,
    PLAY_HISTORY_EVENT_TYPE_SQL,
    PLAY_HISTORY_EVENT_TYPES,
    PLAY_HISTORY_EXCLUDED_CTE,
    PLAY_HISTORY_HIDDEN_FILTER,
    PLAY_SECONDS,
    TRACK_ARTISTS_CTE,
    TRACK_HISTORY_CTE,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.datetime import get_timezone
from music_assistant.helpers.json import json_loads

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

TIME_SERIES_DATE_FORMATS = {
    "hour": "%Y-%m-%d %H:00:00",
    "day": "%Y-%m-%d",
    "week": "%Y-%m-%d",
    "month": "%Y-%m",
}
# Every UTC offset, and every daylight-saving shift, is a multiple of 15 minutes.
HOUR_BUCKET_SCAN_STEP = timedelta(minutes=15)
# Longer than any daylight-saving shift (Antarctica/Troll moves two hours), taken off in UTC
# so the hour scan starts before the first bucket even when its local start is in a gap.
HOUR_BUCKET_SCAN_MARGIN = timedelta(hours=3)
# the media types of the listening time over time; an episode counts for its podcast
LISTENED_MEDIA_TYPES = (MediaType.AUDIOBOOK, MediaType.PODCAST)


class TimeSeriesMixin(_StatisticsBase):
    """Calendar buckets, listening activity and listening-time statistics."""

    @api_command("statistics/plays_over_time", required_scope=Scope.LIBRARY_READ)
    async def get_plays_over_time(
        self,
        period: str = "week",
        granularity: str = "day",
        timezone: str = "UTC",
        users: list[str] | None = None,
        all_users: bool = False,
    ) -> list[TimeSeriesPoint]:
        """
        Get play counts over time (time series data).

        The series is complete: every bucket from the start of the period (or the first play,
        for 'all_time') through the current bucket is returned oldest first, with a value of 0
        for buckets without plays. When the period holds no plays at all, an empty list is
        returned.

        :param period: Time period - 'today', 'week', 'month', 'year', 'all_time'.
        :param granularity: Time bucket size - 'hour', 'day', 'week', 'month'.
        :param timezone: IANA timezone for calendar buckets and boundaries; defaults to UTC.
        :param users: User ids or usernames whose plays are combined; defaults to the current user.
        :param all_users: Combine the plays of every user, instead of the given users.
        """
        if not (user_ids := await self._get_statistics_user_ids(users, all_users)):
            return []
        return await self._get_time_series(
            PLAY_EVENTS_QUERY,
            {"user_ids": user_ids, "media_types": PLAY_HISTORY_EVENT_TYPES},
            period,
            granularity,
            timezone,
        )

    @api_command("statistics/listening_time_over_time", required_scope=Scope.LIBRARY_READ)
    async def get_listening_time_over_time(
        self,
        period: str = "week",
        granularity: str = "day",
        timezone: str = "UTC",
        users: list[str] | None = None,
        all_users: bool = False,
        media_type: MediaType | None = None,
    ) -> list[TimeSeriesPoint]:
        """
        Get the seconds spent listening over time (time series data).

        Counts wall-clock playback of audiobooks and podcasts through Music Assistant in the hour
        it played in; with a timezone offset that is no whole hour, part of an hour can count in
        the hour before. The series is complete, like `plays_over_time`.

        :param period: Time period - 'today', 'week', 'month', 'year', 'all_time'.
        :param granularity: Time bucket size - 'hour', 'day', 'week', 'month'.
        :param timezone: IANA timezone for calendar buckets and boundaries; defaults to UTC.
        :param users: User ids or usernames whose listening is combined; defaults to the
            current user.
        :param all_users: Combine the listening of every user, instead of the given users.
        :param media_type: Only count 'audiobook' or 'podcast'; both when omitted.
        """
        if media_type not in (None, *LISTENED_MEDIA_TYPES):
            raise InvalidDataError("media_type must be 'audiobook' or 'podcast'")
        if not (user_ids := await self._get_statistics_user_ids(users, all_users)):
            return []
        return await self._get_time_series(
            LISTENING_EVENTS_QUERY,
            {
                "user_ids": user_ids,
                "media_types": (media_type,) if media_type else LISTENED_MEDIA_TYPES,
            },
            period,
            granularity,
            timezone,
        )

    @api_command("statistics/listening_activity", required_scope=Scope.LIBRARY_READ)
    async def get_listening_activity(
        self,
        period: str = "week",
        timezone: str = "UTC",
        users: list[str] | None = None,
        all_users: bool = False,
    ) -> list[HeatmapPoint]:
        """
        Get listening activity heatmap (plays by hour of day and weekday).

        :param period: Time period - 'today', 'week', 'month', 'year', 'all_time'.
        :param timezone: IANA timezone for calendar buckets and boundaries; defaults to UTC.
        :param users: User ids or usernames whose plays are combined; defaults to the current user.
        :param all_users: Combine the plays of every user, instead of the given users.
        """
        if not (user_ids := await self._get_statistics_user_ids(users, all_users)):
            return []

        cutoff_timestamp = self._get_period_cutoff(period, timezone)
        return await self._get_listening_activity(
            user_ids, cutoff_timestamp, OPEN_END_TIMESTAMP, timezone
        )

    @api_command("statistics/listening_time_activity", required_scope=Scope.LIBRARY_READ)
    async def get_listening_time_activity(
        self,
        period: str = "week",
        timezone: str = "UTC",
        users: list[str] | None = None,
        all_users: bool = False,
    ) -> list[HeatmapPoint]:
        """
        Get the seconds spent listening by hour of day and weekday.

        Music counts with the length of its completed tracks, audiobooks, podcasts and radio with
        their measured wall-clock playback; tracks without a known length are omitted. With a
        timezone offset that is no whole hour, part of an hour can count in the hour before.

        :param period: Time period - 'today', 'week', 'month', 'year', 'all_time'.
        :param timezone: IANA timezone for calendar buckets and boundaries; defaults to UTC.
        :param users: User ids or usernames whose listening is combined; defaults to the
            current user.
        :param all_users: Combine the listening of every user, instead of the given users.
        """
        if not (user_ids := await self._get_statistics_user_ids(users, all_users)):
            return []
        params = {
            "user_ids": user_ids,
            "cutoff_timestamp": self._get_period_cutoff(period, timezone),
            "end_timestamp": OPEN_END_TIMESTAMP,
            "media_types": (*LISTENED_MEDIA_TYPES, MediaType.RADIO),
        }
        return await _sum_by_weekday_and_hour(
            self._iter_local_totals(LISTENING_ACTIVITY_QUERY, params, timezone)
        )

    @api_command("statistics/listening_time", required_scope=Scope.LIBRARY_READ)
    async def get_listening_time(
        self,
        period: str = "week",
        group_by: str = "artist",
        limit: int = 10,
        timezone: str = "UTC",
        users: list[str] | None = None,
        all_users: bool = False,
    ) -> list[ListeningTimeItem]:
        """
        Sum the listening time per artist, genre, audiobook, podcast, radio, author or narrator.

        Artist and genre time is the length of the tracks of completed plays; plays of a track
        without a known length are omitted, and genre grouping only covers library tracks with
        a genre. Audiobook, podcast, radio, author and narrator time is the measured wall-clock
        playback through Music Assistant (an episode counts for its podcast); author and
        narrator time only counts library audiobooks whose authors and narrators are artists in
        the library, not those with plain names. All but genre results carry the item in `item`,
        so same-named ones stay separate; genre results have no `item`.

        :param period: Time period - 'today', 'week', 'month', 'year', 'all_time'.
        :param group_by: Group by 'artist', 'genre', 'audiobook', 'podcast', 'radio', 'author'
            or 'narrator' (default 'artist').
        :param limit: Maximum number of items to return (default 10).
        :param timezone: IANA timezone for calendar boundaries; defaults to UTC.
        :param users: User ids or usernames whose plays are combined; defaults to the current user.
        :param all_users: Combine the plays of every user, instead of the given users.
        """
        if not (user_ids := await self._get_statistics_user_ids(users, all_users)):
            return []
        limit = validate_statistics_limit(limit)
        if group_by not in (
            "artist",
            "genre",
            "audiobook",
            "podcast",
            "radio",
            "author",
            "narrator",
        ):
            raise InvalidDataError(
                "group_by must be 'artist', 'genre', 'audiobook', 'podcast', 'radio', 'author' "
                "or 'narrator'"
            )
        media_type = MediaType.TRACK
        if group_by in ("audiobook", "podcast", "radio"):
            media_type = MediaType(group_by)
        elif group_by in ("author", "narrator"):
            media_type = MediaType.AUDIOBOOK

        cutoff_timestamp = self._get_period_cutoff(period, timezone)
        params = {
            "user_ids": user_ids,
            "media_type": media_type.value,
            "cutoff_timestamp": cutoff_timestamp,
            "end_timestamp": OPEN_END_TIMESTAMP,
        }

        if group_by == "artist":
            query = f"""
                WITH {PLAY_HISTORY_EXCLUDED_CTE}, {TRACK_ARTISTS_CTE}, artist_plays AS (
                    SELECT
                        track_artists.play_count,
                        track_artists.item_id AS artist_item_id,
                        track_artists.provider AS artist_provider,
                        track_artists.name AS name,
                        track_artists.image AS image,
                        {PLAY_SECONDS.format(plays="track_artists")} AS duration
                    FROM track_artists
                    LEFT JOIN {DB_TABLE_TRACKS} AS tracks
                        ON tracks.item_id = track_artists.track_id
                )
                SELECT
                    artist_item_id AS item_id,
                    artist_provider AS provider,
                    '{MediaType.ARTIST.value}' AS media_type,
                    MAX(name) as name,
                    MAX(image) as image,
                    SUM(duration * play_count) as total_seconds
                FROM artist_plays
                GROUP BY artist_item_id, artist_provider
                ORDER BY total_seconds DESC, artist_provider, artist_item_id
            """
        elif group_by in ("audiobook", "podcast", "radio"):
            query = f"""
                WITH {LISTENED_ITEMS_CTE}
                SELECT
                    item_id,
                    provider,
                    media_type,
                    MAX(name) AS name,
                    MAX(image) AS image,
                    SUM(total_seconds) AS total_seconds
                FROM listened_items
                GROUP BY item_id, provider, media_type
                ORDER BY total_seconds DESC, provider, item_id
            """
        elif group_by in ("author", "narrator"):
            params["artist_type"] = ArtistType(group_by).value
            query = f"""
                WITH {LISTENED_ITEMS_CTE}
                SELECT
                    CAST(artists.item_id AS TEXT) AS item_id,
                    'library' AS provider,
                    '{MediaType.ARTIST.value}' AS media_type,
                    artists.name AS name,
                    json_extract(artists.metadata, '$.images[0]') AS image,
                    SUM(listened_items.total_seconds) AS total_seconds
                FROM listened_items
                INNER JOIN {DB_TABLE_AUDIOBOOK_ARTISTS} AS audiobook_artists
                    ON audiobook_artists.audiobook_id = CAST(listened_items.item_id AS INTEGER)
                INNER JOIN {DB_TABLE_ARTISTS} AS artists
                    ON artists.item_id = audiobook_artists.artist_id
                    AND artists.artist_type = :artist_type
                WHERE listened_items.provider = 'library'
                GROUP BY artists.item_id
                ORDER BY total_seconds DESC, artists.item_id
            """
        else:
            query = f"""
                WITH {PLAY_HISTORY_EXCLUDED_CTE}, {TRACK_HISTORY_CTE}, genre_plays AS (
                    SELECT
                        history_tracks.play_count,
                        genres.item_id,
                        genres.name,
                        genres.translation_key,
                        genres.content_type,
                        tracks.duration AS duration
                    FROM history_tracks
                    INNER JOIN {DB_TABLE_TRACKS} AS tracks
                        ON tracks.item_id = history_tracks.track_id
                    INNER JOIN {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING} AS genre_mappings
                        ON genre_mappings.media_id = history_tracks.track_id
                        AND genre_mappings.media_type = :media_type
                    INNER JOIN {DB_TABLE_GENRES} AS genres
                        ON genres.item_id = genre_mappings.genre_id
                    WHERE tracks.duration > 0
                )
                SELECT
                    item_id,
                    name,
                    translation_key,
                    content_type,
                    SUM(duration * play_count) as total_seconds
                FROM genre_plays
                GROUP BY item_id
                ORDER BY total_seconds DESC, name
            """

        rows = await self.mass.music.database.get_rows_from_query(query, params, limit=limit)
        available_providers = ("library", *get_global_cache_value("available_providers", []))
        result: list[ListeningTimeItem] = []
        for row in rows:
            if row["total_seconds"] is None or row["total_seconds"] <= 0:
                continue
            item_mapping = None
            translation_key = None
            if group_by != "genre":
                image = None
                if row["image"] and (image_dict := json_loads(row["image"])):
                    image = MediaItemImage.from_dict(image_dict)
                item_mapping = ItemMapping(
                    item_id=row["item_id"],
                    provider=row["provider"],
                    media_type=MediaType(row["media_type"]),
                    name=row["name"],
                    image=image,
                    available=row["provider"] in available_providers,
                )
            else:
                translation_key = genre_name_key(row)
            result.append(
                ListeningTimeItem(
                    name=row["name"],
                    translation_key=translation_key,
                    minutes=round(row["total_seconds"] / 60, 1),
                    item=item_mapping,
                )
            )

        await self._refresh_item_references(
            [entry.item for entry in result if entry.item is not None]
        )
        return result

    async def _get_time_series(
        self,
        events_query: str,
        params: dict[str, Any],
        period: str,
        granularity: str,
        timezone: str,
    ) -> list[TimeSeriesPoint]:
        """Sum the values of timed events per calendar bucket, filling empty buckets."""
        cutoff_timestamp = self._get_period_cutoff(period, timezone)
        now_timestamp = time.time()

        if granularity not in TIME_SERIES_DATE_FORMATS:
            raise InvalidDataError("granularity must be hour, day, week, or month")
        date_format = TIME_SERIES_DATE_FORMATS[granularity]
        zone = get_timezone(timezone)
        params = {
            **params,
            "cutoff_timestamp": cutoff_timestamp,
            "end_timestamp": OPEN_END_TIMESTAMP,
        }
        buckets: dict[str, int] = {}
        if timezone != "UTC":
            async for local_time, total in self._iter_local_totals(events_query, params, timezone):
                bucket = _bucket_key(local_time, granularity)
                buckets[bucket] = buckets.get(bucket, 0) + total
        else:
            bucket_seconds = 3600 if granularity == "hour" else 86400
            bucket_expression = f"strftime('{date_format}', bucket * {bucket_seconds}, 'unixepoch')"
            if granularity == "week":
                bucket_expression = "date(((bucket + 3) / 7 * 7 - 3) * 86400, 'unixepoch')"

            query = f"""
                SELECT
                    {bucket_expression} AS time_bucket,
                    SUM(total) AS total
                FROM (
                    SELECT CAST(timestamp AS INTEGER) / {bucket_seconds} AS bucket,
                        SUM(value) AS total
                    FROM ({events_query})
                    GROUP BY bucket
                )
                GROUP BY time_bucket
                ORDER BY time_bucket ASC
            """

            rows = await self.mass.music.database.get_rows_from_query(query, params, limit=0)
            buckets = {row["time_bucket"]: row["total"] for row in rows}

        if not buckets:
            return []
        first_bucket = min(buckets)
        if period != "all_time":
            period_start = datetime.fromtimestamp(cutoff_timestamp, UTC).astimezone(zone)
            first_bucket = min(first_bucket, _bucket_key(period_start, granularity))
        current_time = datetime.fromtimestamp(now_timestamp, UTC).astimezone(zone)
        # Events stamped after the current bucket (clock skew) still extend the series.
        last_bucket = max(*buckets, _bucket_key(current_time, granularity))
        return [
            TimeSeriesPoint(timestamp=bucket, value=buckets.get(bucket, 0))
            for bucket in _iter_bucket_keys(first_bucket, last_bucket, granularity, zone)
        ]

    async def _get_listening_activity(
        self, user_ids: list[str], cutoff_timestamp: float, end_timestamp: float, timezone: str
    ) -> list[HeatmapPoint]:
        """Return the plays per local hour and weekday of the given users in [cutoff, end)."""
        if timezone != "UTC":
            return await _sum_by_weekday_and_hour(
                self._iter_local_play_counts(user_ids, cutoff_timestamp, end_timestamp, timezone)
            )

        query = f"""
            WITH {PLAY_HISTORY_EXCLUDED_CTE}
            SELECT
                bucket % 24 AS hour,
                (bucket / 24 + 3) % 7 AS weekday,
                SUM(play_count) AS play_count
            FROM (
                SELECT CAST(timestamp AS INTEGER) / 3600 AS bucket,
                    COUNT(*) AS play_count
                FROM {DB_TABLE_PLAY_HISTORY}
                WHERE userid IN :user_ids
                    AND timestamp >= :cutoff_timestamp
                    AND timestamp < :end_timestamp
                    AND media_type IN ({PLAY_HISTORY_EVENT_TYPE_SQL})
                    AND {PLAY_HISTORY_HIDDEN_FILTER}
                GROUP BY bucket
            )
            GROUP BY hour, weekday
            ORDER BY weekday, hour
        """

        params = {
            "user_ids": user_ids,
            "cutoff_timestamp": cutoff_timestamp,
            "end_timestamp": end_timestamp,
        }

        rows = await self.mass.music.database.get_rows_from_query(query, params)

        return [
            HeatmapPoint(hour=row["hour"], weekday=row["weekday"], value=row["play_count"])
            for row in rows
        ]

    async def _iter_local_play_counts(
        self,
        user_ids: list[str],
        cutoff_timestamp: float,
        end_timestamp: float,
        timezone: str,
        media_types: tuple[str, ...] = PLAY_HISTORY_EVENT_TYPES,
    ) -> AsyncGenerator[tuple[datetime, int]]:
        """Yield completed play counts of the given media types with their local event time."""
        params = {
            "user_ids": user_ids,
            "cutoff_timestamp": cutoff_timestamp,
            "end_timestamp": end_timestamp,
            "media_types": media_types,
        }
        async for local_time, count in self._iter_local_totals(PLAY_EVENTS_QUERY, params, timezone):
            yield local_time, count

    async def _iter_local_totals(
        self, events_query: str, params: dict[str, Any], timezone: str
    ) -> AsyncGenerator[tuple[datetime, int]]:
        """Yield the summed values of timed events with their local event time."""
        # Recorded-history zone offsets align to 15-minute UTC buckets; grouping first keeps
        # the per-play conversion out of Python and preserves local hour/day boundaries.
        query = f"""
            SELECT CAST(timestamp AS INTEGER) / 900 AS bucket, SUM(value) AS total
            FROM ({events_query})
            GROUP BY bucket
        """
        zone = get_timezone(timezone)
        async for row in self.mass.music.database.iter_rows_from_query(query, params):
            yield (
                datetime.fromtimestamp(row["bucket"] * 900, UTC).astimezone(zone),
                row["total"],
            )


async def _sum_by_weekday_and_hour(
    local_totals: AsyncIterator[tuple[datetime, int]],
) -> list[HeatmapPoint]:
    """Sum timed values per local weekday and hour."""
    buckets: dict[tuple[int, int], int] = {}
    async for local_time, total in local_totals:
        bucket = (local_time.weekday(), local_time.hour)
        buckets[bucket] = buckets.get(bucket, 0) + total
    return [
        HeatmapPoint(hour=hour, weekday=weekday, value=total)
        for (weekday, hour), total in sorted(buckets.items())
    ]


def _bucket_key(local_time: datetime, granularity: str) -> str:
    """Return the time-series bucket key of a local time."""
    if granularity == "week":
        local_time -= timedelta(days=local_time.weekday())
    return local_time.strftime(TIME_SERIES_DATE_FORMATS[granularity])


def _iter_bucket_keys(
    first_bucket: str, last_bucket: str, granularity: str, zone: ZoneInfo
) -> Iterator[str]:
    """
    Yield every bucket key from the first through the last bucket, oldest first.

    :param first_bucket: Key of the first bucket.
    :param last_bucket: Key of the last bucket.
    :param granularity: Time bucket size - 'hour', 'day', 'week', 'month'.
    :param zone: Timezone the bucket keys are expressed in.
    """
    if granularity == "hour":
        # Walk real time in steps no offset change can skip, starting well before the first
        # bucket (whose local start may fall in a gap), keeping each local hour that exists at
        # all, even partly, once and in order however far a daylight-saving change rolls back.
        date_format = TIME_SERIES_DATE_FORMATS["hour"]
        first_start = datetime.strptime(first_bucket, date_format).replace(tzinfo=zone)
        current = first_start.astimezone(UTC) - HOUR_BUCKET_SCAN_MARGIN
        previous: str | None = None
        while (bucket := current.astimezone(zone).strftime(date_format)) <= last_bucket:
            if bucket >= first_bucket and (previous is None or bucket > previous):
                yield bucket
                previous = bucket
            current += HOUR_BUCKET_SCAN_STEP
        return
    if granularity == "month":
        year, month = (int(part) for part in first_bucket.split("-"))
        while (bucket := f"{year:04d}-{month:02d}") <= last_bucket:
            yield bucket
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return
    step = timedelta(days=7 if granularity == "week" else 1)
    day = date.fromisoformat(first_bucket)
    while (bucket := day.isoformat()) <= last_bucket:
        yield bucket
        day += step
