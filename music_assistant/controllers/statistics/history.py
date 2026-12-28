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
from music_assistant.helpers.compare import (
    compare_album_name,
    compare_artist_credit,
    compare_strings,
    compare_version,
)
from music_assistant.helpers.database import query_params
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.helpers.throttle_retry import is_rate_limit_error
from music_assistant.helpers.util import extract_title_artist_credits, parse_title_and_version
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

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
        a source in the default selection failed or was unavailable, or a provider result was
        possibly truncated or lacked full track details. An empty result means no sufficiently
        supported candidate was found. Candidate lists may be incomplete and do not prove
        that no other matches exist. Combined artist credits can match tracks that list
        their artists separately, including a guest named only in the history title. When an
        artist search may have been truncated, unmatched tracks are also searched by artist
        and title.
        Candidates are temporarily cached for import and may need to be searched again.
        By default, at most one visible account per streaming service is searched.

        :param titles: Track titles.
        :param artists: Corresponding credited artists, at most five distinct artists.
        :param albums: Corresponding album titles, or an empty string when unknown.
        :param recording_mbids: Corresponding MusicBrainz recording IDs, or empty strings.
        :param providers: Visible provider instance IDs, or None for the default selection.
        :param search_by_title: Search for one selected track by artist and title.
        """
        artist_names = _validate_history_search_request(
            titles, artists, albums, recording_mbids, search_by_title
        )
        use_default_providers = providers is None
        sources_incomplete = False
        if providers is None:
            providers, sources_incomplete = await self._get_default_history_search_providers()
        if (not providers and not sources_incomplete) or len(set(providers)) != len(providers):
            raise InvalidDataError("Select at least one distinct searchable provider")
        if not use_default_providers:
            for instance_id in providers:
                provider = self.mass.music.resolve_visible_provider(instance_id, strict=True)
                if (
                    not isinstance(provider, MusicProvider)
                    or ProviderFeature.SEARCH not in provider.supported_features
                    or MediaType.TRACK not in provider.supported_media_types
                ):
                    raise InvalidDataError("A selected provider does not support track search")

        failed_providers: set[str] = set()

        async def search_provider(query: str, instance_id: str) -> SearchResults | None:
            if instance_id in failed_providers:
                return None
            try:
                return await self.mass.music.search_provider(
                    query,
                    instance_id,
                    [MediaType.TRACK],
                    limit=50,
                    allowed_provider_instances={instance_id},
                )
            except ResourceTemporarilyUnavailable as err:
                if not use_default_providers or is_rate_limit_error(err):
                    raise
                self.logger.debug("History search stopped using %s: %s", instance_id, err)
                failed_providers.add(instance_id)
                return None

        found: dict[str, list[Track]] = {}
        incomplete: set[str] = set()
        capped_providers: dict[str, list[str]] = {}
        for key, artist in artist_names.items():
            found[key] = []
            capped_providers[key] = []
            search_query = (
                f"{artist} {_history_search_title(titles[0])}" if search_by_title else artist
            )
            for instance_id in providers:
                results = await search_provider(search_query, instance_id)
                if results is None:
                    incomplete.add(key)
                    continue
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
                metadata,
                artist_names,
                found,
                capped_providers,
                [instance_id for instance_id in providers if instance_id not in failed_providers],
                search_provider,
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
                None
                if not candidates and (sources_incomplete or key in incomplete)
                else SearchResults(tracks=candidates)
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

        Missing library artists remain credited but are marked unavailable.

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
        artist_references = [artist for item in result for artist in item.artists]
        for artist in artist_references:
            artist.available = artist.provider in available_providers
        await self._refresh_item_references([*result, *artist_references])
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

        A matching track at the same timestamp or less than one track duration apart is
        reported as a possible duplicate. Without a known duration or matching track IDs
        (including library mappings and shared catalogue IDs across accounts), only exact
        timestamps are checked.
        Nearby plays can be distinct repeats. Imports count the track's known duration as
        listening time, not the actual time heard. If a candidate has no duration, a
        matching library track supplies it when known.
        The import does not update playback progress, library play counts, or last-played
        fields, and does not send play reports to providers.
        A successful import refreshes the user's seasonal wraps on the next request.
        Provider tracks must come from a candidate search by the current user within the
        last hour. If the candidate has expired, been evicted or the server has restarted,
        search again.

        :param track_id: Track ID on the selected provider.
        :param played_at: The play timestamp in Unix seconds.
        :param dry_run: Preview without changing history; defaults to True.
        :param allow_duplicate: Import a possible duplicate after explicit user approval.
        :param provider: Exact provider instance ID, or ``library`` for a library track.
        """
        user = get_current_user()
        if user is None:
            raise InsufficientPermissions("A signed-in user is required to import play history")
        if not track_id or (provider == "library" and not track_id.isdecimal()):
            raise InvalidDataError("Track ID must be a library track ID")
        if not math.isfinite(played_at) or played_at <= 0 or played_at > time.time():
            raise InvalidDataError("Play timestamp must be in the past")
        source_provider = None
        if provider == "library":
            track = await self.mass.music.tracks.get_visible_library_item_by_prov_id(
                track_id, "library"
            )
            if track is None:
                raise MediaNotFoundError(f"Track not found in library: {track_id}")
        else:
            source_provider = self.mass.music.resolve_visible_provider(provider, strict=True)
            provider = source_provider.instance_id
            cache_key = (user.user_id, provider, track_id)
            cached = self._history_candidates.get(cache_key)
            if cached is None or time.monotonic() - cached[0] >= HISTORY_CANDIDATE_CACHE_TTL:
                self._history_candidates.pop(cache_key, None)
                raise ResourceTemporarilyUnavailable(
                    "History candidate is unavailable or expired; search again in a smaller batch"
                )
            track = cached[1]
        track_duration = track.duration
        if track.provider == "library":
            history_provider, duplicate_providers = "library", ["library"]
            library_id: str | None = track.item_id
        else:
            library_track = await self.mass.music.tracks.get_visible_library_item_by_prov_id(
                track.item_id, provider
            )
            library_id = library_track.item_id if library_track is not None else None
            if track_duration <= 0 and library_track is not None:
                track_duration = library_track.duration
            history_provider, duplicate_providers = await self._get_history_import_providers(
                track, provider, source_provider
            )

        duration = track_duration if track_duration > 0 else None
        timestamp_match = (
            "history.timestamp > :earliest AND history.timestamp < :latest"
            if duration
            else "history.timestamp = :timestamp"
        )
        mapping_join = PROVIDER_MAPPING_JOIN.format(
            mapping="mapping",
            media_type="history.media_type",
            item_id="history.item_id",
            provider="history.provider",
        )
        duplicate_query = f"""
            SELECT 1 FROM {DB_TABLE_PLAY_HISTORY} AS history
            WHERE history.userid = :userid AND history.media_type = :media_type
                AND {timestamp_match}
                AND (
                    (history.item_id = :item_id AND history.provider IN :duplicate_providers)
                    OR (history.provider = 'library' AND history.item_id = :library_id)
                    OR EXISTS (
                        SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} AS mapping
                        WHERE mapping.item_id = :library_id AND {mapping_join}
                    )
                    OR (
                        history.timestamp = :timestamp
                        AND history.name = :name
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
            "provider": history_provider,
            "duplicate_providers": duplicate_providers,
            "library_id": library_id,
            "name": track.name,
            "artists": serialize_to_json(
                [ItemMapping.from_item(artist).to_dict() for artist in track.artists]
            ),
        }
        if duration:
            params.update({"earliest": played_at - duration, "latest": played_at + duration})
        duplicate_query, params = query_params(duplicate_query, params)
        if dry_run:
            matches = await self.mass.music.database.get_rows_from_query(
                duplicate_query, params, limit=1
            )
            return "possible_duplicate" if matches else "would_import"

        params.update(
            {
                "image": serialize_to_json(track.image.to_dict()) if track.image else None,
                "duration": duration,
                "allow_duplicate": allow_duplicate,
            }
        )
        # Once the write is queued, finish the commit and cache update even if the caller leaves.
        return await asyncio.shield(
            self.mass.create_task(
                self._write_imported_play(duplicate_query, params, user.user_id),
                task_name="import_track_play",
            )
        )

    async def _get_history_import_providers(
        self, track: Track, instance_id: str, source: ProviderInstanceType | None
    ) -> tuple[str, list[str]]:
        """Return the write provider and all provider keys safe to check for duplicates."""
        if (
            not isinstance(source, MusicProvider)
            or not source.is_streaming_provider
            or not any(
                mapping.provider_instance == instance_id
                and mapping.provider_domain == source.domain
                and mapping.item_id == track.item_id
                and not mapping.is_unique
                for mapping in track.provider_mappings
            )
        ):
            return instance_id, [instance_id]
        configs = await self.mass.config.get_provider_configs(
            provider_type=ProviderType.MUSIC,
            provider_domain=source.domain,
            include_unavailable=True,
        )
        # Config managers may see accounts they cannot use as music sources.
        visible_sources = visible_music_sources(self.mass, get_current_user())
        duplicate_providers = {instance_id, source.domain}
        duplicate_providers.update(
            config.instance_id
            for config in configs
            if visible_sources is None or config.instance_id in visible_sources
        )
        # Keep the same history key as live plays for tracks represented by the domain.
        history_provider = track.provider if track.provider == source.domain else instance_id
        return history_provider, sorted(duplicate_providers)

    async def _write_imported_play(
        self, duplicate_query: str, params: dict[str, Any], user_id: str
    ) -> Literal["imported", "possible_duplicate"]:
        """Commit the import and invalidate the user's wraps when history changes."""
        cursor = await self.mass.music.database.execute(
            f"""
            INSERT INTO {DB_TABLE_PLAY_HISTORY}
                (item_id, provider, media_type, userid, timestamp, user_initiated, name, image,
                 artists, duration)
            SELECT :item_id, :provider, :media_type, :userid, :timestamp, 0, :name, :image,
                   :artists, :duration
            WHERE :allow_duplicate OR NOT EXISTS ({duplicate_query})
            """,
            params,
        )
        try:
            inserted = cursor.rowcount == 1
        finally:
            await cursor.close()
        await self.mass.music.database.commit()
        if inserted:
            await self.mass.statistics.invalidate_seasonal_wrap(user_id)
        return "imported" if inserted else "possible_duplicate"

    async def _get_default_history_search_providers(self) -> tuple[list[str], bool]:
        """Select visible search sources and report whether any may be missing."""
        configs = await self.mass.config.get_provider_configs(
            provider_type=ProviderType.MUSIC, include_unavailable=True
        )
        loaded = {provider.instance_id: provider for provider in self.mass.music.providers}
        providers: list[str] = []
        unavailable: set[str] = set()
        covered_streaming_domains: set[str] = set()
        for instance_id, provider in loaded.items():
            if (
                ProviderFeature.SEARCH not in provider.supported_features
                or MediaType.TRACK not in provider.supported_media_types
            ):
                continue
            if not provider.available:
                unavailable.add(instance_id)
                continue
            if provider.is_streaming_provider:
                if provider.domain in covered_streaming_domains:
                    continue
                covered_streaming_domains.add(provider.domain)
            providers.append(instance_id)
        visible = visible_music_sources(self.mass, get_current_user())
        for config in configs:
            if (
                config.enabled
                and (visible is None or config.instance_id in visible)
                and (config.instance_id not in loaded or config.instance_id in unavailable)
                and config.domain not in covered_streaming_domains
            ):
                self.logger.debug(
                    "History search could not use music source %s", config.instance_id
                )
                return providers, True
        return providers, False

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
        search_provider: Callable[[str, str], Coroutine[Any, Any, SearchResults | None]],
    ) -> dict[tuple[str, str], list[Track]]:
        """Search distinct unmatched artist and title pairs on possibly capped providers."""
        title_names: dict[tuple[str, str], str] = {}
        fallback_keys: set[tuple[str, str]] = set()
        for title, artist, album, mbid in metadata:
            await asyncio.sleep(0)
            artist_key = artist.strip().casefold()
            key = (artist_key, title.strip().casefold())
            title_names.setdefault(key, _history_search_title(title))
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
                    search_provider(
                        f"{artist_names[key[0]]} {title_names[key]}",
                        instance_id,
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
            for (instance_id, key), result in zip(jobs, results, strict=True):
                if result is None:
                    fallback_jobs[instance_id].clear()
                    continue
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


def _validate_history_search_request(
    titles: list[str],
    artists: list[str],
    albums: list[str],
    recording_mbids: list[str],
    search_by_title: bool,
) -> dict[str, str]:
    """Validate the request and return the credited artist names by normalized key."""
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
    return artist_names


def _history_search_title(title: str) -> str:
    """Keep title and version information when removing a guest credit for search."""
    if extract_title_artist_credits(title):
        search_title, version = parse_title_and_version(title, strip_bare_artist_credits=True)
        if search_title:
            return f"{search_title} {version}".rstrip()
    return title.strip()


def _matches_history_candidate(
    track: Track,
    title: str,
    artist: str,
    album: str,
    mbid: str,
    search_by_title: bool,
) -> bool:
    """Return whether a provider track is a supported history candidate."""
    if not track.available or not track.is_playable:
        return False
    title_credits = extract_title_artist_credits(title)
    track_credits = extract_title_artist_credits(track.name)
    title, version = parse_title_and_version(title, strip_bare_artist_credits=True)
    track_title, track_version = parse_title_and_version(
        track.name, track.version, strip_bare_artist_credits=True
    )
    if not compare_strings(title, track_title, strict=True) or not compare_version(
        version, track_version
    ):
        return False
    if track_credits:
        if len(title_credits) != len(track_credits) or not all(
            compare_strings(credit, track_credit)
            for credit, track_credit in zip(title_credits, track_credits, strict=True)
        ):
            return False
    elif not all(_matches_history_artist_credit(track, credit) for credit in title_credits):
        return False
    return (
        _matches_history_artist_credit(track, artist)
        and (not album or (track.album is not None and compare_album_name(album, track.album.name)))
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


def _matches_history_artist_credit(track: Track, name: str) -> bool:
    """Match one exact credit or all names in a credit the provider lists separately."""
    return any(compare_strings(name, artist.name, strict=True) for artist in track.artists) or (
        compare_artist_credit(name, track.artists, allow_primary_only=False)
    )
