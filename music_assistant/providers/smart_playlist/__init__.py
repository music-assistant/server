"""
Smart Playlist Plugin Provider for Music Assistant.

Allows creating rule-based playlists (dynamic or fixed) from library tracks,
filtered by genres, artists, albums, folders, favorites, popularity and similar tracks.

# TODO (future PR): refactor this file into a package (e.g. __init__.py + evaluator.py +
# filters.py) — it is growing large and the evaluation / filter logic would benefit from
# being split into separate modules.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
import uuid as _uuid
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import replace as dc_replace
from itertools import zip_longest
from pathlib import Path
from sqlite3 import IntegrityError, OperationalError
from types import EllipsisType
from typing import TYPE_CHECKING, Any, cast

from aiohttp import ClientError
from hass_client.exceptions import BaseHassClientError
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    EventType,
    MediaType,
    ProviderFeature,
    SortField,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    InvalidProviderURI,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Album,
    BrowseFolder,
    Genre,
    ItemMapping,
    MediaItemType,
    Playlist,
    ProviderMapping,
    RecommendationFolder,
    Track,
    UniqueList,
)
from music_assistant_models.media_items.metadata import MediaItemImage, MediaItemMetadata
from orjson import JSONDecodeError

from music_assistant.constants import DYNAMIC_PLAYLIST_SAMPLE_SIZE
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.music.constants import DYNAMIC_RADIO_BASE_SAMPLE_SIZE
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
)
from music_assistant.helpers.plugin_engines import (
    EngineKind,
    EngineSetting,
    create_ai_engine_config_entries,
    resolve_ai_engine_setting,
)
from music_assistant.helpers.provider_access import visible_music_sources
from music_assistant.helpers.track_filter import filter_tracks
from music_assistant.helpers.uri import create_uri, parse_uri
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.smart_playlist.helpers import (
    LOGIC_AND,
    RULES_FILENAME,
    SmartPlaylistRules,
    read_json,
    validate_rules,
    write_json,
)
from music_assistant.providers.smart_playlist.source_filters import SourceFilters

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.providers.radio_playlist import RadioPlaylistProvider

FETCH_LIMIT = 2000
CACHE_CATEGORY_DYNAMIC_SAMPLE = 0
CACHE_CATEGORY_SOURCE_TRACK = 2
DYNAMIC_SAMPLE_CACHE_EXPIRATION = 24 * 3600  # 24h; stale entries are still served via SWR

EVENT_RECOMMENDATIONS_UPDATED = "recommendations_updated"

CONF_AI_DESCRIPTIONS = "ai_descriptions"
CONF_AI_ENGINE = "ai_engine"
DESCRIPTION_PREFIX = "[Smart Playlist] "
# descriptions are a sentence or two, so this only has to cover a slow local model
AI_QUERY_TIMEOUT_SECONDS = 60
# a reply is persisted and served in every playlist listing, so a runaway one is discarded
# in favour of the rules summary; the cap sits well above the sentence or two we ask for
MAX_AI_DESCRIPTION_BYTES = 2048
# barren batches in a row a seed may yield before it counts as exhausted; base tracks are
# sampled at random, so one batch of only already-seen tracks doesn't mean the seed is spent
MAX_UNPRODUCTIVE_SEED_ROUNDS = 1
_evaluating_playlists: ContextVar[tuple[str, ...]] = ContextVar(
    "smart_playlist_evaluating", default=()
)

SUPPORTED_FEATURES: set[ProviderFeature] = {
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return SmartPlaylistProvider(mass, manifest, config, SUPPORTED_FEATURES)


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


class SmartPlaylistProvider(PluginProvider):
    """Smart Playlist plugin provider for Music Assistant."""

    engine_settings = (EngineSetting(EngineKind.TEXT, CONF_AI_ENGINE),)

    _rules_dir: str
    _rules_store: dict[str, SmartPlaylistRules]
    _names_store: dict[str, str]
    _descriptions_store: dict[str, str]
    _unregister_handles: list[Callable[[], None]]
    _flush_lock: asyncio.Lock
    _rules_update_lock: asyncio.Lock

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            ConfigEntry(
                key=CONF_AI_DESCRIPTIONS,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=True,
            ),
            *await create_ai_engine_config_entries(
                self.mass, CONF_AI_ENGINE, depends_on=CONF_AI_DESCRIPTIONS
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization."""
        self._rules_store = {}
        self._names_store = {}
        self._descriptions_store = {}
        self._unregister_handles = []
        self._flush_lock = asyncio.Lock()
        self._rules_update_lock = asyncio.Lock()
        self._rules_dir = os.path.join(self.mass.storage_path, "smart_playlists")
        if not await asyncio.to_thread(os.path.exists, self._rules_dir):
            await asyncio.to_thread(os.makedirs, self._rules_dir, exist_ok=True)
        await self._load_rules_from_disk()

    async def loaded_in_mass(self) -> None:
        """Register API commands after the provider is loaded."""
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/create",
                self.create_smart_playlist,
                required_scope=Scope.LIBRARY_WRITE,
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/generate",
                self.generate_playlist,
                required_scope=Scope.LIBRARY_WRITE,
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/get_rules",
                self.get_smart_playlist_rules,
                required_scope=Scope.LIBRARY_READ,
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/update_rules",
                self.update_smart_playlist_rules,
                required_scope=Scope.LIBRARY_WRITE,
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/list", self.list_smart_playlists, required_scope=Scope.LIBRARY_READ
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/preview_tracks",
                self.preview_tracks,
                required_scope=Scope.LIBRARY_READ,
            )
        )
        self._unregister_handles.append(
            self.mass.register_api_command(
                "smart_playlists/count_tracks", self.count_tracks, required_scope=Scope.LIBRARY_READ
            )
        )
        # Subscribe to library events to handle playlist deletion and renaming.
        self._unregister_handles.append(
            self.mass.subscribe(self._on_media_item_deleted, EventType.MEDIA_ITEM_DELETED)
        )
        self._unregister_handles.append(
            self.mass.subscribe(self._on_media_item_updated, EventType.MEDIA_ITEM_UPDATED)
        )
        self.logger.info(
            "Smart Playlist provider loaded with %d stored playlists", len(self._rules_store)
        )
        # Re-add playlists missing from the library (e.g. after a DB reset).
        self.mass.create_task(self._reconcile_library())

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload/close of the provider."""
        for unregister in self._unregister_handles:
            unregister()
        self._unregister_handles.clear()
        if is_removed:
            # Remove all library entries — MA has no other mechanism to clean them up on removal.
            for playlist_id in list(self._rules_store):
                try:
                    library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                        playlist_id, self.instance_id
                    )
                    if library_item is None:
                        continue
                    await self.mass.music.remove_item_from_library(
                        MediaType.PLAYLIST, library_item.item_id
                    )
                except (MusicAssistantError, OperationalError, IntegrityError) as exc:
                    self.logger.debug(
                        "Could not remove playlist %s from library: %s", playlist_id, exc
                    )
            for filename in await asyncio.to_thread(os.listdir, self._rules_dir):
                filepath = os.path.join(self._rules_dir, filename)
                await asyncio.to_thread(os.remove, filepath)
            await self.mass.cache.clear(provider_filter=self.instance_id)

    # --- PluginProvider interface ---

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """Browse smart playlists."""
        playlists = []
        for pid, rules in self._rules_store.items():
            playlists.append(await self._build_playlist(pid, rules))
        return playlists

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this plugin's available recommendation rows, without items."""
        if not self._rules_store:
            return []
        return [
            RecommendationFolder(
                item_id="smart_playlists",
                provider=self.instance_id,
                name="Smart Playlists",
                translation_key="smart_playlists",
            )
        ]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the smart playlists for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        items: UniqueList[MediaItemType | ItemMapping | BrowseFolder] = UniqueList()
        if item_id != "smart_playlists":
            return items
        for pid, rules in self._rules_store.items():
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                pid, self.instance_id
            )
            if library_item:
                items.append(ItemMapping.from_item(library_item))
            else:
                playlist = await self._build_playlist(pid, rules, library_item)
                items.append(playlist)
        return items

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get playlist details by provider id."""
        resolved_id, rules = await self._resolve_rules_for_playlist_id(prov_playlist_id)
        if rules is None:
            msg = f"Smart playlist {prov_playlist_id} not found"
            raise MediaNotFoundError(msg)

        # Build playlist from rules
        return await self._build_playlist(resolved_id, rules)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """
        Evaluate rules and return tracks.

        Returns a full batch on page 0; empty list on subsequent pages. Dynamic playlists
        return a bounded buffer (``DYNAMIC_PLAYLIST_SAMPLE_SIZE``) cached for
        ``DYNAMIC_SAMPLE_CACHE_EXPIRATION`` so browsing stays snappy. Stale entries are
        still served from cache while a fresh sample is rebuilt in the background
        (stale-while-revalidate). Callers that wrap this in
        ``mass.cache.handle_refresh(True)`` — notably the player queue when refilling a
        dynamic playlist — bypass the cache entirely and get a freshly-evaluated sample.
        """
        if page > 0:
            return []
        resolved_id, rules = await self._resolve_rules_for_playlist_id(prov_playlist_id)
        if rules is None:
            return []
        if resolved_id in _evaluating_playlists.get():
            raise InvalidDataError("Smart playlist sources contain a cycle")
        token = _evaluating_playlists.set((*_evaluating_playlists.get(), resolved_id))
        try:
            return await self._playlist_sample(resolved_id, rules)
        finally:
            _evaluating_playlists.reset(token)

    async def _playlist_sample(self, resolved_id: str, rules: SmartPlaylistRules) -> list[Track]:
        """Return a playlist sample for the current user."""
        if not rules.is_dynamic or rules.preserve_source_order:
            return await self._evaluate_rules(rules)
        user = get_current_user()
        visible = visible_music_sources(self.mass, user) if user else None
        if visible is not None and not visible:
            # no source to sample from: the empty filter below would read as unrestricted
            return []
        # Tuple ensures a stable cache key and carries the filter into background SWR refreshes.
        user_provider_filter = tuple(sorted(visible)) if visible is not None else ()
        if rules.source_uris:
            visible_rules = await self._for_current_user(rules) if user else rules
            if not visible_rules.source_uris:
                raise InsufficientPermissions("No selected source is available to this user")
            if visible_rules.source_uris != rules.source_uris:
                self.logger.warning("Some selected smart playlist sources are unavailable")
            sample_rules = dc_replace(visible_rules, limit=DYNAMIC_PLAYLIST_SAMPLE_SIZE)
            return filter_tracks(
                await self._evaluate_rules(
                    sample_rules, list(user_provider_filter) if user_provider_filter else None
                )
            )
        # Filter the cached sample at the boundary (not inside the cached evaluation) so a
        # recency-filtered batch from a queue refill never gets cached and served to browse.
        if (rules.favorites_only or rules.exclude_favorites) and user:
            # favorites are personal, so this sample is keyed on (and evaluated as) the user
            sample = await self._cached_dynamic_sample(
                resolved_id, user_provider_filter, favorites_user_id=user.user_id
            )
        else:
            sample = await self._cached_dynamic_sample(resolved_id, user_provider_filter)
        # a cached sample carries the favorite state of whoever filled it
        sample = await with_user_favorites(self.mass, user, sample)
        if rules.exclude_favorites:
            sample = [track for track in sample if track.favorite is not True]
        return filter_tracks(sample)

    @use_cache(
        expiration=DYNAMIC_SAMPLE_CACHE_EXPIRATION,
        category=CACHE_CATEGORY_DYNAMIC_SAMPLE,
        base_class=Track,
        allow_expired_cache=True,
    )
    async def _cached_dynamic_sample(
        self,
        prov_playlist_id: str,
        user_provider_filter: tuple[str, ...] = (),
        favorites_user_id: str | None = None,
    ) -> list[Track]:
        """
        Evaluate a fresh sample for a dynamic playlist (wrapped in SWR cache).

        :param prov_playlist_id: The smart playlist to sample.
        :param user_provider_filter: The music sources the sample is limited to.
        :param favorites_user_id: The user whose favorites the sample filters on; a
            background refresh has no session, so the user is restored from it.
        """
        rules = self._rules_store.get(prov_playlist_id)
        if rules is None:
            return []
        if favorites_user_id:
            user = await self.mass.webserver.auth.get_user(favorites_user_id)
            if user is None:
                raise InsufficientPermissions("The playlist user is no longer available")
            set_current_user(user)
        sample_rules = dc_replace(rules, limit=DYNAMIC_PLAYLIST_SAMPLE_SIZE)
        return await self._evaluate_rules(
            sample_rules, list(user_provider_filter) if user_provider_filter else None
        )

    async def _reconcile_library(self) -> None:
        """Re-add smart playlists that are missing from the library (e.g. after a DB reset)."""
        for playlist_id, rules in list(self._rules_store.items()):
            try:
                existing = await self.mass.music.playlists.get_library_item_by_prov_id(
                    playlist_id, self.instance_id
                )
                if existing is not None:
                    continue
                self.logger.info("Re-adding missing smart playlist '%s' to library", playlist_id)
                playlist = await self._build_playlist(playlist_id, rules)
                await self.mass.music.playlists.add_item_to_library(playlist)
            except (MusicAssistantError, OperationalError, IntegrityError) as exc:
                self.logger.warning("Could not re-add smart playlist %s: %s", playlist_id, exc)

    async def _on_media_item_deleted(self, event: MassEvent) -> None:
        """Remove the rules for a deleted smart playlist."""
        item = event.data
        if not isinstance(item, Playlist):
            return
        for mapping in item.provider_mappings:
            if mapping.provider_instance == self.instance_id:
                prov_id = mapping.item_id
                async with self._rules_update_lock:
                    self._rules_store.pop(prov_id, None)
                    self._names_store.pop(prov_id, None)
                    self._descriptions_store.pop(prov_id, None)
                    await self._invalidate_dynamic_sample_cache(prov_id)
                    await self._flush_rules_to_disk()
                self.signal_provider_event({"event": EVENT_RECOMMENDATIONS_UPDATED})
                break

    async def _on_media_item_updated(self, event: MassEvent) -> None:
        """Sync library playlist name back to the in-memory store."""
        item = event.data
        if not isinstance(item, Playlist):
            return
        for mapping in item.provider_mappings:
            if mapping.provider_instance == self.instance_id:
                prov_id = mapping.item_id
                if prov_id in self._names_store and self._names_store[prov_id] != item.name:
                    self._names_store[prov_id] = item.name
                    await self._flush_rules_to_disk()
                break

    # --- API commands ---

    async def create_smart_playlist(
        self,
        name: str,
        rules: dict[str, Any],
        is_dynamic: bool = True,
    ) -> Playlist:
        """
        Create a new smart playlist with the given rules.

        :param name: Name for the new playlist.
        :param rules: Dictionary of SmartPlaylistRules fields.
        :param is_dynamic: If True, tracks are re-evaluated fresh on each play.
        :return: The created library Playlist.
        """
        parsed_rules = SmartPlaylistRules.from_dict(rules)
        parsed_rules.is_dynamic = is_dynamic
        self._validate_rules(parsed_rules)
        await self._validate_source_playlists(parsed_rules)

        playlist_id = str(_uuid.uuid4())
        self._names_store[playlist_id] = name
        await self._save_rules(playlist_id, parsed_rules)

        playlist = await self._build_playlist(playlist_id, parsed_rules)
        library_playlist = await self.mass.music.playlists.add_item_to_library(playlist)
        self.mass.metadata.schedule_update_metadata(library_playlist)
        self._schedule_ai_description_refresh(playlist_id)
        self.signal_provider_event({"event": EVENT_RECOMMENDATIONS_UPDATED})
        return library_playlist

    async def generate_playlist(
        self,
        name: str,
        rules: dict[str, Any],
        count: int | None = None,
    ) -> Playlist:
        """
        Evaluate rules once and create a static (non-dynamic) builtin playlist.

        :param name: Name for the new playlist.
        :param rules: Dictionary of SmartPlaylistRules fields.
        :param count: Optional track count override.
        :return: The created library Playlist.
        """
        parsed_rules = SmartPlaylistRules.from_dict(rules)
        self._validate_rules(parsed_rules)

        if count is not None:
            if not 1 <= count <= 2000:
                msg = "Playlist count must be between 1 and 2000"
                raise InvalidDataError(msg)
            parsed_rules.limit = count

        tracks = await self._evaluate_rules(parsed_rules)

        playlist = await self.mass.music.playlists.create_playlist(name)
        db_playlist_id = int(playlist.item_id)

        if tracks:
            uris = [t.uri for t in tracks if t.uri]
            if uris:
                # Use the internal method directly: the public add_playlist_tracks() schedules
                # a background task and returns immediately, but we need the tracks present
                # before returning the final playlist to the caller.
                user = get_current_user()
                await self.mass.music.playlists._handle_add_playlist_tracks(
                    db_playlist_id, uris, user.user_id if user else None
                )

        final_playlist = await self.mass.music.playlists.get_library_item(db_playlist_id)
        # Schedule an immediate metadata refresh to build the collage image and detect genres
        self.mass.metadata.schedule_update_metadata(final_playlist)
        return final_playlist

    async def get_smart_playlist_rules(self, playlist_id: str) -> dict[str, Any] | None:
        """
        Return the smart playlist rules for the given playlist id.

        :param playlist_id: Provider playlist id (UUID) or library DB id (integer string).
        :return: Rules dict or None if not found.
        """
        prov_id = await self._resolve_to_provider_id(playlist_id)
        if prov_id is None:
            return None
        rules = self._rules_store.get(prov_id)
        if rules is None:
            return None
        visible_rules = await self._for_current_user(rules)
        if rules.source_uris and not visible_rules.source_uris:
            raise InsufficientPermissions("No selected source is available to this user")
        return visible_rules.to_dict()

    async def update_smart_playlist_rules(
        self,
        playlist_id: str,
        rules: dict[str, Any],
    ) -> None:
        """
        Update the rules for an existing smart playlist.

        :param playlist_id: Provider playlist id (UUID) or library DB id (integer string).
        :param rules: Updated SmartPlaylistRules fields as dict.
        """
        async with self._rules_update_lock:
            prov_id = await self._resolve_to_provider_id(playlist_id)
            if prov_id is None:
                msg = f"Smart playlist {playlist_id} not found"
                raise MediaNotFoundError(msg)
            existing = self._rules_store.get(prov_id)
            parsed_rules = SmartPlaylistRules.from_dict(rules)
            hidden_sources: list[str] = []
            if existing is not None:
                parsed_rules.is_dynamic = existing.is_dynamic
                stored = existing.folder_paths
                submitted = parsed_rules.folder_paths
                visible = self._visible_folders(stored)
                # the user never got the folders on sources hidden from them, so those stay
                hidden = [folder for folder in stored if folder not in visible]
                # in the stored order, so an unchanged save does not count as a rule change
                kept = [folder for folder in stored if folder in hidden or folder in submitted]
                added = [folder for folder in submitted if folder not in stored]
                parsed_rules.folder_paths = kept + added
                visible_sources = (await self._for_current_user(existing)).source_uris
                hidden_sources = [uri for uri in existing.source_uris if uri not in visible_sources]
                if (
                    hidden_sources
                    and parsed_rules.preserve_source_order
                    and not existing.preserve_source_order
                ):
                    raise InsufficientPermissions(
                        "Source track ordering cannot be enabled while some sources are hidden"
                    )
                parsed_rules.source_uris = list(
                    dict.fromkeys([*hidden_sources, *parsed_rules.source_uris])
                )
                parsed_rules.source_names.update(
                    {
                        uri: existing.source_names[uri]
                        for uri in hidden_sources
                        if uri in existing.source_names
                    }
                )
            self._validate_rules(parsed_rules)
            validation_rules = SmartPlaylistRules.from_dict(parsed_rules.to_dict())
            validation_rules.source_uris = [
                uri for uri in parsed_rules.source_uris if uri not in hidden_sources
            ]
            await self._validate_source_playlists(validation_rules)
            rules_changed = existing is None or existing.to_dict() != parsed_rules.to_dict()
            library_item = await self._save_rules_update(prov_id, parsed_rules)
            if library_item and rules_changed:
                # by uri, so the refresh loads the item with the new description: the
                # item fetched above still holds the old one and would write it back
                self.mass.call_later(
                    5,
                    self.mass.metadata.update_metadata,
                    library_item.uri,
                    task_id=f"smart_playlist_metadata_refresh_{prov_id}",
                    force_refresh=True,
                )
            self._schedule_ai_description_refresh(prov_id)

    async def list_smart_playlists(self) -> list[dict[str, Any]]:
        """Return list of all smart playlist IDs and their rule summaries."""
        result = []
        for playlist_id, rules in self._rules_store.items():
            visible_rules = await self._for_current_user(rules)
            result.append(
                {
                    "playlist_id": playlist_id,
                    "name": self._names_store.get(playlist_id, playlist_id),
                    "rules": visible_rules.to_dict(),
                    "summary": visible_rules.human_readable(),
                }
            )
        return result

    async def count_tracks(self, rules: dict[str, Any]) -> dict[str, Any]:
        """
        Return the track count and approximate total duration for the given rules.

        :param rules: SmartPlaylistRules fields as dict.
        :return: Dict with ``count`` (int) and ``duration_seconds`` (int).
        """
        parsed_rules = SmartPlaylistRules.from_dict(rules)
        self._validate_rules(parsed_rules)
        # Override limit so count reflects all matching tracks, not just the playback limit.
        parsed_rules.limit = FETCH_LIMIT
        tracks = await self._evaluate_rules(parsed_rules)
        duration = sum(t.duration or 0 for t in tracks)
        return {"count": len(tracks), "duration_seconds": duration}

    async def preview_tracks(
        self,
        rules: dict[str, Any],
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """
        Return a preview of tracks matching the given rules.

        :param rules: SmartPlaylistRules fields as dict.
        :param limit: Maximum number of preview tracks to return.
        :return: List of track info dicts.
        """
        parsed_rules = SmartPlaylistRules.from_dict(rules)
        self._validate_rules(parsed_rules)
        original_limit = parsed_rules.limit
        preview_limit = max(1, min(limit, 2000))
        parsed_rules.limit = preview_limit
        tracks = await self._evaluate_rules(parsed_rules)
        parsed_rules.limit = original_limit
        return [
            {
                "item_id": t.item_id,
                "uri": t.uri,
                "name": t.name,
                "artists": [a.name for a in t.artists],
                "album": t.album.name if t.album else None,
            }
            for t in tracks[:preview_limit]
        ]

    # --- Internal helpers ---

    async def _resolve_rules_for_playlist_id(
        self, playlist_id: str
    ) -> tuple[str, SmartPlaylistRules | None]:
        """Resolve playlist id and return (resolved_or_input_id, matching_rules_or_none)."""
        if rules := self._rules_store.get(playlist_id):
            return playlist_id, rules

        resolved_id = await self._resolve_to_provider_id(playlist_id)
        if resolved_id is None:
            return playlist_id, None
        return resolved_id, self._rules_store.get(resolved_id)

    async def _resolve_to_provider_id(self, playlist_id: str) -> str | None:
        """Resolve a library DB id or provider UUID to the provider UUID."""
        # If it's directly in the rules store, it's already a provider UUID
        if playlist_id in self._rules_store:
            return playlist_id
        # Try to resolve as a library DB id
        try:
            library_item = await self.mass.music.playlists.get_library_item(playlist_id)
        except (ValueError, MediaNotFoundError) as err:
            self.logger.debug("Could not resolve playlist id %s: %s", playlist_id, err)
            return None
        for mapping in library_item.provider_mappings:
            if mapping.provider_instance == self.instance_id:
                return mapping.item_id
        return None

    async def _build_playlist(
        self,
        playlist_id: str,
        rules: SmartPlaylistRules,
        library_item: Playlist | EllipsisType | None = ...,
    ) -> Playlist:
        """Build a Playlist object from stored rules."""
        name = self._names_store.get(playlist_id, playlist_id)
        playlist = Playlist(
            item_id=playlist_id,
            provider=self.instance_id,
            name=name,
            owner="Smart Playlist",
            is_editable=True,
            provider_mappings={
                ProviderMapping(
                    item_id=playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    is_unique=True,
                    in_library=True,
                )
            },
        )
        playlist.is_dynamic = rules.is_dynamic and not rules.preserve_source_order
        playlist.metadata = MediaItemMetadata(
            description=self._description_for(playlist_id, rules),
            images=await self._images_for(playlist_id, library_item),
        )
        return playlist

    async def _images_for(
        self, playlist_id: str, library_item: Playlist | EllipsisType | None = ...
    ) -> UniqueList[MediaItemImage]:
        """Return images for the playlist from the library, or empty list if none available."""
        if library_item is ...:
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                playlist_id, self.instance_id
            )
        if library_item and library_item.metadata and library_item.metadata.images:
            return library_item.metadata.images
        return UniqueList([])

    async def resolve_image(self, path: str) -> str | bytes:
        """Return the smart playlist provider icon as fallback image."""
        if path == "icon.svg":
            icon_path = Path(__file__).parent / "icon.svg"
            async with asyncio.timeout(5):
                return await asyncio.to_thread(icon_path.read_bytes)
        return path

    def _validate_rules(self, rules: SmartPlaylistRules) -> None:
        """Delegate to module-level validate_rules helper."""
        validate_rules(rules)

    async def _validate_source_playlists(self, rules: SmartPlaylistRules) -> None:
        """Check that selected playlists are available from the library."""
        for uri in dict.fromkeys(rules.source_uris):
            media_type, provider, item_id = await parse_uri(uri)
            if media_type == MediaType.PLAYLIST:
                await self._source_library_playlist(
                    item_id, provider, preserve_source_order=rules.preserve_source_order
                )

    async def _evaluate_rules(
        self,
        rules: SmartPlaylistRules,
        user_provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """Evaluate the rules and return a list of matching Track objects."""
        seed_uris = rules.all_seed_uris()
        if rules.source_uris:
            tracks = await self._evaluate_sources(rules, user_provider_filter)
            if rules.preserve_source_order:
                return self._deduplicate_tracks(tracks)
            random.shuffle(tracks)
            return self._deduplicate_tracks(tracks)[: rules.limit]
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

    async def _evaluate_sources(
        self, rules: SmartPlaylistRules, user_provider_filter: list[str] | None
    ) -> list[Track]:
        """Return matching tracks from the selected sources."""
        tracks: list[Track] = []
        resolved_sources = 0
        source_uris = list(dict.fromkeys(rules.source_uris))
        if rules.preserve_source_order:
            random.shuffle(source_uris)
        for uri in source_uris:
            try:
                tracks.extend(
                    await self._tracks_for_source(
                        uri, preserve_source_order=rules.preserve_source_order
                    )
                )
            except (InsufficientPermissions, MediaNotFoundError, ProviderUnavailableError) as err:
                self.logger.warning("Cannot use smart playlist source %s: %s", uri, err)
                continue
            resolved_sources += 1
        if not resolved_sources:
            raise MediaNotFoundError("None of the selected smart playlist sources are available")
        tracks = self._deduplicate_tracks(tracks)
        if not tracks:
            return tracks

        tracks = await with_user_favorites(self.mass, get_current_user(), tracks)
        return await self._filter_source_tracks(tracks, rules, user_provider_filter)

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
            raise InvalidDataError(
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

        async def entity_keys(ids: list[int], media_type: MediaType) -> set[tuple[str, str]]:
            if not ids:
                return set()
            controller = self.mass.music.get_controller(media_type)
            items = await controller.get_library_items_by_query(
                limit=0,
                extra_query_parts=[f"{controller.db_table}.item_id IN :source_filter_ids"],
                extra_query_params={"source_filter_ids": tuple(set(ids))},
            )
            missing_ids = set(ids) - {int(item.item_id) for item in items}
            if missing_ids:
                raise MediaNotFoundError(
                    f"Selected {media_type.value} filter {min(missing_ids)} is unavailable"
                )
            keys: set[tuple[str, str]] = set()
            for item in items:
                keys.add(("library", item.item_id))
                keys.update((m.provider_instance, m.item_id) for m in item.provider_mappings)
            return keys

        artist_keys = await entity_keys(rules.artist_ids, MediaType.ARTIST)
        album_keys = await entity_keys(rules.album_ids, MediaType.ALBUM)
        excluded_artist_keys = await entity_keys(rules.excluded_artist_ids, MediaType.ARTIST)
        excluded_album_keys = await entity_keys(rules.excluded_album_ids, MediaType.ALBUM)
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
        # a single batch tops out around ~55 tracks (5 base + ~50 similar), so a larger static
        # target needs several batches; each batch re-samples base tracks so the endless-mix
        # base/similar ratio holds at any scale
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

    async def _update_playlist_description(
        self,
        library_item_id: int | str,
        description: str | None,
        is_dynamic: bool | None = None,
    ) -> None:
        """Update the library playlist description and optional dynamic state."""
        try:
            playlist = await self.mass.music.playlists.get_library_item(library_item_id)
            if (
                playlist.metadata
                and playlist.metadata.description == description
                and (is_dynamic is None or playlist.is_dynamic == is_dynamic)
            ):
                # Already up to date; skip the redundant write and update event.
                return
            updated = Playlist.from_dict(playlist.to_dict())
            updated.metadata.description = description
            if is_dynamic is not None:
                updated.is_dynamic = is_dynamic
            await self.mass.music.playlists.update_item_in_library(
                library_item_id, updated, overwrite=True
            )
        except (MusicAssistantError, OperationalError, IntegrityError) as exc:
            if is_dynamic is not None:
                raise
            self.logger.debug("Could not update description for %s: %s", library_item_id, exc)

    def _visible_folders(self, folder_paths: list[str]) -> list[str]:
        """Return the folders on music sources the current user may see."""
        user = get_current_user()
        if user is None or (visible := visible_music_sources(self.mass, user)) is None:
            return folder_paths
        return [path for path in folder_paths if path.partition("://")[0] in visible]

    async def _for_current_user(self, rules: SmartPlaylistRules) -> SmartPlaylistRules:
        """Return rules without sources and folders hidden from the current user."""
        visible_sources = rules.source_uris
        if get_current_user() is not None:
            visible_sources = []
            for uri in rules.source_uris:
                try:
                    media_type, provider, item_id = await parse_uri(uri)
                    if media_type == MediaType.PLAYLIST:
                        await self._source_library_playlist(item_id, provider)
                    elif provider == "library":
                        await self.mass.music.get_item_by_uri(uri)
                    else:
                        self.mass.music.resolve_visible_provider(provider)
                except InsufficientPermissions, MediaNotFoundError, ProviderUnavailableError:
                    continue
                visible_sources.append(uri)
        return dc_replace(
            rules,
            folder_paths=self._visible_folders(rules.folder_paths),
            source_uris=visible_sources,
            source_names={
                uri: name for uri, name in rules.source_names.items() if uri in visible_sources
            },
        )

    def _description_for(self, playlist_id: str, rules: SmartPlaylistRules) -> str:
        """Return the stored AI description when enabled, else the rules summary."""
        if self.config.get_value(CONF_AI_DESCRIPTIONS) and (
            stored := self._descriptions_store.get(playlist_id)
        ):
            return stored
        return f"{DESCRIPTION_PREFIX}{rules.human_readable()}"

    def _schedule_ai_description_refresh(self, playlist_id: str) -> None:
        """Schedule a background AI description refresh, deduped per playlist."""
        if not self.config.get_value(CONF_AI_DESCRIPTIONS):
            return
        self.mass.create_task(
            self._refresh_ai_description(playlist_id),
            task_id=f"smart_playlist_ai_desc_{playlist_id}",
            abort_existing=True,
        )

    async def _refresh_ai_description(self, playlist_id: str) -> None:
        """Regenerate and persist the AI description for a playlist, updating the library item."""
        rules = self._rules_store.get(playlist_id)
        if rules is None:
            return
        name = self._names_store.get(playlist_id, playlist_id)
        description = await self._generate_ai_description(name, rules)
        async with self._rules_update_lock:
            if self._rules_store.get(playlist_id) is not rules:
                return
            previous = self._descriptions_store.get(playlist_id)
            if description:
                self._descriptions_store[playlist_id] = description
            else:
                self._descriptions_store.pop(playlist_id, None)
            if self._descriptions_store.get(playlist_id) != previous:
                await self._flush_rules_to_disk()
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                playlist_id, self.instance_id
            )
            if library_item:
                await self._update_playlist_description(
                    library_item.item_id, self._description_for(playlist_id, rules)
                )

    async def _generate_ai_description(self, name: str, rules: SmartPlaylistRules) -> str | None:
        """
        Generate a natural-language description via the configured AI engine.

        :param name: The playlist name, included in the prompt for context.
        :param rules: The rules whose summary the description should reflect.
        :return: The AI-generated description, or None when disabled, unavailable, too large,
            or on error.
        """
        if not self.config.get_value(CONF_AI_DESCRIPTIONS):
            return None
        locale = self.mass.metadata.locale
        # resolved on use rather than at init: providers load concurrently, so the
        # plugin supplying the engines may not have been available back then
        engine = await resolve_ai_engine_setting(self.mass, self.config.get_value(CONF_AI_ENGINE))
        if engine is None:
            return None
        prompt = self._build_ai_prompt(name, rules, locale)
        query_timeout = asyncio.timeout(AI_QUERY_TIMEOUT_SECONDS)
        try:
            async with query_timeout:
                response = await engine.provider.ai_query(prompt, engine_id=engine.id)
        except (MusicAssistantError, BaseHassClientError, TimeoutError) as exc:
            # expired() tells our own cap apart from a timeout raised inside the engine
            details: str | Exception = (
                f"no response within {AI_QUERY_TIMEOUT_SECONDS}s"
                if isinstance(exc, TimeoutError) and query_timeout.expired()
                else exc
            )
            self.logger.debug("AI description generation failed for '%s': %s", name, details)
            return None
        description = response.strip()
        if len(description.encode("utf-8")) > MAX_AI_DESCRIPTION_BYTES:
            self.logger.debug(
                "AI description for '%s' exceeds %d bytes, keeping the rules summary",
                name,
                MAX_AI_DESCRIPTION_BYTES,
            )
            return None
        return description or None

    def _build_ai_prompt(self, name: str, rules: SmartPlaylistRules, locale: str) -> str:
        """Build the prompt asking an AI provider to describe the smart playlist."""
        return (
            "Write a short, friendly description (one or two sentences) for a music playlist. "
            f"Write it in the language matching the locale '{locale}'. "
            "Reply with only the description, no quotes or preamble.\n"
            f"Playlist name: {name}\n"
            f"It contains tracks matching these rules: {rules.human_readable()}"
        )

    async def _load_rules_from_disk(self) -> None:
        """Load valid persisted rules, skipping malformed playlist entries."""
        rules_file = os.path.join(self._rules_dir, RULES_FILENAME)
        if not await asyncio.to_thread(os.path.isfile, rules_file):
            return
        try:
            data = await read_json(rules_file)
        except (OSError, JSONDecodeError, UnicodeDecodeError) as exc:
            self.logger.warning("Failed to load smart playlist rules: %s", exc)
            return
        if not isinstance(data, dict):
            self.logger.warning("Failed to load smart playlist rules: expected a JSON object")
            return
        # Saving rewrites the entire file from memory, so a single bad entry must not
        # prevent later valid playlists from being loaded.
        for playlist_id, entry in data.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("rules"), dict):
                self.logger.warning("Invalid rules for smart playlist %s", playlist_id)
                continue
            try:
                rules = SmartPlaylistRules.from_dict(entry["rules"])
            except InvalidDataError as exc:
                self.logger.warning("Invalid rules for smart playlist %s: %s", playlist_id, exc)
                continue
            self._rules_store[playlist_id] = rules
            self._names_store[playlist_id] = entry.get("name", str(playlist_id))
            # a description persisted before the size cap existed is dropped here too
            description = entry.get("ai_description")
            if (
                isinstance(description, str)
                and description
                and len(description.encode("utf-8")) <= MAX_AI_DESCRIPTION_BYTES
            ):
                self._descriptions_store[playlist_id] = description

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

    async def _save_rules_update(
        self, playlist_id: str, rules: SmartPlaylistRules
    ) -> Playlist | None:
        """Persist updated rules and synchronize the library playlist, restoring both on failure."""
        existing = self._rules_store.get(playlist_id)
        library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
            playlist_id, self.instance_id
        )
        library_description = library_item.metadata.description if library_item else None
        library_dynamic = library_item.is_dynamic if library_item else None
        previous_description = self._descriptions_store.get(playlist_id)
        saved = False
        library_update_attempted = False
        try:
            # Drop the stale AI description in the same flush as the rule change.
            self._descriptions_store.pop(playlist_id, None)
            await self._save_rules(playlist_id, rules)
            if library_item:
                library_update_attempted = True
                await self._update_playlist_description(
                    library_item.item_id,
                    self._description_for(playlist_id, rules),
                    is_dynamic=rules.is_dynamic and not rules.preserve_source_order,
                )
            saved = True
        finally:
            # Rules and the library row are separate stores; restore both on failure,
            # including when the library write committed before a callback failed.
            if not saved:
                if existing is None:
                    self._rules_store.pop(playlist_id, None)
                else:
                    self._rules_store[playlist_id] = existing
                if previous_description is None:
                    self._descriptions_store.pop(playlist_id, None)
                else:
                    self._descriptions_store[playlist_id] = previous_description
                try:
                    await self._flush_rules_to_disk()
                finally:
                    try:
                        if library_update_attempted and library_item:
                            await self._update_playlist_description(
                                library_item.item_id,
                                library_description,
                                is_dynamic=library_dynamic,
                            )
                    finally:
                        await self._invalidate_dynamic_sample_cache(playlist_id)
        return library_item

    async def _save_rules(self, playlist_id: str, rules: SmartPlaylistRules) -> None:
        """Persist rules to disk and update in-memory store."""
        self._rules_store[playlist_id] = rules
        await self._invalidate_dynamic_sample_cache(playlist_id)
        await self._flush_rules_to_disk()

    async def _invalidate_dynamic_sample_cache(self, playlist_id: str) -> None:
        """Drop the cached dynamic sample for this playlist so the next browse refreshes."""
        await self.mass.cache.clear(
            key_filter=playlist_id,
            category_filter=CACHE_CATEGORY_DYNAMIC_SAMPLE,
            provider_filter=self.instance_id,
        )

    async def _flush_rules_to_disk(self) -> None:
        """Write all rules + names to disk as a single JSON file."""
        async with self._flush_lock:
            rules_file = os.path.join(self._rules_dir, RULES_FILENAME)
            data = {
                pid: {
                    "name": self._names_store.get(pid, pid),
                    "rules": r.to_dict(),
                    "ai_description": self._descriptions_store.get(pid),
                }
                for pid, r in self._rules_store.items()
            }
            write_task = asyncio.create_task(write_json(rules_file, data))
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                # Keep the lock until the atomic writer finishes before allowing rollback.
                await write_task
                raise
