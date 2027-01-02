"""Selected source evaluation for smart playlists."""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import replace

from music_assistant_models.enums import (
    AlbumType,
    MediaType,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Album,
    BrowseFolder,
    Playlist,
    Track,
)

from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
)
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.helpers.uri import create_uri, parse_uri
from music_assistant.models.music_provider import PROVIDER_FETCH_ERRORS
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.smart_playlist.folder_sources import ordered_folder_groups
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from music_assistant.providers.smart_playlist.source_filters import SourceFilters

CACHE_CATEGORY_SOURCE_TRACK = 2
SOURCE_FETCH_ERRORS: tuple[type[Exception], ...] = (
    *PROVIDER_FETCH_ERRORS,
    ConnectionError,
    InsufficientPermissions,
    UnsupportedFeaturedException,
)
# the smart playlists whose tracks the current evaluation is building, to detect source cycles
evaluating_playlists: ContextVar[tuple[str, ...]] = ContextVar(
    "smart_playlist_evaluating", default=()
)


class _DynamicSourceError(InvalidDataError):
    """A dynamic playlist cannot be used with ordered source playback."""


class SmartPlaylistCycleError(InvalidDataError):
    """Smart playlist sources contain a cycle."""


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


class SourceEvaluator(PluginProvider):
    """Evaluate selected sources and their filters."""

    async def _evaluate_sources(
        self, rules: SmartPlaylistRules, user_provider_filter: list[str] | None
    ) -> list[Track]:
        """Return matching tracks from the selected sources."""
        groups = await self._evaluate_source_groups(rules, user_provider_filter)
        random.shuffle(groups)
        return [track for group in groups for track in group]

    async def _evaluate_source_groups(
        self, rules: SmartPlaylistRules, user_provider_filter: list[str] | None
    ) -> list[list[Track]]:
        """
        Return the matching tracks of the selected sources in groups.

        With the source order preserved, each source (and each album or folder of the selected
        folders) is a group in its own track order; otherwise all tracks form a single group.

        :param rules: The rules of the smart playlist.
        :param user_provider_filter: The music sources the tracks are limited to.
        """
        groups: list[list[Track]] = []
        resolved_sources = 0
        visible_folders = self._visible_folders(rules.source_folder_paths)
        if visible_folders != rules.source_folder_paths:
            self.logger.warning("Some selected smart playlist folder sources are unavailable")
        if user_provider_filter is not None:
            visible_folders = [
                path for path in visible_folders if path.partition("://")[0] in user_provider_filter
            ]
        for uri in dict.fromkeys(rules.source_uris):
            try:
                async with self.mass.cache.handle_refresh(False):
                    source_tracks = await self._tracks_for_source(
                        uri, preserve_source_order=rules.preserve_source_order
                    )
            except SmartPlaylistCycleError:
                raise
            except SOURCE_FETCH_ERRORS as err:
                self.logger.warning("Cannot use smart playlist source %s: %s", uri, err)
                continue
            resolved_sources += 1
            groups.append(source_tracks)
        if visible_folders:
            folder_tracks = await self._folder_tracks(
                visible_folders, None, user_provider_filter, report_errors=True
            )
            resolved_sources += 1
            if rules.preserve_source_order:
                album_folders = await self._source_album_folders(folder_tracks)
                groups.extend(
                    await asyncio.to_thread(
                        ordered_folder_groups, folder_tracks, visible_folders, album_folders
                    )
                )
            else:
                groups.append(folder_tracks)
        if not resolved_sources:
            raise MediaNotFoundError("None of the selected smart playlist sources are available")
        if not rules.preserve_source_order:
            groups = [[track for group in groups for track in group]]
        tracks = await self._deduplicate_tracks([track for group in groups for track in group])
        if not tracks:
            return []
        tracks = await with_user_favorites(self.mass, get_current_user(), tracks)
        # the filters keep the track objects they pass, so the groups are rebuilt from those
        kept = {
            id(track)
            for track in await self._filter_source_tracks(tracks, rules, user_provider_filter)
        }
        result: list[list[Track]] = []
        for group in groups:
            group_tracks = []
            for track in group:
                if id(track) in kept:
                    kept.discard(id(track))
                    group_tracks.append(track)
            if group_tracks:
                result.append(group_tracks)
        return result

    async def _tracks_for_source(
        self, uri: str, preserve_source_order: bool = False
    ) -> list[Track]:
        """Return the tracks from one selected source."""
        media_type, provider, item_id = await parse_uri(uri)
        if media_type not in (MediaType.TRACK, MediaType.ALBUM, MediaType.PLAYLIST):
            raise InvalidDataError(f"Unsupported smart playlist source: {uri}")
        if media_type == MediaType.TRACK:
            if provider == "library":
                item = await self.mass.music.get_item_by_uri(uri)
                if not isinstance(item, Track):
                    raise InvalidDataError(f"Invalid smart playlist track source: {uri}")
                return [item]
            resolved_provider = self.mass.music.resolve_visible_provider(provider)
            uri = create_uri(media_type, resolved_provider.instance_id, item_id)
            user = get_current_user()
            return [await self._cached_source_track(uri, user.user_id if user else None)]
        if media_type == MediaType.PLAYLIST:
            item = await self._source_library_playlist(
                item_id, provider, preserve_source_order=preserve_source_order
            )
            # a playlist still being built would wait on its own track listing forever
            if any(
                mapping.provider_instance == self.instance_id
                and mapping.item_id in evaluating_playlists.get()
                for mapping in item.provider_mappings
            ):
                raise SmartPlaylistCycleError("Smart playlist sources contain a cycle")
            items = await self.mass.music.playlists.tracks(
                item.item_id, "library", allow_dynamic_tracks=item.is_dynamic, limit=0
            )
            return [track for track in items if isinstance(track, Track)]
        item = await self.mass.music.get_item_by_uri(uri)
        if media_type == MediaType.ALBUM and isinstance(item, Album):
            return await self.mass.music.albums.tracks(item_id, provider, limit=0)
        raise InvalidDataError(f"Invalid smart playlist source: {uri}")

    async def _source_library_playlist(
        self, item_id: str, provider: str, preserve_source_order: bool = False
    ) -> Playlist:
        """Return a selected playlist that is saved in the library and visible to the user."""
        if provider != "library":
            self.mass.music.resolve_visible_provider(provider)
        item = await self.mass.music.playlists.get_visible_library_item_by_prov_id(
            item_id, provider
        )
        if item is None:
            if provider == "library":
                raise MediaNotFoundError(f"Playlist {item_id} is unavailable")
            raise UnsupportedFeaturedException(
                "Only playlists saved in the library can be used as smart playlist sources"
            )
        if not self.mass.music.playlists.visible_to_caller(item):
            raise MediaNotFoundError(f"Playlist {item_id} is unavailable")
        if not any(mapping.in_library for mapping in item.provider_mappings):
            raise UnsupportedFeaturedException(
                "Only playlists saved in the library can be used as smart playlist sources"
            )
        if preserve_source_order and item.is_dynamic:
            raise _DynamicSourceError(
                "Dynamic playlists cannot be used as sources when preserving source track order"
            )
        return item

    @use_cache(
        expiration=3 * 3600,
        category=CACHE_CATEGORY_SOURCE_TRACK,
        base_class=Track,
        allow_bypass=False,
    )
    async def _cached_source_track(self, uri: str, user_id: str | None) -> Track:
        """Return a selected track without repeatedly querying its provider."""
        if user_id:
            user = await self.mass.webserver.auth.get_user(user_id)
            if user is None:
                raise InsufficientPermissions("The playlist user is no longer available")
            set_current_user(user)
        item = await self.mass.music.get_item_by_uri(uri)
        if not isinstance(item, Track):
            raise InvalidDataError(f"Invalid smart playlist track source: {uri}")
        return item

    async def _filter_source_tracks(
        self,
        tracks: list[Track],
        rules: SmartPlaylistRules,
        user_provider_filter: list[str] | None,
    ) -> list[Track]:
        """Apply library rules to a selected source pool without importing the tracks."""
        source_ids: dict[str, set[str]] = {}
        for track in tracks:
            await asyncio.sleep(0)
            if track.provider != "library":
                source_ids.setdefault(track.provider, set()).add(track.item_id)
                for mapping in track.provider_mappings:
                    source_ids.setdefault(mapping.provider_instance, set()).add(mapping.item_id)
        library_by_source: dict[tuple[str, str], Track] = {}
        for provider, ids in source_ids.items():
            ids_list = list(ids)
            for start in range(0, len(ids_list), 500):
                matches = await self.mass.music.tracks.get_library_items_by_prov_id(
                    provider_instance=provider,
                    provider_item_ids=ids_list[start : start + 500],
                    limit=0,
                )
                for match in matches:
                    for mapping in match.provider_mappings:
                        library_by_source[(mapping.provider_instance, mapping.item_id)] = match

        def library_track(track: Track) -> Track | None:
            if track.provider == "library":
                return track
            for key in [
                (track.provider, track.item_id),
                *(
                    (mapping.provider_instance, mapping.item_id)
                    for mapping in track.provider_mappings
                ),
            ]:
                if match := library_by_source.get(key):
                    return match
            return None

        async def entity_keys(
            ids: list[int], media_type: MediaType
        ) -> tuple[set[tuple[str, str]], list[int]]:
            if not ids:
                return set(), []
            controller = self.mass.music.get_controller(media_type)
            items = await controller.get_library_items_by_query(
                limit=0,
                extra_query_parts=[f"{controller.db_table}.item_id IN :source_filter_ids"],
                extra_query_params={"source_filter_ids": tuple(set(ids))},
            )
            missing_ids = set(ids) - {int(item.item_id) for item in items}
            if missing_ids:
                self.logger.warning(
                    "Ignoring unavailable %s filters: %s", media_type.value, sorted(missing_ids)
                )
            keys: set[tuple[str, str]] = set()
            for item in items:
                keys.add(("library", item.item_id))
                # some services identify artists and albums by their domain, not the instance
                keys.update(
                    key
                    for m in item.provider_mappings
                    for key in ((m.provider_instance, m.item_id), (m.provider_domain, m.item_id))
                )
            return keys, [item_id for item_id in ids if item_id not in missing_ids]

        (artist_keys, artist_ids), (album_keys, album_ids) = (
            await entity_keys(rules.artist_ids, MediaType.ARTIST),
            await entity_keys(rules.album_ids, MediaType.ALBUM),
        )
        (excluded_artist_keys, excluded_artist_ids), (excluded_album_keys, excluded_album_ids) = (
            await entity_keys(rules.excluded_artist_ids, MediaType.ARTIST),
            await entity_keys(rules.excluded_album_ids, MediaType.ALBUM),
        )
        rules = replace(
            rules,
            artist_ids=artist_ids,
            album_ids=album_ids,
            excluded_artist_ids=excluded_artist_ids,
            excluded_album_ids=excluded_album_ids,
        )
        folder_ids = (
            {
                track.item_id
                for track in await self._folder_tracks(
                    rules.folder_paths, None, user_provider_filter
                )
            }
            if rules.folder_paths
            else set()
        )
        genre_matches = {
            genre_id: await self.mass.music.genres.tracks_in_genres([genre_id], tracks)
            for genre_id in rules.genre_ids
        }
        known_genres: set[tuple[str, str]] = set()
        if rules.genre_ids:
            genres = await self.mass.music.genres.library_items(limit=0, hide_empty=False)
            known_genres = await self.mass.music.genres.tracks_in_genres(
                [int(genre.item_id) for genre in genres], tracks
            )
        genre_names = dict(rules.genre_names)
        for genre_id in rules.genre_ids:
            if genre_id not in genre_names:
                genre_names[genre_id] = (
                    await self.mass.music.genres.get_library_item(genre_id)
                ).name
        excluded_genres = await self.mass.music.genres.tracks_in_genres(
            rules.excluded_genre_ids, tracks
        )
        library_album_types = (
            await self._source_album_types(
                [library for track in tracks if (library := library_track(track))]
            )
            if rules.album_types or rules.excluded_album_types
            else {}
        )
        excluded_genre_names = await self._resolve_excluded_genre_names(rules)

        filters = SourceFilters(
            rules=rules,
            artist_keys=artist_keys,
            album_keys=album_keys,
            excluded_artist_keys=excluded_artist_keys,
            excluded_album_keys=excluded_album_keys,
            folder_ids=folder_ids,
            genre_matches=genre_matches,
            known_genres=known_genres,
            genre_names=genre_names,
            excluded_genres=excluded_genres,
            excluded_genre_names=excluded_genre_names,
            library_album_types=library_album_types,
        )

        result: list[Track] = []
        seen_library_ids: set[str] = set()
        for track in tracks:
            await asyncio.sleep(0)
            library = library_track(track)
            if not filters.matches(track, library) or not _filter_by_last_played(
                [library or track], rules.last_played_before_value, rules.last_played_before_unit
            ):
                continue
            if library and library.item_id in seen_library_ids:
                continue
            if library:
                seen_library_ids.add(library.item_id)
            result.append(track)
        return result

    async def _deduplicate_tracks(self, tracks: list[Track]) -> list[Track]:
        """Remove duplicates and skip unavailable tracks while keeping order stable."""
        seen: set[Track] = set()
        result: list[Track] = []
        for track in tracks:
            await asyncio.sleep(0)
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

    async def _folder_tracks(
        self,
        folder_paths: list[str],
        explicit: bool | None = None,
        user_provider_filter: list[str] | None = None,
        *,
        report_errors: bool = False,
    ) -> list[Track]:
        """
        Return the library tracks found by browsing the given folders recursively.

        :param folder_paths: The browse paths of the folders.
        :param explicit: True for explicit tracks only, False to leave them out, None for all.
        :param user_provider_filter: The music sources the tracks are limited to.
        :param report_errors: Report inaccessible folders as warnings.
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
                if report_errors:
                    self.logger.warning("Cannot use smart playlist folder %s: %s", path, err)
                else:
                    self.logger.debug("Skipping folder %s: %s", path, err)
                continue
            for item in items:
                if isinstance(item, BrowseFolder):
                    if item.path and item.name != "..":
                        pending.append(item.path)
                elif isinstance(item, Track) and item.provider == "library" and item.uri:
                    tracks[item.uri] = item
        return _filter_by_explicit(list(tracks.values()), explicit)

    def _visible_folders(self, folder_paths: list[str]) -> list[str]:
        """Return the folders on music sources the current user may see."""
        user = get_current_user()
        if user is None or (visible := visible_music_sources(self.mass, user)) is None:
            return folder_paths
        return [path for path in folder_paths if path.partition("://")[0] in visible]

    async def _source_album_folders(self, tracks: list[Track]) -> dict[int, set[tuple[str, str]]]:
        """Return known filesystem folders for the albums of selected library tracks."""
        album_ids = sorted(
            {
                int(track.album.item_id)
                for track in tracks
                if track.album and track.album.provider == "library"
            }
        )
        controller = self.mass.music.albums
        result: dict[int, set[tuple[str, str]]] = {}
        for start in range(0, len(album_ids), 500):
            albums = await controller.get_library_items_by_query(
                limit=0,
                extra_query_parts=[f"{controller.db_table}.item_id IN :source_album_ids"],
                extra_query_params={"source_album_ids": tuple(album_ids[start : start + 500])},
            )
            for album in albums:
                result[int(album.item_id)] = {
                    (mapping.provider_instance, mapping.item_id)
                    for mapping in album.provider_mappings
                    if mapping.url
                }
        return result

    async def _source_album_types(self, tracks: list[Track]) -> dict[int, AlbumType]:
        """Return album types for the given library tracks in bounded batches."""
        album_ids = sorted(
            {
                int(track.album.item_id)
                for track in tracks
                if track.album and track.album.provider == "library"
            }
        )
        controller = self.mass.music.albums
        result: dict[int, AlbumType] = {}
        for start in range(0, len(album_ids), 500):
            albums = await controller.get_library_items_by_query(
                limit=0,
                extra_query_parts=[f"{controller.db_table}.item_id IN :source_album_ids"],
                extra_query_params={"source_album_ids": tuple(album_ids[start : start + 500])},
            )
            result.update((int(album.item_id), album.album_type) for album in albums)
        return result
