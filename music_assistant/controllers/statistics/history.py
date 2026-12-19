"""Completed-play history and recency membership queries."""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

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
    PLAY_HISTORY_EVENT_TYPES,
    PROVIDER_MAPPING_JOIN,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.compare import compare_strings
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

MAX_CONCURRENT_HISTORY_FALLBACK_PROVIDERS = 3
MIN_POSSIBLY_CAPPED_HISTORY_RESULTS = 20
HISTORY_CANDIDATE_CACHE_TTL = 3600
MAX_HISTORY_CANDIDATES = 10_000


class HistoryMixin(_StatisticsBase):
    """Completed-play history and recency membership queries."""

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the temporary history candidate cache."""
        super().__init__(mass)
        self._history_candidates: OrderedDict[tuple[str, str, str], tuple[float, Track]] = (
            OrderedDict()
        )

    @api_command("statistics/search_history_candidates", required_scope=Scope.LIBRARY_READ)
    async def search_history_candidates(
        self,
        titles: list[str],
        artists: list[str],
        albums: list[str],
        recording_mbids: list[str],
        providers: list[str] | None = None,
        search_by_title: bool = False,
    ) -> list[SearchResults | None]:
        """
        Find provider candidates for historical tracks using bounded provider searches.

        The result corresponds to the input order. None means no candidate was found and
        a provider result may have been truncated or lacks full track details. An empty
        result means no sufficiently supported candidate was found. Candidate lists may
        be incomplete and do not prove that no other matches exist. When an artist search
        may have been truncated, unmatched tracks are also searched by artist and title.
        Candidates are temporarily cached for import and may need to be searched again.

        :param titles: Track titles.
        :param artists: Corresponding credited artists, at most five distinct artists.
        :param albums: Corresponding album titles, or an empty string when unknown.
        :param recording_mbids: Corresponding MusicBrainz recording IDs, or empty strings.
        :param providers: Visible provider instance IDs, or None for all searchable music sources.
        :param search_by_title: Search for one selected track by artist and title.
        """
        if not 1 <= len(titles) <= 200:
            raise InvalidDataError("Provide between 1 and 200 tracks")
        if search_by_title and len(titles) != 1:
            raise InvalidDataError("A title search requires exactly one selected track")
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
        capped_providers: dict[str, list[str]] = {}
        for key, artist in artist_names.items():
            found[key] = []
            capped_providers[key] = []
            search_query = f"{artist} {titles[0].strip()}" if search_by_title else artist
            for instance_id in providers:
                results = await self.mass.music.search_provider(
                    search_query,
                    instance_id,
                    [MediaType.TRACK],
                    limit=50,
                    allowed_provider_instances={instance_id},
                )
                if len(results.tracks) >= MIN_POSSIBLY_CAPPED_HISTORY_RESULTS:
                    capped_providers[key].append(instance_id)
                    incomplete.add(key)
                elif any(not isinstance(item, Track) for item in results.tracks):
                    incomplete.add(key)
                found[key].extend(item for item in results.tracks if isinstance(item, Track))

        metadata = list(zip(titles, artists, albums, recording_mbids, strict=True))
        fallback_tracks = (
            {}
            if search_by_title
            else await self._search_history_fallbacks(
                metadata, artist_names, found, capped_providers, providers
            )
        )

        matched: list[SearchResults | None] = []
        for title, artist, album, mbid in metadata:
            await asyncio.sleep(0)
            key = artist.strip().casefold()
            fallback_key = (key, title.strip().casefold())
            candidates = [
                track
                for track in found[key]
                if _matches_history_candidate(track, title, artist, album, mbid, search_by_title)
            ]
            if not candidates:
                candidates = [
                    track
                    for track in fallback_tracks.get(fallback_key, [])
                    if _matches_history_candidate(track, title, artist, album, mbid, True)
                ]
            matched.append(
                None if not candidates and key in incomplete else SearchResults(tracks=candidates)
            )
        if user := get_current_user():
            await self._cache_history_candidates(user.user_id, matched, set(providers))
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
        :param media_types: Media types to include, defaulting to playable types.
        :param played_after_timestamp: Optional earliest timestamp, in Unix seconds.
        :param offset: Number of matching items to skip.
        """
        user = get_current_user()
        if not user:
            return []
        if media_types is None:
            media_types = [MediaType(media_type) for media_type in PLAY_HISTORY_EVENT_TYPES]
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
        await self._refresh_item_references(list(result))
        return result

    @api_command("statistics/import_track_play", required_scope=Scope.LIBRARY_WRITE)
    async def import_track_play(
        self,
        track_id: str,
        played_at: float,
        dry_run: bool = True,
        allow_duplicate: bool = False,
        provider: str = "library",
    ) -> Literal["would_import", "imported", "possible_duplicate"]:
        """
        Preview or import one completed play of a library or provider track.

        An exact timestamp and library track match, including provider mappings, is reported
        as a possible duplicate. Plays with the same title, artist and timestamp are also
        reported. Different timestamps can still represent the same play, and distinct plays
        can have the same timestamp.
        The import does not update playback progress, library play counts, or last-played
        fields, and does not send play reports to providers.
        Provider tracks must come from a candidate search by the current user within the
        last hour. If the candidate has expired, been evicted or the server has restarted,
        search again.

        :param track_id: Track ID on the selected provider.
        :param played_at: The play timestamp in Unix seconds.
        :param dry_run: Preview without changing history; defaults to True.
        :param allow_duplicate: Import a possible duplicate after explicit user approval.
        :param provider: Provider instance or domain, or ``library`` for a library track.
        """
        user = get_current_user()
        if user is None:
            raise InsufficientPermissions("A signed-in user is required to import play history")
        if not track_id or (provider == "library" and not track_id.isdecimal()):
            raise InvalidDataError("Track ID must be a library track ID")
        if not math.isfinite(played_at) or played_at <= 0 or played_at > time.time():
            raise InvalidDataError("Play timestamp must be in the past")
        if provider == "library":
            track = await self.mass.music.tracks.get_visible_library_item_by_prov_id(
                track_id, "library"
            )
            if track is None:
                raise MediaNotFoundError(f"Track not found in library: {track_id}")
        else:
            provider = self.mass.music.resolve_visible_provider(provider, strict=True).instance_id
            cache_key = (user.user_id, provider, track_id)
            cached = self._history_candidates.get(cache_key)
            if cached is None or time.monotonic() - cached[0] >= HISTORY_CANDIDATE_CACHE_TTL:
                self._history_candidates.pop(cache_key, None)
                raise ResourceTemporarilyUnavailable(
                    "History candidate is unavailable or expired; search again in a smaller batch"
                )
            track = cached[1]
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

    async def _cache_history_candidates(
        self, user_id: str, results: list[SearchResults | None], providers: set[str]
    ) -> None:
        """Retain matched provider candidates for subsequent imports."""
        candidates: dict[tuple[str, str, str], Track] = {}
        for result in results:
            await asyncio.sleep(0)
            if result is None:
                continue
            for track in result.tracks:
                if not isinstance(track, Track):
                    continue
                for mapping in track.provider_mappings:
                    if mapping.provider_instance in providers and mapping.item_id == track.item_id:
                        candidates[(user_id, mapping.provider_instance, mapping.item_id)] = track
        now = time.monotonic()
        while self._history_candidates:
            oldest = next(iter(self._history_candidates.values()))
            if now - oldest[0] < HISTORY_CANDIDATE_CACHE_TTL:
                break
            self._history_candidates.popitem(last=False)
        for cache_key, track in candidates.items():
            self._history_candidates[cache_key] = (now, track)
            self._history_candidates.move_to_end(cache_key)
        while len(self._history_candidates) > MAX_HISTORY_CANDIDATES:
            self._history_candidates.popitem(last=False)

    async def _search_history_fallbacks(
        self,
        metadata: list[tuple[str, str, str, str]],
        artist_names: dict[str, str],
        found: dict[str, list[Track]],
        capped_providers: dict[str, list[str]],
        providers: list[str],
    ) -> dict[tuple[str, str], list[Track]]:
        """Search distinct unmatched artist and title pairs on possibly capped providers."""
        title_names: dict[tuple[str, str], str] = {}
        fallback_keys: set[tuple[str, str]] = set()
        for title, artist, album, mbid in metadata:
            await asyncio.sleep(0)
            artist_key = artist.strip().casefold()
            key = (artist_key, title.strip().casefold())
            title_names.setdefault(key, title.strip())
            if capped_providers[artist_key] and not any(
                _matches_history_candidate(track, title, artist, album, mbid, False)
                for track in found[artist_key]
            ):
                fallback_keys.add(key)

        fallback_tracks: dict[tuple[str, str], list[Track]] = {key: [] for key in fallback_keys}
        fallback_jobs: dict[str, deque[tuple[str, str]]] = {
            instance_id: deque(
                key
                for key in title_names
                if key in fallback_keys and instance_id in capped_providers[key[0]]
            )
            for instance_id in providers
        }
        while active := [instance_id for instance_id, jobs in fallback_jobs.items() if jobs][
            :MAX_CONCURRENT_HISTORY_FALLBACK_PROVIDERS
        ]:
            jobs = [(instance_id, fallback_jobs[instance_id].popleft()) for instance_id in active]
            tasks = [
                asyncio.create_task(
                    self.mass.music.search_provider(
                        f"{artist_names[key[0]]} {title_names[key]}",
                        instance_id,
                        [MediaType.TRACK],
                        limit=50,
                        allowed_provider_instances={instance_id},
                    )
                )
                for instance_id, key in jobs
            ]
            try:
                results = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for (_, key), result in zip(jobs, results, strict=True):
                fallback_tracks[key].extend(
                    track for track in result.tracks if isinstance(track, Track)
                )
        return fallback_tracks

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


def _matches_history_candidate(
    track: Track,
    title: str,
    artist: str,
    album: str,
    mbid: str,
    search_by_title: bool,
) -> bool:
    """Return whether a provider track is a supported history candidate."""
    return (
        track.available
        and track.is_playable
        and not track.version
        and compare_strings(title, track.name, strict=True)
        and any(compare_strings(artist, credit.name, strict=True) for credit in track.artists)
        and (
            not album
            or (track.album is not None and compare_strings(album, track.album.name, strict=True))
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
            search_by_title
            or bool(album)
            or (
                bool(mbid)
                and any(
                    kind == ExternalID.MB_RECORDING and value.casefold() == mbid.casefold()
                    for kind, value in track.external_ids
                )
            )
        )
    )
