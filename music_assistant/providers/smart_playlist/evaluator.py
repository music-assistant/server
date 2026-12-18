"""Rule evaluation for smart playlists."""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import suppress
from itertools import zip_longest
from typing import TYPE_CHECKING, cast

from aiohttp import ClientError
from music_assistant_models.enums import (
    AlbumType,
    MediaType,
    SortField,
)
from music_assistant_models.errors import (
    InvalidProviderURI,
    MusicAssistantError,
)
from music_assistant_models.media_items import (
    BrowseFolder,
    Genre,
    MediaItemType,
    Track,
)
from music_assistant_models.media_items.metadata import MediaItemMetadata

from music_assistant.controllers.music.constants import DYNAMIC_RADIO_BASE_SAMPLE_SIZE
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
)
from music_assistant.helpers.uri import parse_uri
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.smart_playlist.helpers import (
    FETCH_LIMIT,
    LOGIC_AND,
    SmartPlaylistRules,
)

if TYPE_CHECKING:
    from music_assistant.providers.radio_playlist import RadioPlaylistProvider

# barren batches in a row a seed may yield before it counts as exhausted; base tracks are
# sampled at random, so one batch of only already-seen tracks doesn't mean the seed is spent
MAX_UNPRODUCTIVE_SEED_ROUNDS = 1


def _filter_by_explicit(tracks: list[Track], explicit_rule: bool | None) -> list[Track]:
    """
    Filter tracks based on the explicit content rule.

    :param tracks: List of tracks to filter.
    :param explicit_rule: True = only explicit tracks, False = exclude explicit tracks,
                          None = no filter.
    :return: Filtered list of tracks.
    """
    if explicit_rule is True:
        # Only include tracks explicitly marked as explicit
        return [t for t in tracks if t.metadata.explicit is True]
    if explicit_rule is False:
        # Exclude tracks explicitly marked as explicit; pass through unknown
        return [t for t in tracks if t.metadata.explicit is not True]
    return tracks


def _filter_by_duration(
    tracks: list[Track], min_duration: int | None, max_duration: int | None
) -> list[Track]:
    """
    Filter tracks based on duration bounds.

    :param tracks: List of tracks to filter.
    :param min_duration: Minimum duration in seconds (None = no minimum).
    :param max_duration: Maximum duration in seconds (None = no maximum).
    :return: Filtered list of tracks.
    """
    if min_duration is not None:
        tracks = [t for t in tracks if t.duration and t.duration >= min_duration]
    if max_duration is not None:
        tracks = [t for t in tracks if t.duration and t.duration <= max_duration]
    return tracks


def _filter_by_last_played(tracks: list[Track], value: int | None, unit: str | None) -> list[Track]:
    """
    Filter tracks not played within a specified time period.

    :param tracks: List of tracks to filter.
    :param value: Time value (None = no filter).
    :param unit: Time unit: "hours", "days", "weeks", "months" (None = no filter).
    :return: Filtered list of tracks not played in the specified period (includes never-played).
    """
    if value is None or unit is None:
        return tracks

    # Convert to seconds based on unit
    seconds_per_unit = {"hours": 3600, "days": 86400, "weeks": 604800, "months": 2592000}
    seconds = value * seconds_per_unit.get(unit, 86400)  # Default to days if unknown

    threshold_timestamp = int(time.time()) - seconds
    return [t for t in tracks if not t.last_played or t.last_played < threshold_timestamp]


class SmartPlaylistEvaluator(PluginProvider):
    """Evaluate smart playlist rules."""

    async def _evaluate_rules(
        self,
        rules: SmartPlaylistRules,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """Evaluate the rules and return a list of matching Track objects."""
        seed_uris = rules.all_seed_uris()
        if seed_uris:
            # Seed mode: a similar-tracks pool derived from the seeds is the exclusive source.
            # artist_ids, album_ids and folder_paths are ignored per design.
            tracks = await self._tracks_from_seeds(
                seed_uris, target_size=rules.limit, is_dynamic=rules.is_dynamic
            )
            tracks = await self._apply_seed_post_filters(tracks, rules)
        else:
            if rules.logic == LOGIC_AND:
                tracks = await self._evaluate_and(rules, user_provider_filter)
            else:
                tracks = await self._evaluate_or(rules, user_provider_filter)

            if rules.min_popularity is not None:
                tracks = [
                    t
                    for t in tracks
                    if t.metadata
                    and t.metadata.popularity is not None
                    and t.metadata.popularity >= rules.min_popularity
                ]

            # Explicit filter is now handled at SQL level via _get_library_tracks()

            if rules.year_from is not None or rules.year_to is not None:
                tracks = [
                    t
                    for t in tracks
                    if t.album is None
                    or t.album.year is None
                    or (
                        (rules.year_from is None or t.album.year >= rules.year_from)
                        and (rules.year_to is None or t.album.year <= rules.year_to)
                    )
                ]

            if rules.album_types:
                allowed_album_ids = await self._get_album_ids_for_types(rules.album_types)
                tracks = self._filter_by_album_ids(tracks, allowed_album_ids)

            # Apply duration and last_played filters
            tracks = _filter_by_duration(tracks, rules.min_duration, rules.max_duration)
            tracks = _filter_by_last_played(
                tracks, rules.last_played_before_value, rules.last_played_before_unit
            )

        # Apply exclusions regardless of source mode. Recency (don't repeat recently-played) is
        # no longer handled here: the player queue owns it globally for dynamic playlists.
        excluded_genre_names, excl_album_type_ids = await asyncio.gather(
            self._resolve_excluded_genre_names(rules),
            self._get_album_ids_for_types(rules.excluded_album_types)
            if rules.excluded_album_types
            else asyncio.sleep(0),
        )
        tracks = self._apply_exclusions(
            tracks, rules, excluded_genre_names, excl_album_type_ids or None
        )
        if rules.excluded_genre_ids:
            in_excluded_genre = await self.mass.music.genres.tracks_in_genres(
                rules.excluded_genre_ids, tracks
            )
            tracks = [t for t in tracks if (t.provider, t.item_id) not in in_excluded_genre]
        if rules.exclude_favorites:
            tracks = await with_user_favorites(self.mass, get_current_user(), tracks)
            tracks = [track for track in tracks if track.favorite is not True]
        tracks = self._deduplicate_tracks(tracks)
        random.shuffle(tracks)
        return tracks[: rules.limit]

    async def _apply_seed_post_filters(
        self,
        tracks: list[Track],
        rules: SmartPlaylistRules,
    ) -> list[Track]:
        """Apply post-filters (popularity, favorites, genre, year) to a seed-derived track list."""
        has_genre_filter = bool(rules.genre_ids)

        if rules.min_popularity is not None:
            tracks = [
                t
                for t in tracks
                if t.metadata
                and t.metadata.popularity is not None
                and t.metadata.popularity >= rules.min_popularity
            ]
        if rules.favorites_only:
            tracks = [t for t in tracks if t.favorite]

        # Apply explicit filter in seed/discover mode post-filtering
        tracks = _filter_by_explicit(tracks, rules.explicit)

        if has_genre_filter:
            await self._enrich_tracks_with_db_genres(tracks)

        if has_genre_filter and rules.logic == LOGIC_AND:
            # Genre filter: resolve names and match against track genre metadata.
            # Note: Library tracks have been enriched with DB genres above.
            # Non-library streaming tracks may still lack genre metadata and will be kept
            # (don't exclude for missing data).
            genre_id_to_name = dict(rules.genre_names)
            for genre_id in rules.genre_ids:
                if genre_id not in genre_id_to_name:
                    with suppress(Exception):
                        genre = await self.mass.music.genres.get_library_item(genre_id)
                        genre_id_to_name[genre_id] = genre.name
            allowed_genre_names = {v.lower() for v in genre_id_to_name.values()}
            if allowed_genre_names:
                tracks = [
                    t
                    for t in tracks
                    if not t.metadata
                    or not t.metadata.genres
                    or any(g.lower() in allowed_genre_names for g in t.metadata.genres)
                ]
        if rules.year_from is not None or rules.year_to is not None:
            tracks = [
                t
                for t in tracks
                if t.album is None
                or t.album.year is None
                or (
                    (rules.year_from is None or t.album.year >= rules.year_from)
                    and (rules.year_to is None or t.album.year <= rules.year_to)
                )
            ]
        if rules.album_types:
            allowed_album_ids = await self._get_album_ids_for_types(rules.album_types)
            tracks = self._filter_by_album_ids(tracks, allowed_album_ids)

        # Apply duration and last_played filters in seed mode
        tracks = _filter_by_duration(tracks, rules.min_duration, rules.max_duration)
        return _filter_by_last_played(
            tracks, rules.last_played_before_value, rules.last_played_before_unit
        )

    def _apply_exclusions(
        self,
        tracks: list[Track],
        rules: SmartPlaylistRules,
        excluded_genre_names: set[str] | None = None,
        excl_album_type_ids: set[int] | None = None,
    ) -> list[Track]:
        """Filter out tracks whose artist, album, URI, genre or album type is in the exclusion lists."""
        if (
            not rules.excluded_artist_ids
            and not rules.excluded_album_ids
            and not rules.excluded_track_uris
            and not excluded_genre_names
            and not excl_album_type_ids
        ):
            return tracks
        excl_artists = set(rules.excluded_artist_ids)
        excl_albums = set(rules.excluded_album_ids)
        excl_uris = set(rules.excluded_track_uris)
        result = []
        for track in tracks:
            if track.uri and track.uri in excl_uris:
                continue
            if (
                excl_artists
                and {
                    int(a.item_id) for a in track.artists if a.item_id and str(a.item_id).isdigit()
                }
                & excl_artists
            ):
                continue
            if (
                excl_albums
                and track.album
                and track.album.item_id
                and str(track.album.item_id).isdigit()
                and int(track.album.item_id) in excl_albums
            ):
                continue
            if (
                excluded_genre_names
                and track.metadata
                and track.metadata.genres
                and any(g.lower() in excluded_genre_names for g in track.metadata.genres)
            ):
                continue
            if (
                excl_album_type_ids
                and track.album is not None
                and track.album.item_id
                and str(track.album.item_id).isdigit()
                and int(track.album.item_id) in excl_album_type_ids
            ):
                continue
            result.append(track)
        return result

    def _filter_by_album_ids(self, tracks: list[Track], allowed_album_ids: set[int]) -> list[Track]:
        """Keep only tracks whose album ID is in the allowed set; pass through tracks with no resolvable album ID."""
        return [
            t
            for t in tracks
            if t.album is None
            or not (t.album.item_id and str(t.album.item_id).isdigit())
            or int(t.album.item_id) in allowed_album_ids
        ]

    async def _get_album_ids_for_types(self, album_types: list[str]) -> set[int]:
        """Return library album IDs matching the given album type values."""
        album_type_enums = [AlbumType(t) for t in album_types]
        album_ids: set[int] = set()
        offset = 0
        chunk = 500
        while True:
            page = await self.mass.music.albums.library_items(
                album_types=album_type_enums,
                limit=chunk,
                offset=offset,
                summary=False,
            )
            for a in page:
                if a.item_id and str(a.item_id).isdigit():
                    album_ids.add(int(a.item_id))
            if len(page) < chunk:
                break
            offset += chunk
        return album_ids

    def _deduplicate_tracks(self, tracks: list[Track]) -> list[Track]:
        """Remove duplicates and skip unavailable tracks while keeping order stable."""
        seen: set[Track] = set()
        result: list[Track] = []
        for track in tracks:
            if not track.available:
                continue
            if track in seen:
                continue
            seen.add(track)
            result.append(track)
        return result

    async def _resolve_excluded_genre_names(self, rules: SmartPlaylistRules) -> set[str]:
        """Resolve excluded_genre_ids to a lowercase name set for matching."""
        if not rules.excluded_genre_ids:
            return set()
        genre_id_to_name = dict(rules.excluded_genre_names)
        for genre_id in rules.excluded_genre_ids:
            if genre_id not in genre_id_to_name:
                with suppress(Exception):
                    genre = await self.mass.music.genres.get_library_item(genre_id)
                    genre_id_to_name[genre_id] = genre.name
        return {v.lower() for v in genre_id_to_name.values() if v}

    async def _build_track_id_map(
        self,
        tracks: list[Track],
        skip_tracks_with_genres: bool = False,
    ) -> dict[int, list[Track]]:
        """
        Build mapping of library track ID to track objects, resolving provider tracks to library.

        :param tracks: Tracks to process
        :param skip_tracks_with_genres: Skip tracks that already have genre metadata
        :return: Mapping of library track ID to list of track objects
        """
        track_id_to_tracks: dict[int, list[Track]] = {}
        provider_track_tasks: list[tuple[Track, str, str]] = []

        for track in tracks:
            if skip_tracks_with_genres and track.metadata and track.metadata.genres:
                continue

            if track.provider == "library" and str(track.item_id).isdigit():
                track_id = int(track.item_id)
                if track_id not in track_id_to_tracks:
                    track_id_to_tracks[track_id] = []
                track_id_to_tracks[track_id].append(track)
            elif track.provider_mappings:
                for mapping in track.provider_mappings:
                    provider_track_tasks.append(
                        (
                            track,
                            mapping.item_id,
                            mapping.provider_instance or mapping.provider_domain,
                        )
                    )
                    break

        # Resolve all provider tracks to library tracks in parallel
        if provider_track_tasks:
            library_tracks = await asyncio.gather(
                *(
                    self.mass.music.tracks.get_library_item_by_prov_id(
                        item_id=item_id,
                        provider_instance_id_or_domain=provider_instance_or_domain,
                    )
                    for _, item_id, provider_instance_or_domain in provider_track_tasks
                )
            )

            for (track, _, _), library_track in zip(
                provider_track_tasks, library_tracks, strict=True
            ):
                if library_track:
                    track_id = int(library_track.item_id)
                    if track_id not in track_id_to_tracks:
                        track_id_to_tracks[track_id] = []
                    track_id_to_tracks[track_id].append(track)

        return track_id_to_tracks

    async def _enrich_tracks_with_db_genres(self, tracks: list[Track]) -> None:
        """
        Enrich library tracks with genre data from the database.

        For tracks missing genre metadata, retrieves genre associations from the database
        and populates track.metadata.genres.
        """
        if not tracks:
            return

        track_id_to_tracks = await self._build_track_id_map(tracks, skip_tracks_with_genres=True)
        if not track_id_to_tracks:
            return

        # Fetch genres for the track IDs in parallel, up to the cap at a time, as the
        # tracks of a folder rule are not capped before this
        track_ids = list(track_id_to_tracks.keys())
        genre_results: list[list[Genre]] = []
        for start in range(0, len(track_ids), FETCH_LIMIT):
            genre_results += await asyncio.gather(
                *(
                    self.mass.music.genres.get_genres_for_media_item(MediaType.TRACK, track_id)
                    for track_id in track_ids[start : start + FETCH_LIMIT]
                )
            )

        # Apply genres to tracks
        for track_id, genres in zip(track_ids, genre_results, strict=True):
            tracks_list = track_id_to_tracks[track_id]
            if not genres:
                continue
            for track in tracks_list:
                if not track.metadata:
                    track.metadata = MediaItemMetadata()
                if not track.metadata.genres:
                    track.metadata.genres = set()
                for genre in genres:
                    track.metadata.genres.add(genre.name)

    async def _filter_tracks_with_all_genres(
        self, tracks: list[Track], required_genre_ids: list[int]
    ) -> list[Track]:
        """Filter tracks to only those that have ALL required genre IDs in the database."""
        if not tracks or not required_genre_ids:
            return tracks

        required_ids = set(required_genre_ids)

        track_id_to_tracks = await self._build_track_id_map(tracks)
        if not track_id_to_tracks:
            return []

        # Fetch genres for all track IDs in parallel
        # With typical limits (20-50 tracks), this results in 100-250 parallel DB calls
        # which is acceptable. Only at very high limits would we approach the 2000 max.
        track_ids = list(track_id_to_tracks.keys())
        genre_results = await asyncio.gather(
            *(
                self.mass.music.genres.get_genres_for_media_item(MediaType.TRACK, track_id)
                for track_id in track_ids
            )
        )

        # Build set of track IDs that have all required genres
        matching_track_ids: set[int] = set()
        for track_id, genres in zip(track_ids, genre_results, strict=True):
            track_genre_ids = {
                int(g.item_id) for g in genres if g.item_id and str(g.item_id).isdigit()
            }
            if required_ids.issubset(track_genre_ids):
                matching_track_ids.add(track_id)

        # Return tracks that match, preserving original order
        result: list[Track] = []
        for track_id in track_ids:
            if track_id in matching_track_ids:
                result.extend(track_id_to_tracks[track_id])

        return result

    async def _evaluate_and(
        self,
        rules: SmartPlaylistRules,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """Evaluate rules with AND logic: track must match ALL active filters."""
        has_genre = bool(rules.genre_ids)
        has_artist = bool(rules.artist_ids)
        has_album = bool(rules.album_ids)
        has_folder = bool(rules.folder_paths)

        no_structural_filter = not has_genre and not has_artist and not has_album and not has_folder

        if no_structural_filter and not rules.favorites_only:
            return await self._get_library_tracks(
                favorite=None,
                genre_ids=None,
                explicit=rules.explicit,
                limit=min(rules.limit * 3, 2000),
                user_provider_filter=user_provider_filter,
            )

        if has_folder:
            base_tracks = await self._folder_tracks(
                rules.folder_paths, rules.explicit, user_provider_filter
            )
        else:
            favorite = True if rules.favorites_only else None
            genre_ids = rules.genre_ids if has_genre else None
            base_tracks = await self._get_library_tracks(
                favorite=favorite,
                genre_ids=genre_ids,
                explicit=rules.explicit,
                limit=min(rules.limit * 5, 2000),
                user_provider_filter=user_provider_filter,
            )

        # the library query applies it already, the browsed folder tracks still need it
        if rules.favorites_only:
            base_tracks = [t for t in base_tracks if t.favorite]

        if has_artist:
            artist_id_set = set(rules.artist_ids)
            base_tracks = [
                t
                for t in base_tracks
                if {int(a.item_id) for a in t.artists if a.item_id and str(a.item_id).isdigit()}
                & artist_id_set
            ]
        if has_album:
            album_id_set = set(rules.album_ids)
            base_tracks = [
                t
                for t in base_tracks
                if t.album
                and t.album.item_id
                and str(t.album.item_id).isdigit()
                and int(t.album.item_id) in album_id_set
            ]

        # When multiple genres are specified with AND logic, filter to tracks that have ALL genres
        if has_genre and (has_folder or len(rules.genre_ids) > 1):
            # the genres are looked up per track and a folder can hold more tracks than the cap,
            # so they are checked a random batch at a time until enough of them match
            random.shuffle(base_tracks)
            matching: list[Track] = []
            for start in range(0, len(base_tracks), FETCH_LIMIT):
                batch = base_tracks[start : start + FETCH_LIMIT]
                matching += await self._filter_tracks_with_all_genres(batch, rules.genre_ids)
                if len(matching) >= min(rules.limit * 5, FETCH_LIMIT):
                    break
            base_tracks = matching

        return base_tracks

    async def _evaluate_or(
        self,
        rules: SmartPlaylistRules,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """Evaluate rules with OR logic: track must match ANY active filter."""
        track_sets: dict[str, Track] = {}
        fetch_limit = min(rules.limit * 5, FETCH_LIMIT)

        if rules.favorites_only:
            for track in await self._get_library_tracks(
                favorite=True,
                explicit=rules.explicit,
                limit=fetch_limit,
                user_provider_filter=user_provider_filter,
            ):
                if track.uri:
                    track_sets[track.uri] = track

        if rules.genre_ids:
            for track in await self._get_library_tracks(
                genre_ids=rules.genre_ids,
                explicit=rules.explicit,
                limit=fetch_limit,
                user_provider_filter=user_provider_filter,
            ):
                if track.uri:
                    track_sets[track.uri] = track

        if rules.folder_paths:
            for track in await self._folder_tracks(
                rules.folder_paths, rules.explicit, user_provider_filter
            ):
                if track.uri:
                    track_sets[track.uri] = track

        if rules.artist_ids or rules.album_ids:
            all_tracks = await self._get_library_tracks(
                explicit=rules.explicit,
                limit=min(fetch_limit * 2, FETCH_LIMIT),
                user_provider_filter=user_provider_filter,
            )
            if rules.artist_ids:
                artist_id_set = set(rules.artist_ids)
                for track in all_tracks:
                    if {
                        int(a.item_id)
                        for a in track.artists
                        if a.item_id and str(a.item_id).isdigit()
                    } & artist_id_set and track.uri:
                        track_sets[track.uri] = track
            if rules.album_ids:
                album_id_set = set(rules.album_ids)
                for track in all_tracks:
                    if (
                        track.album
                        and track.album.item_id
                        and str(track.album.item_id).isdigit()
                        and int(track.album.item_id) in album_id_set
                        and track.uri
                    ):
                        track_sets[track.uri] = track

        no_filters = (
            not rules.favorites_only
            and not rules.genre_ids
            and not rules.artist_ids
            and not rules.album_ids
            and not rules.folder_paths
        )
        if no_filters:
            for track in await self._get_library_tracks(
                explicit=rules.explicit,
                limit=fetch_limit,
                user_provider_filter=user_provider_filter,
            ):
                if track.uri:
                    track_sets[track.uri] = track

        return list(track_sets.values())

    async def _get_library_tracks(
        self,
        favorite: bool | None = None,
        genre_ids: list[int] | None = None,
        explicit: bool | None = None,
        limit: int = 500,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """Fetch library tracks with optional filters."""
        return await self.mass.music.tracks.library_items(
            favorite=favorite,
            genre=genre_ids,
            explicit=explicit,
            limit=limit,
            sort_field=SortField.RANDOM,
            provider=user_provider_filter,
            summary=False,
        )

    async def _folder_tracks(
        self,
        folder_paths: list[str],
        explicit: bool | None = None,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """
        Return the library tracks found by browsing the given folders recursively.

        :param folder_paths: The browse paths of the folders.
        :param explicit: True for explicit tracks only, False to leave them out, None for all.
        :param user_provider_filter: The music sources the tracks are limited to.
        """
        # a background refresh has no user for browse to check, only the user's sources
        pending = [
            path
            for path in folder_paths
            if user_provider_filter is None or path.partition("://")[0] in user_provider_filter
        ]
        tracks: dict[str, Track] = {}
        # browse each folder only once, in case a rule holds a folder and also one of its subfolders
        browsed: set[str] = set()
        while pending:
            path = pending.pop()
            if path in browsed:
                continue
            browsed.add(path)
            try:
                # browse pages its listing, the whole folder is needed
                items = await self.mass.music.browse(path, limit=0)
            except (MusicAssistantError, OSError) as err:
                # e.g. a folder on a source hidden from the user, or one deleted or renamed
                self.logger.debug("Skipping folder %s: %s", path, err)
                continue
            for item in items:
                if isinstance(item, BrowseFolder):
                    if item.path and item.name != "..":
                        pending.append(item.path)
                elif isinstance(item, Track) and item.provider == "library" and item.uri:
                    tracks[item.uri] = item
        return _filter_by_explicit(list(tracks.values()), explicit)

    async def _tracks_from_seeds(
        self, seed_uris: list[str], target_size: int, is_dynamic: bool
    ) -> list[Track]:
        """Build a pool of each seed's own tracks plus tracks similar to them."""
        seeds: list[MediaItemType] = []
        for uri in seed_uris:
            try:
                media_type, provider, item_id = await parse_uri(uri)
            except InvalidProviderURI:
                self.logger.warning("Cannot parse seed URI: %s", uri)
                continue
            try:
                ctrl = self.mass.music.get_controller(media_type)
            except NotImplementedError as exc:
                self.logger.warning("Could not resolve seed %s: %s", uri, exc)
                continue
            try:
                seeds.append(await ctrl.get(item_id, provider))
            except (MusicAssistantError, OSError, ClientError) as exc:
                self.logger.warning("Could not resolve seed %s: %s", uri, exc)
        if not seeds:
            return []

        radio_prov = self.mass.get_provider("radio_playlist")
        if radio_prov is None:
            return []
        radio_provider = cast("RadioPlaylistProvider", radio_prov)

        pool_cap = target_size * 3
        # dynamic playlists deliberately keep a tight single-batch budget; static (one-shot)
        # generation accumulates up to the full pool cap so post-filters keep headroom
        per_seed_budget = target_size if is_dynamic else pool_cap
        per_seed_target = -(-per_seed_budget // len(seeds))  # ceil
        # a productive batch adds at least its freshly sampled base tracks, so bounding rounds
        # by that minimum yield lets the no-new-tracks break do the real termination
        max_rounds = -(-per_seed_target // DYNAMIC_RADIO_BASE_SAMPLE_SIZE) + 2

        per_seed_pools = await asyncio.gather(
            *(
                self._seed_dynamic_pool(
                    radio_provider, seed, target_size, per_seed_target, max_rounds
                )
                for seed in seeds
            )
        )

        # round-robin each seed's own pool so seeds contribute evenly; `seen` dedupes across them
        seen: set[Track] = set()
        deduped_pools: list[list[Track]] = []
        for seed_pool in per_seed_pools:
            deduped: list[Track] = []
            for track in seed_pool:
                if track not in seen:
                    seen.add(track)
                    deduped.append(track)
            deduped_pools.append(deduped)
        pool: list[Track] = []
        for round_tracks in zip_longest(*deduped_pools):
            pool.extend(track for track in round_tracks if track is not None)
        return pool[:pool_cap]

    async def _seed_dynamic_pool(
        self,
        provider: RadioPlaylistProvider,
        seed: MediaItemType,
        target_size: int,
        per_seed_target: int,
        max_rounds: int,
    ) -> list[Track]:
        """Accumulate one seed's endless-mix batches until it reaches its share of the pool."""
        seen: set[Track] = set()
        pool: list[Track] = []
        unproductive_rounds = 0
        # a single batch holds at most 5 base tracks plus what those 5 seeds' similar lists offer,
        # so a larger static target needs several batches; each batch re-samples base tracks so
        # the endless-mix base/similar ratio holds at any scale
        for _ in range(max_rounds):
            try:
                batch = await provider.get_dynamic_tracks(
                    [seed], include_base_tracks=True, target_size=target_size
                )
            except MusicAssistantError:
                break
            added = False
            for track in batch:
                if track not in seen:
                    seen.add(track)
                    pool.append(track)
                    added = True
            if len(pool) >= per_seed_target:
                break
            unproductive_rounds = 0 if added else unproductive_rounds + 1
            if unproductive_rounds > MAX_UNPRODUCTIVE_SEED_ROUNDS:
                break
        return pool
