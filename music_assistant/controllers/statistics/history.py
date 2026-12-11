"""Completed-play history and recency membership queries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Mapping
from typing import Any, Literal

from music_assistant_models.auth import Scope
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature, ProviderType
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import ItemMapping, SearchResults, Track
from music_assistant_models.statistics import PlayHistoryItem

from music_assistant.constants import (
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.controllers.statistics.base import (
    MAX_STATISTICS_RESULT_LIMIT,
    _StatisticsBase,
)
from music_assistant.controllers.statistics.queries import (
    HISTORY_IMPORT_PROVIDER,
    PROVIDER_MAPPING_JOIN,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.compare import compare_strings
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.models.music_provider import MusicProvider


class HistoryMixin(_StatisticsBase):
    """Completed-play history and recency membership queries."""

    @api_command("statistics/search_history_candidates", required_scope=Scope.LIBRARY_READ)
    async def search_history_candidates(
        self,
        titles: list[str],
        artists: list[str],
        albums: list[str],
        recording_mbids: list[str],
        providers: list[str] | None = None,
    ) -> list[SearchResults | None]:
        """
        Find provider candidates for historical tracks using bounded artist searches.

        The result corresponds to the input order. None means a provider result reached
        the search limit or lacks full track details. An empty result means no sufficiently
        supported candidate was found, not that none exists.

        :param titles: Track titles.
        :param artists: Corresponding credited artists, at most five distinct artists.
        :param albums: Corresponding album titles, or an empty string when unknown.
        :param recording_mbids: Corresponding MusicBrainz recording IDs, or empty strings.
        :param providers: Visible provider instance IDs, or None for all searchable music sources.
        """
        if not 1 <= len(titles) <= 200:
            raise InvalidDataError("Provide between 1 and 200 tracks")
        if (
            len(artists) != len(titles)
            or len(albums) != len(titles)
            or len(recording_mbids) != len(titles)
        ):
            raise InvalidDataError("Track metadata lists must have equal lengths")
        if any(
            not title.strip() or not artist.strip()
            for title, artist in zip(titles, artists, strict=True)
        ):
            raise InvalidDataError("Every track needs a title and artist")
        artist_names: dict[str, str] = {}
        for artist in artists:
            artist_names.setdefault(artist.strip().casefold(), artist.strip())
        if len(artist_names) > 5:
            raise InvalidDataError("At most five artists can be searched at once")
        if providers is None:
            loaded = self.mass.music.providers
            visible = visible_music_sources(self.mass, get_current_user())
            loaded_ids = {provider.instance_id for provider in loaded}
            for config in await self.mass.config.get_provider_configs(
                provider_type=ProviderType.MUSIC, include_unavailable=True
            ):
                if (
                    config.enabled
                    and (visible is None or config.instance_id in visible)
                    and config.instance_id not in loaded_ids
                ):
                    raise ResourceTemporarilyUnavailable(
                        f"Configured music source {config.instance_id} is unavailable"
                    )
            providers = [
                provider.instance_id
                for provider in loaded
                if ProviderFeature.SEARCH in provider.supported_features
                and MediaType.TRACK in provider.supported_media_types
            ]
        if not providers or len(set(providers)) != len(providers):
            raise InvalidDataError("Select at least one distinct searchable provider")
        for instance_id in providers:
            provider = self.mass.music.resolve_visible_provider(instance_id, strict=True)
            if (
                not isinstance(provider, MusicProvider)
                or ProviderFeature.SEARCH not in provider.supported_features
                or MediaType.TRACK not in provider.supported_media_types
            ):
                raise InvalidDataError("A selected provider does not support track search")

        found: dict[str, list[Track]] = {}
        incomplete: set[str] = set()
        for key, artist in artist_names.items():
            found[key] = []
            for instance_id in providers:
                results = await self.mass.music.search_provider(
                    artist,
                    instance_id,
                    [MediaType.TRACK],
                    limit=50,
                    allowed_provider_instances={instance_id},
                )
                if len(results.tracks) >= 50 or any(
                    not isinstance(item, Track) for item in results.tracks
                ):
                    incomplete.add(key)
                found[key].extend(item for item in results.tracks if isinstance(item, Track))

        matched: list[SearchResults | None] = []
        for title, artist, album, mbid in zip(
            titles, artists, albums, recording_mbids, strict=True
        ):
            await asyncio.sleep(0)
            key = artist.strip().casefold()
            if key in incomplete:
                matched.append(None)
                continue
            candidates = [
                track
                for track in found[key]
                if track.available
                and track.is_playable
                and not track.version
                and compare_strings(title, track.name, strict=True)
                and any(
                    compare_strings(artist, credit.name, strict=True) for credit in track.artists
                )
                and (
                    not album
                    or (
                        track.album is not None
                        and compare_strings(album, track.album.name, strict=True)
                    )
                )
                and (
                    not mbid
                    or not any(kind == ExternalID.MB_RECORDING for kind, _ in track.external_ids)
                    or any(
                        kind == ExternalID.MB_RECORDING and value.casefold() == mbid.casefold()
                        for kind, value in track.external_ids
                    )
                )
                and (
                    (
                        bool(mbid)
                        and any(
                            kind == ExternalID.MB_RECORDING and value.casefold() == mbid.casefold()
                            for kind, value in track.external_ids
                        )
                    )
                    or bool(album)
                )
            ]
            matched.append(SearchResults(tracks=candidates))
        return matched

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
        item_references.extend(
            artist
            for event in result
            for artist in event.artists
            if artist.provider == HISTORY_IMPORT_PROVIDER
        )
        await self._refresh_item_references(item_references)
        return result

    @api_command("statistics/import_track_play", required_scope=Scope.LIBRARY_WRITE)
    async def import_track_play(
        self,
        track_id: str,
        played_at: float,
        dry_run: bool = True,
        allow_duplicate: bool = False,
        provider: str = "library",
        search_artist: str | None = None,
    ) -> Literal["would_import", "imported", "possible_duplicate"]:
        """
        Preview or import one completed play of a library or provider track.

        An exact timestamp and library track match, including provider mappings, is reported
        as a possible duplicate. Previously imported unmatched plays with the same title,
        artist and timestamp are also reported. Different timestamps can still represent the
        same play, and distinct plays can have the same timestamp.
        The import does not update playback progress, library play counts, or last-played
        fields, and does not send play reports to providers.

        :param track_id: Track ID on the selected provider.
        :param played_at: The play timestamp in Unix seconds.
        :param dry_run: Preview without changing history; defaults to True.
        :param allow_duplicate: Import a possible duplicate after explicit user approval.
        :param provider: Provider instance or domain, or ``library`` for a library track.
        :param search_artist: Artist from a prior candidate search, required for provider imports.
        """
        user = get_current_user()
        if user is None:
            raise InsufficientPermissions("A signed-in user is required to import play history")
        if not track_id or (provider == "library" and not track_id.isdecimal()):
            raise InvalidDataError("Track ID must be a library track ID")
        if not math.isfinite(played_at) or played_at <= 0 or played_at > time.time():
            raise InvalidDataError("Play timestamp must be in the past")
        if provider == "library":
            if search_artist is not None:
                raise InvalidDataError("Cached candidate imports require a provider instance")
            track = await self.mass.music.tracks.get_visible_library_item_by_prov_id(
                track_id, "library"
            )
            if track is None:
                raise MediaNotFoundError(f"Track not found in library: {track_id}")
        else:
            if search_artist is None or not search_artist.strip():
                raise InvalidDataError("Provider imports require a prior artist search")
            provider = self.mass.music.resolve_visible_provider(provider, strict=True).instance_id
            results = await self.mass.music.search_provider(
                search_artist.strip(),
                provider,
                [MediaType.TRACK],
                limit=50,
                allowed_provider_instances={provider},
                cache_only=True,
            )
            track = next(
                (
                    candidate
                    for candidate in results.tracks
                    if isinstance(candidate, Track)
                    and candidate.item_id == track_id
                    and any(
                        mapping.provider_instance == provider and mapping.item_id == track_id
                        for mapping in candidate.provider_mappings
                    )
                ),
                None,
            )
            if track is None:
                raise MediaNotFoundError("Track not found in cached provider search results")
        if track.provider == "library":
            provider = "library"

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
                    (history.provider = :provider AND history.item_id = :item_id)
                    OR EXISTS (
                        SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} AS mapping
                        WHERE mapping.item_id = :library_id AND {mapping_join}
                    )
                    OR (
                        history.name = :name
                        AND (
                            history.artists IS NULL OR json_array_length(history.artists) = 0
                            OR EXISTS (
                                SELECT 1 FROM json_each(history.artists) AS imported_credit
                                JOIN json_each(:artists) AS track_credit
                                  ON json_extract(imported_credit.value, '$.name')
                                     = json_extract(track_credit.value, '$.name')
                            )
                        )
                    )
                )
        """
        params = {
            "userid": user.user_id,
            "media_type": MediaType.TRACK.value,
            "timestamp": played_at,
            "item_id": track.item_id,
            "provider": provider,
            "library_id": track.item_id if provider == "library" else None,
            "name": track.name,
            "artists": serialize_to_json(
                [ItemMapping.from_item(artist).to_dict() for artist in track.artists]
            ),
        }
        if dry_run:
            matches = await self.mass.music.database.get_rows_from_query(
                duplicate_query, params, limit=1
            )
            return "possible_duplicate" if matches else "would_import"

        params.update(
            {
                "image": serialize_to_json(track.image.to_dict()) if track.image else None,
                "allow_duplicate": allow_duplicate,
            }
        )
        cursor = await self.mass.music.database.execute(
            f"""
            INSERT INTO {DB_TABLE_PLAY_HISTORY}
                (item_id, provider, media_type, userid, timestamp, user_initiated, name, image, artists)
            SELECT :item_id, :provider, :media_type, :userid, :timestamp, 0, :name, :image, :artists
            WHERE :allow_duplicate OR NOT EXISTS ({duplicate_query})
            """,
            params,
        )
        try:
            inserted = cursor.rowcount == 1
        finally:
            await cursor.close()
        await self.mass.music.database.commit()
        return "imported" if inserted else "possible_duplicate"

    @api_command("statistics/import_unmatched_track_play", required_scope=Scope.LIBRARY_WRITE)
    async def import_unmatched_track_play(
        self,
        name: str,
        artist: str,
        played_at: float,
        dry_run: bool = True,
        allow_duplicate: bool = False,
    ) -> Literal["would_import", "imported", "possible_duplicate"]:
        """
        Preview or import a completed play without a known music-provider item.

        An exact timestamp and matching title and artist, or a matching imported title,
        is reported as a possible duplicate. Other duplicates are not detected. The
        imported item is not playable and is not added to the library.

        :param name: Track title.
        :param artist: Artist credited on the play.
        :param played_at: Play timestamp in Unix seconds.
        :param dry_run: Preview without changing history; defaults to True.
        :param allow_duplicate: Import a possible duplicate after explicit user approval.
        """
        user = get_current_user()
        if user is None:
            raise InsufficientPermissions("A signed-in user is required to import play history")
        name, artist = name.strip(), artist.strip()
        if not name or not artist:
            raise InvalidDataError("A track title and artist are required")
        if not math.isfinite(played_at) or played_at <= 0 or played_at > time.time():
            raise InvalidDataError("Play timestamp must be in the past")

        track_key = json.dumps([name.casefold(), artist.casefold()], ensure_ascii=False)
        item_id = hashlib.sha256(track_key.encode()).hexdigest()
        artist_id = hashlib.sha256(artist.casefold().encode()).hexdigest()
        artist_mapping = ItemMapping(
            item_id=artist_id,
            provider=HISTORY_IMPORT_PROVIDER,
            media_type=MediaType.ARTIST,
            name=artist,
            available=False,
            is_playable=False,
        )
        duplicate_query = f"""
            SELECT 1 FROM {DB_TABLE_PLAY_HISTORY} AS history
            WHERE history.userid = :userid AND history.media_type = :media_type
                AND history.timestamp = :timestamp
                AND (
                    (history.provider = :provider AND history.item_id = :item_id)
                    OR (
                        history.name = :name
                        AND (
                            history.artists IS NULL OR json_array_length(history.artists) = 0
                            OR EXISTS (
                                SELECT 1 FROM json_each(history.artists) AS credit
                                WHERE json_extract(credit.value, '$.name') = :artist
                            )
                        )
                    )
                )
        """
        params = {
            "userid": user.user_id,
            "media_type": MediaType.TRACK.value,
            "timestamp": played_at,
            "provider": HISTORY_IMPORT_PROVIDER,
            "item_id": item_id,
            "name": name,
            "artist": artist,
            "artists": serialize_to_json([artist_mapping.to_dict()]),
        }
        if dry_run:
            matches = await self.mass.music.database.get_rows_from_query(
                duplicate_query, params, limit=1
            )
            return "possible_duplicate" if matches else "would_import"

        cursor = await self.mass.music.database.execute(
            f"""
            INSERT INTO {DB_TABLE_PLAY_HISTORY}
                (item_id, provider, media_type, userid, timestamp, user_initiated, name, artists)
            SELECT :item_id, :provider, :media_type, :userid, :timestamp, 0, :name, :artists
            WHERE :allow_duplicate OR NOT EXISTS ({duplicate_query})
            """,
            {**params, "allow_duplicate": allow_duplicate},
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
