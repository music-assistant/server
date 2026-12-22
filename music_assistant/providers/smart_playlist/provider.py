"""
Smart Playlist Plugin Provider for Music Assistant.

Allows creating rule-based playlists (dynamic or fixed) from library tracks,
filtered by genres, artists, albums, folders, favorites, popularity and similar tracks.

"""

from __future__ import annotations

import asyncio
import os
import random
import uuid as _uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace as dc_replace
from pathlib import Path
from sqlite3 import IntegrityError, OperationalError
from types import EllipsisType
from typing import TYPE_CHECKING, Any

from hass_client.exceptions import BaseHassClientError
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    EventType,
    MediaType,
    ProviderFeature,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Album,
    BrowseFolder,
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
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
    system_auth_context,
)
from music_assistant.helpers.plugin_engines import (
    EngineKind,
    EngineSetting,
    create_ai_engine_config_entries,
    resolve_ai_engine_setting,
)
from music_assistant.helpers.provider_access import has_visible_source, visible_music_sources
from music_assistant.helpers.track_filter import filter_tracks
from music_assistant.helpers.uri import parse_uri
from music_assistant.providers.smart_playlist.evaluator import SmartPlaylistEvaluator
from music_assistant.providers.smart_playlist.helpers import (
    FETCH_LIMIT,
    RULES_FILENAME,
    SmartPlaylistRules,
    read_json,
    validate_rules,
    write_json,
)
from music_assistant.providers.smart_playlist.source_evaluator import SmartPlaylistCycleError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.event import MassEvent


CACHE_CATEGORY_DYNAMIC_SAMPLE = 0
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
_evaluating_playlists: ContextVar[tuple[str, ...]] = ContextVar(
    "smart_playlist_evaluating", default=()
)

SUPPORTED_FEATURES: set[ProviderFeature] = {
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
}


class SmartPlaylistProvider(SmartPlaylistEvaluator):
    """Smart Playlist plugin provider for Music Assistant."""

    engine_settings = (EngineSetting(EngineKind.TEXT, CONF_AI_ENGINE),)

    _rules_dir: str
    _rules_store: dict[str, SmartPlaylistRules]
    _names_store: dict[str, str]
    _descriptions_store: dict[str, str]
    _unregister_handles: list[Callable[[], None]]
    _flush_lock: asyncio.Lock
    _rules_update_lock: asyncio.Lock
    _dynamic_album_feed_orders: dict[tuple[str, str | None], tuple[tuple[str, ...], list[str]]]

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
        self._dynamic_album_feed_orders = {}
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
                "smart_playlists/get_edit_rules",
                self.get_smart_playlist_edit_rules,
                required_scope=Scope.LIBRARY_WRITE,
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
                "smart_playlists/clean_missing_sources",
                self.clean_missing_sources,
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
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                pid, self.instance_id
            )
            if self._visible_to_caller(library_item):
                playlists.append(await self._build_playlist(pid, rules, library_item))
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
                enabled_by_default=True,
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
            if not self._visible_to_caller(library_item):
                continue
            if library_item:
                items.append(ItemMapping.from_item(library_item))
            else:
                playlist = await self._build_playlist(pid, rules, library_item)
                items.append(playlist)
        return items

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get playlist details by provider id."""
        resolved_id, rules = await self._resolve_rules_for_playlist_id(prov_playlist_id)
        library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
            resolved_id, self.instance_id
        )
        if rules is None or not self._visible_to_caller(library_item):
            msg = f"Smart playlist {prov_playlist_id} not found"
            raise MediaNotFoundError(msg)

        # Build playlist from rules
        return await self._build_playlist(resolved_id, rules, library_item)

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
            raise SmartPlaylistCycleError("Smart playlist sources contain a cycle")
        token = _evaluating_playlists.set((*_evaluating_playlists.get(), resolved_id))
        try:
            return await self._playlist_sample(resolved_id, rules)
        finally:
            _evaluating_playlists.reset(token)

    async def has_dynamic_playlist_album_feed(self, prov_playlist_id: str) -> bool:
        """
        Return whether this dynamic playlist can safely feed complete albums.

        :param prov_playlist_id: Provider-scoped playlist id.
        """
        _resolved_id, rules = await self._resolve_rules_for_playlist_id(prov_playlist_id)
        if rules is None or not await self._supports_dynamic_album_feed(rules):
            return False
        visible_rules = await self._for_current_user(rules)
        return await self._supports_dynamic_album_feed(visible_rules)

    async def get_dynamic_playlist_album(self, prov_playlist_id: str) -> Album | None:
        """
        Return the next selected album for a compatible dynamic playlist.

        :param prov_playlist_id: Provider-scoped playlist id.
        """
        resolved_id, rules = await self._resolve_rules_for_playlist_id(prov_playlist_id)
        if rules is None or not await self._supports_dynamic_album_feed(rules):
            return None
        visible_rules = await self._for_current_user(rules)
        if not await self._supports_dynamic_album_feed(visible_rules):
            return None

        source_uris = list(dict.fromkeys(visible_rules.source_uris))
        user = get_current_user()
        user_id = user.user_id if user else None
        uri = self._next_dynamic_album_source_uri(resolved_id, user_id, source_uris)
        async with self.mass.cache.handle_refresh(False):
            album = await self.mass.music.get_item_by_uri(uri)
        if not isinstance(album, Album):
            raise InvalidDataError(f"Smart playlist album source {uri} did not resolve to an album")
        return album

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
        playlist.access = self.mass.music.playlists.new_playlist_access(get_current_user())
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
        if count is not None:
            tracks = tracks[:count]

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
        library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
            prov_id, self.instance_id
        )
        if (library_item is None and get_current_user() is not None) or not self._visible_to_caller(
            library_item
        ):
            return None
        visible_rules = await self._for_current_user(rules)
        if (rules.source_uris or rules.source_folder_paths) and not (
            visible_rules.source_uris or visible_rules.source_folder_paths
        ):
            raise InsufficientPermissions("No selected source is available to this user")
        return visible_rules.to_dict()

    async def get_smart_playlist_edit_rules(self, playlist_id: str) -> dict[str, Any]:
        """
        Return visible rules to a user who may edit a selected-source playlist.

        :param playlist_id: Provider playlist id or library DB id.
        """
        prov_id = await self._resolve_to_provider_id(playlist_id)
        if prov_id is None or (rules := self._rules_store.get(prov_id)) is None:
            raise MediaNotFoundError(f"Smart playlist {playlist_id} not found")
        library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
            prov_id, self.instance_id
        )
        if library_item is None:
            raise MediaNotFoundError(f"Smart playlist {playlist_id} not found")
        self.mass.music.playlists.check_edit_allowed(library_item)
        if not (rules.source_uris or rules.source_folder_paths):
            raise InvalidDataError("This smart playlist does not use selected sources")
        return (await self._for_current_user(rules)).to_dict()

    async def clean_missing_sources(
        self, playlist_id: str, replacement_rules: dict[str, Any]
    ) -> None:
        """
        Remove confirmed deleted sources, retaining hidden and unavailable sources.

        :param playlist_id: Provider playlist id or library DB id.
        :param replacement_rules: Sources to add if no existing source is visible.
        """
        async with self._rules_update_lock:
            prov_id = await self._resolve_to_provider_id(playlist_id)
            if prov_id is None or (existing := self._rules_store.get(prov_id)) is None:
                raise MediaNotFoundError(f"Smart playlist {playlist_id} not found")
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                prov_id, self.instance_id
            )
            if library_item is None:
                raise MediaNotFoundError(f"Smart playlist {playlist_id} not found")
            self.mass.music.playlists.check_edit_allowed(library_item)
            if not (existing.source_uris or existing.source_folder_paths):
                raise InvalidDataError("This smart playlist does not use selected sources")

            replacement = SmartPlaylistRules.from_dict(replacement_rules)
            replacement.preserve_source_order = existing.preserve_source_order
            await self._validate_source_playlists(replacement)
            for uri in replacement.source_uris:
                media_type, provider, _item_id = await parse_uri(uri)
                if media_type not in (MediaType.TRACK, MediaType.ALBUM, MediaType.PLAYLIST):
                    raise InvalidDataError(f"Unsupported smart playlist source: {uri}")
                if media_type != MediaType.PLAYLIST:
                    if provider == "library":
                        await self.mass.music.get_item_by_uri(uri)
                    else:
                        self.mass.music.resolve_visible_provider(provider)

            visible = await self._for_current_user(existing)
            if not (
                visible.source_uris
                or visible.source_folder_paths
                or replacement.source_uris
                or replacement.source_folder_paths
            ):
                raise InvalidDataError("Select a source before removing deleted sources")

            missing = await self._missing_source_uris(existing.source_uris)
            sources = list(
                dict.fromkeys(
                    [uri for uri in existing.source_uris if uri not in missing]
                    + replacement.source_uris
                )
            )
            folders = list(
                dict.fromkeys(existing.source_folder_paths + replacement.source_folder_paths)
            )
            if not (sources or folders):
                raise InvalidDataError("Select a source before removing deleted sources")
            names = {uri: name for uri, name in existing.source_names.items() if uri in sources}
            names.update(
                {
                    uri: name
                    for uri, name in replacement.source_names.items()
                    if uri in replacement.source_uris
                }
            )
            updated = dc_replace(
                existing, source_uris=sources, source_folder_paths=folders, source_names=names
            )
            self._validate_rules(updated)
            if updated == existing:
                return
            updated_item = await self._save_rules_update(prov_id, updated)
            if updated_item:
                self.mass.call_later(
                    5,
                    self.mass.metadata.update_metadata,
                    updated_item.uri,
                    task_id=f"smart_playlist_metadata_refresh_{prov_id}",
                    force_refresh=True,
                )
            self._schedule_ai_description_refresh(prov_id)

    async def update_smart_playlist_rules(
        self,
        playlist_id: str,
        rules: dict[str, Any],
    ) -> None:
        """
        Update the rules for an existing smart playlist.

        :param playlist_id: Provider playlist id (UUID) or library DB id (integer string).
        :param rules: Updated SmartPlaylistRules fields as dict.
        :raises MediaNotFoundError: The playlist does not exist, or the caller may not see it.
        :raises InsufficientPermissions: The caller may not edit the playlist.
        """
        async with self._rules_update_lock:
            prov_id = await self._resolve_to_provider_id(playlist_id)
            if prov_id is None:
                msg = f"Smart playlist {playlist_id} not found"
                raise MediaNotFoundError(msg)
            library_item = await self.mass.music.playlists.get_library_item_by_prov_id(
                prov_id, self.instance_id
            )
            if library_item is None and get_current_user() is not None:
                raise MediaNotFoundError(f"Smart playlist {playlist_id} not found")
            if library_item:
                self.mass.music.playlists.check_edit_allowed(library_item)
            existing = self._rules_store.get(prov_id)
            parsed_rules = SmartPlaylistRules.from_dict(rules)
            hidden_sources: list[str] = []
            hidden_folders: list[str] = []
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
                stored_folders = existing.source_folder_paths
                visible_folders = self._visible_folders(stored_folders)
                hidden_folders = [path for path in stored_folders if path not in visible_folders]
                submitted_folders = parsed_rules.source_folder_paths
                kept_folders = [
                    path
                    for path in stored_folders
                    if path in hidden_folders or path in submitted_folders
                ]
                added_folders = [path for path in submitted_folders if path not in stored_folders]
                parsed_rules.source_folder_paths = list(
                    dict.fromkeys([*kept_folders, *added_folders])
                )
                visible_sources = (await self._for_current_user(existing)).source_uris
                hidden_sources = [uri for uri in existing.source_uris if uri not in visible_sources]
                if (
                    (hidden_sources or hidden_folders)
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
            validation_rules.source_folder_paths = [
                path for path in parsed_rules.source_folder_paths if path not in hidden_folders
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
        visible_ids: set[str] | None = None
        if get_current_user() is not None:
            visible_ids = set()
            async for playlist in self.mass.music.playlists.iter_library_items_by_prov_id(
                self.instance_id
            ):
                if self.mass.music.playlists.visible_to_caller(playlist):
                    visible_ids.update(
                        mapping.item_id
                        for mapping in playlist.provider_mappings
                        if mapping.provider_instance == self.instance_id
                    )
        playlists = [
            (playlist_id, rules)
            for playlist_id, rules in list(self._rules_store.items())
            if visible_ids is None or playlist_id in visible_ids
        ]
        visible_library_sources = (
            await self._visible_library_sources([rules for _, rules in playlists])
            if visible_ids is not None
            else None
        )
        for playlist_id, rules in playlists:
            await asyncio.sleep(0)
            visible_rules = await self._for_current_user(rules, visible_library_sources)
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
        duration = round(sum(t.duration or 0 for t in tracks))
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

    async def resolve_image(self, path: str) -> str | bytes:
        """Return the smart playlist provider icon as fallback image."""
        if path == "icon.svg":
            icon_path = Path(__file__).parent / "icon.svg"
            async with asyncio.timeout(5):
                return await asyncio.to_thread(icon_path.read_bytes)
        return path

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
        if rules.source_uris or rules.source_folder_paths:
            visible_rules = await self._for_current_user(rules) if user else rules
            if not (visible_rules.source_uris or visible_rules.source_folder_paths):
                raise InsufficientPermissions("No selected source is available to this user")
            if (
                visible_rules.source_uris != rules.source_uris
                or visible_rules.source_folder_paths != rules.source_folder_paths
            ):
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
        """Restore missing smart playlists and update compatible album playlists."""
        for playlist_id in list(self._rules_store):
            await asyncio.sleep(0)
            try:
                async with self._rules_update_lock:
                    if (rules := self._rules_store.get(playlist_id)) is None:
                        continue
                    existing = await self.mass.music.playlists.get_library_item_by_prov_id(
                        playlist_id, self.instance_id
                    )
                    if existing is not None:
                        if (
                            not existing.is_dynamic
                            and rules.preserve_source_order
                            and await self._supports_dynamic_album_feed(rules)
                        ):
                            await self._update_playlist_description(
                                existing.item_id,
                                existing.metadata.description,
                                is_dynamic=True,
                            )
                        continue
                    self.logger.info(
                        "Re-adding missing smart playlist '%s' to library", playlist_id
                    )
                    playlist = await self._build_playlist(playlist_id, rules)
                    await self.mass.music.playlists.add_item_to_library(playlist)
            except (MusicAssistantError, OperationalError, IntegrityError) as exc:
                self.logger.warning("Could not reconcile smart playlist %s: %s", playlist_id, exc)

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
        if not self._visible_to_caller(library_item):
            # a library id of a playlist the caller may not see resolves like an unknown id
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
        playlist.is_dynamic = rules.is_dynamic and (
            not rules.preserve_source_order or await self._supports_dynamic_album_feed(rules)
        )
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

    def _validate_rules(self, rules: SmartPlaylistRules) -> None:
        """Delegate to module-level validate_rules helper."""
        validate_rules(rules)

    async def _validate_source_playlists(self, rules: SmartPlaylistRules) -> None:
        """Check that selected playlists are available from the library."""
        if self._visible_folders(rules.source_folder_paths) != rules.source_folder_paths:
            raise InsufficientPermissions("A selected folder source is not available to this user")
        for uri in dict.fromkeys(rules.source_uris):
            media_type, provider, item_id = await parse_uri(uri)
            if media_type == MediaType.PLAYLIST:
                await self._source_library_playlist(
                    item_id, provider, preserve_source_order=rules.preserve_source_order
                )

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
            # a collaborator may change the rules, the description follows from that change
            with system_auth_context():
                await self.mass.music.playlists.update_item_in_library(
                    library_item_id, updated, overwrite=True
                )
        except (MusicAssistantError, OperationalError, IntegrityError) as exc:
            if is_dynamic is not None:
                raise
            self.logger.debug("Could not update description for %s: %s", library_item_id, exc)

    def _visible_to_caller(self, library_item: Playlist | None) -> bool:
        """Return whether the calling user may see the smart playlist of this library item."""
        return library_item is None or self.mass.music.playlists.visible_to_caller(library_item)

    async def _visible_library_sources(
        self, rules_list: list[SmartPlaylistRules]
    ) -> dict[MediaType, set[str]]:
        """Find the selected library tracks and albums visible to the current user."""
        library_sources: dict[MediaType, set[str]] = {}
        for rules in rules_list:
            for uri in rules.source_uris:
                await asyncio.sleep(0)
                media_type, provider, item_id = await parse_uri(uri)
                if provider == "library" and media_type in (MediaType.TRACK, MediaType.ALBUM):
                    library_sources.setdefault(media_type, set()).add(item_id)
        visible: dict[MediaType, set[str]] = {}
        for media_type, item_ids in library_sources.items():
            controller = self.mass.music.get_controller(media_type)
            items = await controller.get_library_items_by_query(
                limit=0,
                extra_query_parts=[f"{controller.db_table}.item_id IN :source_ids"],
                extra_query_params={"source_ids": tuple(item_ids)},
            )
            visible[media_type] = set()
            for item in items:
                await asyncio.sleep(0)
                if has_visible_source(self.mass, item.provider_mappings, get_current_user()):
                    visible[media_type].add(item.item_id)
        return visible

    async def _for_current_user(
        self,
        rules: SmartPlaylistRules,
        visible_library_sources: dict[MediaType, set[str]] | None = None,
    ) -> SmartPlaylistRules:
        """Return rules without sources and folders hidden from the current user."""
        visible_sources = rules.source_uris
        if get_current_user() is not None:
            if visible_library_sources is None:
                visible_library_sources = await self._visible_library_sources([rules])
            visible_sources = []
            for uri in rules.source_uris:
                await asyncio.sleep(0)
                try:
                    media_type, provider, item_id = await parse_uri(uri)
                    if media_type == MediaType.PLAYLIST:
                        await self._source_library_playlist(item_id, provider)
                    elif provider == "library" and media_type in visible_library_sources:
                        if item_id not in visible_library_sources[media_type]:
                            continue
                    elif provider == "library":
                        await self.mass.music.get_item_by_uri(uri)
                    else:
                        self.mass.music.resolve_visible_provider(provider)
                except (
                    InsufficientPermissions,
                    MediaNotFoundError,
                    ProviderUnavailableError,
                    UnsupportedFeaturedException,
                ):
                    continue
                visible_sources.append(uri)
        return dc_replace(
            rules,
            folder_paths=self._visible_folders(rules.folder_paths),
            source_folder_paths=self._visible_folders(rules.source_folder_paths),
            source_uris=visible_sources,
            source_names={
                uri: name for uri, name in rules.source_names.items() if uri in visible_sources
            },
        )

    async def _missing_source_uris(self, uris: list[str]) -> set[str]:
        """Find sources confirmed absent from the library without exposing hidden items."""
        missing: set[str] = set()
        for uri in dict.fromkeys(uris):
            media_type, provider, item_id = await parse_uri(uri)
            if provider != "library":
                if media_type != MediaType.PLAYLIST:
                    continue
                try:
                    self.mass.music.resolve_visible_provider(provider, strict=True)
                except InsufficientPermissions, ProviderUnavailableError:
                    continue
            with system_auth_context():
                item = await self.mass.music.get_controller(media_type).get_library_item_by_prov_id(
                    item_id, provider
                )
            if item is None:
                missing.add(uri)
        return missing

    async def _supports_dynamic_album_feed(self, rules: SmartPlaylistRules) -> bool:
        """Check whether complete-album playback preserves the rules' meaning."""
        if (
            not rules.is_dynamic
            or not rules.source_uris
            or rules.source_folder_paths
            or self._has_track_filters(rules)
        ):
            return False
        for uri in dict.fromkeys(rules.source_uris):
            await asyncio.sleep(0)
            media_type, _provider, _item_id = await parse_uri(uri)
            if media_type != MediaType.ALBUM:
                return False
        return True

    def _has_track_filters(self, rules: SmartPlaylistRules) -> bool:
        """Return whether selected albums would need per-track filtering."""
        return any(
            (
                rules.all_seed_uris(),
                rules.genre_ids,
                rules.artist_ids,
                rules.album_ids,
                rules.folder_paths,
                rules.favorites_only,
                rules.exclude_favorites,
                rules.min_popularity is not None,
                rules.year_from is not None,
                rules.year_to is not None,
                rules.excluded_artist_ids,
                rules.excluded_album_ids,
                rules.excluded_track_uris,
                rules.excluded_genre_ids,
                rules.album_types,
                rules.excluded_album_types,
                rules.explicit is not None,
                rules.min_duration is not None,
                rules.max_duration is not None,
                rules.last_played_before_value is not None,
                rules.last_played_before_unit is not None,
            )
        )

    def _next_dynamic_album_source_uri(
        self, playlist_id: str, user_id: str | None, source_uris: list[str]
    ) -> str:
        """Select albums in a shuffled cycle so refills do not immediately repeat one."""
        key = (playlist_id, user_id)
        source_order = tuple(source_uris)
        previous_sources, remaining = self._dynamic_album_feed_orders.get(key, ((), []))
        if previous_sources != source_order or not remaining:
            remaining = list(source_uris)
            random.shuffle(remaining)
        uri = remaining.pop()
        self._dynamic_album_feed_orders[key] = (source_order, remaining)
        return uri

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
                    is_dynamic=rules.is_dynamic
                    and (
                        not rules.preserve_source_order
                        or await self._supports_dynamic_album_feed(rules)
                    ),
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
