"""Completed-play history and recency membership queries."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any, Literal

from music_assistant_models.auth import Scope
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import ItemMapping
from music_assistant_models.statistics import PlayHistoryItem

from music_assistant.constants import (
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.controllers.statistics.base import (
    MAX_STATISTICS_RESULT_LIMIT,
    _StatisticsBase,
)
from music_assistant.controllers.statistics.queries import PROVIDER_MAPPING_JOIN
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.json import json_loads, serialize_to_json


class HistoryMixin(_StatisticsBase):
    """Completed-play history and recency membership queries."""

    @api_command("statistics/play_history", required_scope=Scope.LIBRARY_READ)
    async def get_play_history(
        self,
        limit: int = 50,
        media_types: list[MediaType] | None = None,
        played_after_timestamp: int | None = None,
        offset: int = 0,
    ) -> list[ItemMapping]:
        """
        Get paginated play history with optional time range filtering.

        Shows complete user history without provider availability filtering.

        :param limit: Maximum number of items to return (default 50).
        :param media_types: Optional list of media types to filter by.
        :param played_after_timestamp: Optional timestamp to filter items played after.
        :param offset: Number of matching items to skip.
        """
        user = get_current_user()
        if not user:
            return []
        db_rows = await self._get_play_history_rows(
            user.user_id, limit, media_types, played_after_timestamp, offset
        )

        available_providers = ("library", *get_global_cache_value("available_providers", []))

        result = [
            ItemMapping.from_dict(
                {
                    "item_id": db_row["item_id"],
                    "provider": db_row["provider"],
                    "media_type": db_row["media_type"],
                    "name": db_row["name"],
                    "image": json_loads(db_row["image"]) if db_row["image"] else None,
                    "available": db_row["provider"] in available_providers,
                }
            )
            for db_row in db_rows
        ]
        await self._refresh_item_references(result)
        return result

    @api_command("statistics/play_history_events", required_scope=Scope.LIBRARY_READ)
    async def get_play_history_events(
        self,
        limit: int = 50,
        media_types: list[MediaType] | None = None,
        played_after_timestamp: int | None = None,
        offset: int = 0,
    ) -> list[PlayHistoryItem]:
        """
        Get completed plays with their event IDs and timestamps for the current user.

        :param limit: Maximum number of items to return.
        :param media_types: Optional media types to include.
        :param played_after_timestamp: Optional earliest timestamp, in Unix seconds.
        :param offset: Number of matching items to skip.
        """
        user = get_current_user()
        if not user:
            return []
        rows = await self._get_play_history_rows(
            user.user_id, limit, media_types, played_after_timestamp, offset
        )
        available_providers = ("library", *get_global_cache_value("available_providers", []))
        result = [
            PlayHistoryItem.from_dict(
                {
                    "item_id": row["item_id"],
                    "provider": row["provider"],
                    "media_type": row["media_type"],
                    "name": row["name"],
                    "image": json_loads(row["image"]) if row["image"] else None,
                    "available": row["provider"] in available_providers,
                    "event_id": row["id"],
                    "played_at": row["timestamp"],
                    "artists": json_loads(row["artists"]) if row["artists"] else [],
                }
            )
            for row in rows
        ]
        item_references: list[ItemMapping] = list(result)
        await self._refresh_item_references(item_references)
        return result

    @api_command("statistics/import_track_play", required_scope=Scope.LIBRARY_WRITE)
    async def import_track_play(
        self, track_id: str, played_at: float, dry_run: bool = True
    ) -> Literal["would_import", "imported", "possible_duplicate"]:
        """
        Preview or import one completed play of a library track for the current user.

        Only an exact timestamp and library track match is checked for possible duplicates,
        including plays recorded under a provider mapping. Different timestamps can still
        represent the same play, and distinct plays can have the same timestamp.
        The import does not update playback progress, library play counts, or last-played
        fields, and does not send play reports to providers.

        :param track_id: The library track ID.
        :param played_at: The play timestamp in Unix seconds.
        :param dry_run: Preview without changing history; defaults to True.
        """
        user = get_current_user()
        if user is None:
            raise InsufficientPermissions("A signed-in user is required to import play history")
        if not track_id.isdecimal():
            raise InvalidDataError("Track ID must be a library track ID")
        if not math.isfinite(played_at) or played_at <= 0 or played_at > time.time():
            raise InvalidDataError("Play timestamp must be in the past")
        track = await self.mass.music.tracks.get_visible_library_item_by_prov_id(
            track_id, "library"
        )
        if track is None:
            raise MediaNotFoundError(f"Track not found in library: {track_id}")

        mapping_join = PROVIDER_MAPPING_JOIN.format(
            mapping="mapping",
            media_type="history.media_type",
            item_id="history.item_id",
            provider="history.provider",
        )
        duplicate_query = f"""
            SELECT 1 FROM {DB_TABLE_PLAY_HISTORY} AS history
            WHERE history.userid = :userid AND history.media_type = :media_type
                AND history.timestamp = :timestamp
                AND (
                    (history.provider = 'library' AND history.item_id = :item_id)
                    OR EXISTS (
                        SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} AS mapping
                        WHERE mapping.item_id = :item_id AND {mapping_join}
                    )
                )
        """
        params = {
            "userid": user.user_id,
            "media_type": MediaType.TRACK.value,
            "timestamp": played_at,
            "item_id": track.item_id,
        }
        if dry_run:
            matches = await self.mass.music.database.get_rows_from_query(
                duplicate_query, params, limit=1
            )
            return "possible_duplicate" if matches else "would_import"

        params.update(
            {
                "name": track.name,
                "image": serialize_to_json(track.image.to_dict()) if track.image else None,
                "artists": serialize_to_json(
                    [ItemMapping.from_item(artist).to_dict() for artist in track.artists]
                ),
            }
        )
        cursor = await self.mass.music.database.execute(
            f"""
            INSERT INTO {DB_TABLE_PLAY_HISTORY}
                (item_id, provider, media_type, userid, timestamp, user_initiated, name, image, artists)
            SELECT :item_id, 'library', :media_type, :userid, :timestamp, 0, :name, :image, :artists
            WHERE NOT EXISTS ({duplicate_query})
            """,
            params,
        )
        try:
            inserted = cursor.rowcount == 1
        finally:
            await cursor.close()
        await self.mass.music.database.commit()
        return "imported" if inserted else "possible_duplicate"

    async def _get_play_history_rows(
        self,
        user_id: str,
        limit: int,
        media_types: list[MediaType] | None,
        played_after_timestamp: int | None,
        offset: int,
    ) -> list[Mapping[str, Any]]:
        """Return the requested page of history rows for a user."""
        if limit < 1:
            raise InvalidDataError("Play history limit must be at least 1")
        if offset < 0:
            raise InvalidDataError("Play history offset cannot be negative")
        limit = min(limit, MAX_STATISTICS_RESULT_LIMIT)

        if media_types is None:
            media_types = [*MediaType.ALL, MediaType.PODCAST_EPISODE]
        media_types_str = "(" + ",".join(f'"{x.value}"' for x in media_types) + ")"

        query = f"""
            SELECT *
            FROM {DB_TABLE_PLAY_HISTORY}
            WHERE userid = :user_id
                AND media_type IN {media_types_str}
        """

        params: dict[str, Any] = {"user_id": user_id}

        if played_after_timestamp is not None:
            query += " AND timestamp >= :played_after_timestamp"
            params["played_after_timestamp"] = played_after_timestamp

        query += " ORDER BY timestamp DESC, id DESC"

        return await self.mass.music.database.get_rows_from_query(
            query, params, limit=limit, offset=offset
        )
