"""All logic for metadata retrieval."""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import threading
from collections import OrderedDict
from copy import copy
from dataclasses import dataclass, replace
from time import time
from typing import TYPE_CHECKING, Any, cast
from uuid import NAMESPACE_URL, uuid5

import aiohttp
from music_assistant_models.auth import Scope
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    EventType,
    ExternalID,
    MediaType,
    ProviderFeature,
    ProviderType,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import (
    Album,
    Artist,
    BrowseFolder,
    MediaItemLyrics,
    MediaItemMetadata,
    Track,
)

from music_assistant.constants import (
    CONF_LANGUAGE,
    CONF_PROVIDERS,
    DB_TABLE_ALBUM_ARTISTS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_EXTERNAL_ID_LOOKUP,
    DB_TABLE_PLAYLISTS,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.controllers.tasks.context import (
    report_current_task_failure,
    update_current_task_progress,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.api import api_command
from music_assistant.helpers.images import cleanup_thumb_cache
from music_assistant.helpers.lyrics import TrackLyrics, extract_lrc_lyrics, normalize_lrc_lyrics
from music_assistant.helpers.util import try_parse_int
from music_assistant.models.core_controller import CoreController
from music_assistant.models.music_provider import MusicProvider

from .constants import (
    CONF_ENABLE_ONLINE_METADATA,
    CONF_ENABLE_RADIO_METADATA_LOOKUP,
    CONF_LANGUAGE_CHANGED,
    CONF_LINK_PROVIDERS_VIA_MUSICBRAINZ,
    CONF_MUSICBRAINZ_LINKED_DOMAINS,
    CONF_PREFER_LOCAL_GENRES,
    CONF_THUMB_CACHE_MAX_SIZE,
    DEFAULT_LANGUAGE,
    DEFAULT_THUMB_CACHE_MAX_SIZE_MB,
    LOCALES,
    METADATA_LOOKUP_TASK_ID_PREFIX,
    METADATA_SCAN_BATCH_SIZE,
    MISSING_METADATA_SCAN_BATCH_SIZE,
    MISSING_METADATA_SCAN_TASK_ID,
    MUSICBRAINZ_LINK_AWAY_MARGIN,
    MUSICBRAINZ_LINK_BATCH_SIZE,
    MUSICBRAINZ_LINK_DOMAINS,
    MUSICBRAINZ_LINK_ITEM_INTERVAL,
    MUSICBRAINZ_LINK_ITEM_TIMEOUT,
    MUSICBRAINZ_LINK_SYNC_DELAY,
    MUSICBRAINZ_LINK_TASK_ID,
    MUSICBRAINZ_RELINK_TASK_ID_PREFIX,
    PLAYLIST_METADATA_SCAN_TASK_ID,
    REFRESH_INTERVAL,
    THUMB_CACHE_CLEANUP_TASK_ID,
)
from .enrichment import MetadataEnrichmentMixin
from .images import ImageProxyMixin
from .radio import RadioArtworkMixin

if TYPE_CHECKING:
    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.media_items import Audiobook, MediaItemType, Playlist, Podcast

    from music_assistant import MusicAssistant
    from music_assistant.controllers.music.media.base import MediaControllerBase
    from music_assistant.helpers.json import SerializableType
    from music_assistant.models.metadata_provider import MetadataProvider

# the errors one item of a maintenance scan may fail with without ending the scan
_SCAN_ITEM_ERRORS = (MusicAssistantError, aiohttp.ClientError, TimeoutError)


@dataclass(frozen=True, slots=True)
class _LinkPhase:
    """One selection of library items a MusicBrainz link run works through."""

    name: str
    controller: MediaControllerBase[Any]
    table: str
    query: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _LinkedProvider:
    """
    A music provider MusicBrainz links to, and when it missed lookups.

    :param seen: Items looked up until this time lack its links.
    :param away_from: Items looked up from this time on lack them too, None without an outage.
    :param away_until: When the outage ended, None while it lasts.
    """

    seen: int
    away_from: int | None = None
    away_until: int | None = None

    @property
    def is_away(self) -> bool:
        """Return whether the provider was not available at the last link run."""
        return self.away_from is not None and self.away_until is None

    def missed(self, looked_up: int | None) -> bool:
        """Return whether the provider missed a lookup at the given time, None for no lookup."""
        # an id taken from tags or a local server leaves the marker unset: never linked at all
        if looked_up is None or looked_up <= self.seen:
            return True
        if self.away_from is None or self.away_until is None:
            return False
        return self.away_from <= looked_up <= self.away_until

    def query_params(self, domain: str) -> dict[str, str | int | None]:
        """Return the parameters of :func:`_relink_query` for the provider."""
        return {
            "domain": domain,
            "seen": self.seen,
            "away_from": self.away_from,
            "away_until": self.away_until,
        }

    def to_entry(self, domain: str) -> str:
        """Return the provider as stored in the config, which has no value type for a map."""
        dates = (self.seen, self.away_from, self.away_until)
        return ":".join([domain, *(str(date) for date in dates if date is not None)])


class MetaDataController(
    ImageProxyMixin, RadioArtworkMixin, MetadataEnrichmentMixin, CoreController
):
    """Controller that handles metadata retrieval and management for media items."""

    domain: str = "metadata"
    config: CoreConfig

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        self.cache = self.mass.cache
        self._pref_lang: str | None = None
        self.manifest.name = "Metadata controller"
        self.manifest.description = (
            "Music Assistant's core controller which handles all metadata for music."
        )
        self.manifest.icon = "book-information-variant"
        # image-id bookkeeping, all bounded by _IMAGE_ID_LRU_MAX and sharing the
        # same key/id string objects so the combined footprint stays small:
        # - _image_id_forward: (provider, path) -> image_id memo so serializing a
        #   known image skips the sha256 and the lock entirely. Read lock-free
        #   (single dict lookup is atomic), mutated only while holding the lock.
        # - _image_id_lru: image_id -> (provider, path). Write-through hot cache
        #   in front of the cache controller so that resolving an image by id
        #   never blocks on sqlite if the URL was generated recently.
        # - _image_id_persisted: image_id -> epoch of the last persist to the
        #   cache db, so repeat encounters skip the sqlite write.
        # The lock is needed because compute_image_id() runs from the executor
        # thread during outbound websocket serialization.
        self._image_id_forward: dict[tuple[str, str], str] = {}
        self._image_id_lru: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._image_id_persisted: dict[str, float] = {}
        self._image_id_lock = threading.Lock()
        # corrupt metadata rows found by the last scan pass, per table, for diagnostics
        self._corrupt_metadata_rows: dict[str, list[dict[str, str | int]]] = {}
        # what the last MusicBrainz link run did, for diagnostics
        self._musicbrainz_link_summary: dict[str, SerializableType] | None = None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return all Config Entries for this core module (if any)."""
        return (
            # deliberately without a default_value: only values differing from the entry default
            # are persisted, so declaring one would make a chosen DEFAULT_LANGUAGE
            # indistinguishable from "never chosen". The locale property applies it on read.
            ConfigEntry(
                key=CONF_LANGUAGE,
                type=ConfigEntryType.STRING,
                required=False,
                options=[ConfigValueOption(key, title=value) for key, value in LOCALES.items()],
            ),
            ConfigEntry(
                key=CONF_ENABLE_ONLINE_METADATA,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=True,
            ),
            ConfigEntry(
                key=CONF_LINK_PROVIDERS_VIA_MUSICBRAINZ,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=True,
                advanced=True,
            ),
            # state of the MusicBrainz link run; declared so a config save carries it over
            ConfigEntry(
                key=CONF_MUSICBRAINZ_LINKED_DOMAINS,
                type=ConfigEntryType.STRING,
                required=False,
                multi_value=True,
                hidden=True,
            ),
            # when the preferred language last changed; declared so a config save carries it over
            ConfigEntry(
                key=CONF_LANGUAGE_CHANGED,
                type=ConfigEntryType.INTEGER,
                required=False,
                default_value=0,
                hidden=True,
            ),
            ConfigEntry(
                key=CONF_PREFER_LOCAL_GENRES,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=False,
            ),
            ConfigEntry(
                key=CONF_ENABLE_RADIO_METADATA_LOOKUP,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=True,
            ),
            ConfigEntry(
                key=CONF_THUMB_CACHE_MAX_SIZE,
                type=ConfigEntryType.INTEGER,
                required=False,
                default_value=DEFAULT_THUMB_CACHE_MAX_SIZE_MB,
                range=(50, 5000),
            ),
        )

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""
        self.config = config
        if not self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            # silence PIL logger
            logging.getLogger("PIL").setLevel(logging.WARNING)

    async def post_setup(self) -> None:
        """Handle logic after all core controllers have been set up."""
        # canonical opaque-id endpoint, served by both the public webserver
        # and the streams server (the latter is what player metadata URLs hit)
        self.mass.streams.register_dynamic_route("/imageproxy/*", self.handle_imageproxy)
        self.mass.webserver.register_dynamic_route("/imageproxy/*", self.handle_imageproxy)
        self._register_maintenance_tasks()
        self.mass.subscribe(self._on_music_sync_completed, EventType.MUSIC_SYNC_COMPLETED)

    async def close(self) -> None:
        """Handle logic on server stop."""
        self.mass.streams.unregister_dynamic_route("/imageproxy/*")
        self.mass.webserver.unregister_dynamic_route("/imageproxy/*")

    async def update_config(self, config: CoreConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        previous_locale = str(self.config.get_value(CONF_LANGUAGE) or DEFAULT_LANGUAGE)
        await super().update_config(config, changed_keys)
        if f"values/{CONF_LANGUAGE}" in changed_keys:
            self._note_language_change(previous_locale)

    @property
    def providers(self) -> list[MetadataProvider]:
        """Return all loaded/running MetadataProviders."""
        return sorted(
            cast("list[MetadataProvider]", self.mass.get_providers(ProviderType.METADATA)),
            key=lambda p: p.priority,
        )

    @property
    def preferred_language(self) -> str:
        """Return preferred language for metadata (as 2 letter language code 'en')."""
        return self.locale.split("_")[0]

    @property
    def locale(self) -> str:
        """Return preferred language for metadata (as full locale code 'en_EN')."""
        value = self.mass.config.get_raw_core_config_value(
            self.domain, CONF_LANGUAGE, DEFAULT_LANGUAGE
        )
        return str(value)

    @property
    def language_changed(self) -> int:
        """Return when the preferred language last changed (epoch seconds, 0 if never)."""
        return int(
            self.mass.config.get_raw_core_config_value(self.domain, CONF_LANGUAGE_CHANGED, 0) or 0
        )

    @property
    def link_providers_via_musicbrainz(self) -> bool:
        """Whether library items are linked to the other music providers through MusicBrainz."""
        return bool(self.config.get_value(CONF_LINK_PROVIDERS_VIA_MUSICBRAINZ))

    @api_command("metadata/set_default_preferred_language", required_scope=Scope.CONFIG_CORE_WRITE)
    def set_default_preferred_language(self, lang: str) -> None:
        """
        Set the default preferred language.

        Reasoning behind this is that the backend can not make a wise choice for the default,
        so relies on some external source that knows better to set this info, like the frontend
        or a streaming provider.
        Can only be set once (by this call or the user).
        """
        if self.mass.config.get_raw_core_config_value(self.domain, CONF_LANGUAGE):
            return  # already set
        self.set_preferred_language(lang)

    @api_command("metadata/set_preferred_language", required_scope=Scope.LIBRARY_MANAGE)
    def set_preferred_language(self, lang: str) -> None:
        """
        Set the preferred language.

        Note that this will not modify any existing metadata,
        but will be used for future lookups.
        """
        # prefer exact match
        if lang in LOCALES:
            self._store_language(lang)
            return
        # try strict matching on either locale code or region
        lang = lang.lower().replace("-", "_")
        for locale_code, lang_name in LOCALES.items():
            if lang in (locale_code.lower(), lang_name.lower()):
                self._store_language(locale_code)
                return
        # attempt loose match on language code or region code
        for lang_part in (lang[:2], lang[:-2]):
            for locale_code in tuple(LOCALES):
                language_code, region_code = locale_code.lower().split("_", 1)
                if lang_part in (language_code, region_code):
                    self._store_language(locale_code)
                    return
        # if we reach this point, we couldn't match the language
        self.logger.warning("%s is not a valid language", lang)

    @api_command("metadata/update_metadata", required_scope=Scope.LIBRARY_MANAGE)
    async def update_metadata(
        self, item: str | MediaItemType, force_refresh: bool = False
    ) -> MediaItemType | None:
        """
        Get/update extra/enhanced metadata for/on given MediaItem.

        :param item: The library item, or its uri.
        :param force_refresh: Refresh the metadata even if it was refreshed recently.
        :return: The item, or None when the item given by its uri is no longer in the library.
        """
        # the refresh fills the household's library item from all its sources
        with system_auth_context():
            # an item given by its uri is read once it is its turn, as it may change meanwhile
            async with self.cache.handle_refresh(force_refresh):
                if isinstance(item, str):
                    try:
                        retrieved_item = await self.mass.music.get_item_by_uri(item)
                    except MediaNotFoundError:
                        # a library item can be removed, or merged into another, while its
                        # update waits
                        if not item.startswith("library://"):
                            raise
                        self.logger.debug("%s was removed from the library, skipping", item)
                        return None
                    if isinstance(retrieved_item, BrowseFolder):
                        raise TypeError("Cannot update metadata on a BrowseFolder item.")
                    item = retrieved_item

            if item.provider != "library":
                # this shouldn't happen but just in case.
                raise RuntimeError("Metadata can only be updated for library items")

            try:
                if item.media_type == MediaType.ARTIST:
                    await self._update_artist_metadata(
                        cast("Artist", item), force_refresh=force_refresh
                    )
                    item = await self.mass.music.artists.get_merged_library_item(
                        cast("Artist", item)
                    )
                if item.media_type == MediaType.ALBUM:
                    await self._update_album_metadata(
                        cast("Album", item), force_refresh=force_refresh
                    )
                if item.media_type == MediaType.TRACK:
                    await self._update_track_metadata(
                        cast("Track", item), force_refresh=force_refresh
                    )
                if item.media_type == MediaType.PLAYLIST:
                    await self._update_playlist_metadata(
                        cast("Playlist", item), force_refresh=force_refresh
                    )
                if item.media_type == MediaType.AUDIOBOOK:
                    await self._update_audiobook_metadata(
                        cast("Audiobook", item), force_refresh=force_refresh
                    )
                if item.media_type == MediaType.PODCAST:
                    await self._update_podcast_metadata(
                        cast("Podcast", item), force_refresh=force_refresh
                    )
            except MediaNotFoundError:
                # the item can be removed from the library, or merged into another, while its
                # update runs
                if await self._in_library(item):
                    raise
                self.logger.debug(
                    "%s %s was removed from the library, skipping",
                    item.media_type.value,
                    item.name,
                )
        return item

    def schedule_update_metadata(self, item: MediaItemType) -> None:
        """
        Schedule metadata update for given MediaItem.

        Only an item in the library is updated. An artist whose metadata is up to date is
        linked to the music providers loaded since it was last looked up on MusicBrainz instead.
        """
        if item.provider != "library":
            # this shouldn't happen but just in case.
            return
        if not any(mapping.in_library for mapping in item.provider_mappings):
            # a row outside the library, such as an album stored for a lookup or kept for a
            # library track, is not worth the lookups an update makes
            return
        last_refresh = item.metadata.last_refresh or 0
        needs_update = (time() - last_refresh) > REFRESH_INTERVAL or (
            item.media_type in (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK)
            and self._description_language_outdated(item.metadata)
        )
        if not needs_update:
            if isinstance(item, Artist):
                self._schedule_musicbrainz_relink(item)
            return
        assert item.uri is not None
        uri = item.uri
        task_id = self._get_metadata_lookup_task_id(uri)

        self.mass.tasks.run_background_task(
            task_id=task_id,
            name=f"Update metadata for {item.name}",
            # the item is read again when the task runs, as it may have changed meanwhile
            handler=lambda: self.update_metadata(uri),
            translation_key="update_metadata",
            translation_args=[item.name],
            translation_owner=self.translation_owner,
            # the user opened the item, so it goes ahead of other background work
            priority=True,
            metadata={
                "task_domain": "metadata_lookup",
                "item_uri": uri,
            },
        )

    async def link_item_to_musicbrainz(self, item: Artist | Album | Track) -> None:
        """
        Identify a library item on MusicBrainz and link it to the music providers known there.

        Only the item's identifiers and provider links are filled in; the full metadata
        refresh is left to :meth:`update_metadata`.

        :param item: The library artist, album or track.
        """
        if isinstance(item, Artist):
            merge_mbid: str | None = None
            reliable = bool(item.mbid)
            if not item.mbid and (found := await self._get_artist_mbid(item)):
                item.mbid, by_name = found
                merge_mbid = None if by_name else item.mbid
                reliable = not by_name
            looked_up_mbid = item.mbid
            await self._link_artist_to_musicbrainz(item, follow_merged=reliable)
            if looked_up_mbid and item.mbid != looked_up_mbid:
                # the id an artist merged on MusicBrainz led to is as reliable as the old one
                merge_mbid = item.mbid
            await self.mass.music.artists.update_item_in_library(item.item_id, item)
            # an id a name search found may belong to a namesake, so only a reliable one merges
            if merge_mbid:
                await self.mass.music.artists.merge_library_artists_by_mbid(
                    int(item.item_id), merge_mbid
                )
        elif isinstance(item, Album):
            await self._link_album_to_musicbrainz(item)
            await self.mass.music.albums.update_item_in_library(item.item_id, item)
        else:
            await self._link_track_to_musicbrainz(item)
            await self.mass.music.tracks.update_item_in_library(item.item_id, item)

    @api_command(
        "metadata/get_track_lyrics", required_scope=Scope.LIBRARY_READ, allow_impersonation=True
    )
    async def get_track_lyrics(
        self,
        track: Track,
    ) -> tuple[str | None, str | None]:
        """
        Get lyrics for given track from metadata providers.

        Returns a tuple of (lyrics, lrc_lyrics) if found.
        """
        lyrics = await self._get_track_lyrics(track)
        # on-demand lookups are not stored in the library db, so normalize on the way out
        # promoting LRC formatted text stored in the plain lyrics tag
        return lyrics.plain, normalize_lrc_lyrics(lyrics.lrc or extract_lrc_lyrics(lyrics.plain))

    @api_command(
        "metadata/get_track_word_lyrics",
        required_scope=Scope.LIBRARY_READ,
        allow_impersonation=True,
    )
    async def get_track_word_lyrics(self, track: Track) -> list[MediaItemLyrics] | None:
        """
        Get word-level lyrics for given track from metadata providers.

        Returns one entry per kind of lyrics (such as the main lyrics or a translation),
        or None if no word-level lyrics were found.

        :param track: The track to get the word-level lyrics for.
        """
        return (await self._get_track_lyrics(track)).word

    async def get_diagnostics(self) -> dict[str, SerializableType] | None:
        """Return diagnostics info for this controller to include in diagnostics reports."""
        diagnostics: dict[str, SerializableType] = {
            "musicbrainz_link": {
                "last_run": self._musicbrainz_link_summary,
                "pending": await self._pending_musicbrainz_link_counts(),
            }
        }
        if self._corrupt_metadata_rows:
            diagnostics["corrupt_metadata_rows"] = cast(
                "SerializableType", self._corrupt_metadata_rows
            )
        return diagnostics

    async def _get_track_lyrics(
        self,
        track: Track,
    ) -> TrackLyrics:
        """Look up plain, line-synced and word-level lyrics for the given track."""
        has_timed, lyrics = self._select_track_lyrics(track.metadata, TrackLyrics())
        if has_timed:
            return lyrics

        if track.provider == "library":
            # the stored item is refreshed, never the caller's copy of it; the refresh fills
            # the household's library item from all its sources, so it runs as the server
            track = await self.mass.music.tracks.get(
                track.item_id, "library", allow_update_metadata=False
            )
            _, lyrics = self._select_track_lyrics(track.metadata, TrackLyrics())
            if lyrics.plain or lyrics.lrc or lyrics.word:
                for mapping in track.provider_mappings:
                    source = self.mass.get_provider(
                        mapping.provider_instance, provider_type=MusicProvider
                    )
                    if source and not source.is_streaming_provider:
                        return lyrics
            with system_auth_context():
                await self._update_track_metadata(track, force_refresh=False)
            _, lyrics = self._select_track_lyrics(track.metadata, TrackLyrics())
            return lyrics

        # prefer lyrics from the track's own provider
        full_track = track
        track_provider = self.mass.music.get_visible_provider(track.provider)
        if (
            isinstance(track_provider, MusicProvider)
            and not track_provider.is_streaming_provider
            and lyrics[0]
        ):
            # lyrics from the user's own files are the final word
            return lyrics
        if (
            isinstance(track_provider, MusicProvider)
            and ProviderFeature.LYRICS in track_provider.supported_features
        ):
            full_track = await self.mass.music.tracks.get_provider_item(
                track.item_id, track.provider
            )
            has_timed, lyrics = self._select_track_lyrics(full_track.metadata, lyrics)
            if has_timed or (not track_provider.is_streaming_provider and lyrics.plain):
                return lyrics

        # fallback to other metadata providers
        for provider in self.providers:
            if ProviderFeature.LYRICS not in provider.supported_features:
                continue
            try:
                lookup_track = copy(full_track)
                lookup_track.metadata = replace(full_track.metadata, lyrics=lyrics[0])
                metadata = await provider.get_track_metadata(lookup_track)
            except Exception as err:
                # a provider failure must not abort the lookup — skip to the next provider
                self.logger.warning(
                    "Error fetching lyrics for %s from provider %s: %s",
                    track.name,
                    provider.name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
                continue
            has_timed, lyrics = self._select_track_lyrics(metadata, lyrics)
            if has_timed:
                return lyrics
        return lyrics

    def _register_maintenance_tasks(self) -> None:
        """Register the recurring metadata maintenance background tasks."""
        # Spread across the full day so instances don't all hit the shared MusicBrainz mirror at once
        utc_hour, utc_minute = divmod(random.randint(0, 24 * 60 - 1), 60)  # noqa: S311 - spreads the schedule
        desired_schedule = TaskSchedule.daily(hour=utc_hour, minute=utc_minute)
        self.mass.tasks.register_scheduled_task(
            task_id=MISSING_METADATA_SCAN_TASK_ID,
            name="Scan missing metadata",
            handler=self._scan_missing_metadata,
            schedule=TaskSchedule.hourly(),
            # an hourly run counts from the server start, so a random first run keeps
            # installs that restart together (e.g. after an update) apart
            initial_delay=random.uniform(0, 3600),  # noqa: S311 - spreads the schedule
            translation_key="scan_missing_metadata",
            translation_owner=self.translation_owner,
            # the task domain keeps its historical artist-only name along with the task id
            metadata={"task_domain": "metadata_missing_artist_metadata_scan"},
            allow_retry=True,
        )
        self.mass.tasks.register_scheduled_task(
            task_id=PLAYLIST_METADATA_SCAN_TASK_ID,
            name="Refresh playlist metadata",
            handler=self._refresh_playlist_metadata_batch,
            schedule=desired_schedule,
            translation_key="refresh_playlist_metadata",
            translation_owner=self.translation_owner,
            metadata={"task_domain": "metadata_playlist_metadata_scan"},
            allow_retry=True,
        )
        self.mass.tasks.register_scheduled_task(
            task_id=THUMB_CACHE_CLEANUP_TASK_ID,
            name="Cleanup thumbnail cache",
            handler=self._cleanup_thumb_cache,
            schedule=desired_schedule,
            translation_key="cleanup_thumbnail_cache",
            translation_owner=self.translation_owner,
            metadata={"task_domain": "metadata_thumb_cache_cleanup"},
            allow_retry=True,
        )
        # bounded to a small batch per run and paced, so it can run hourly
        self.mass.tasks.register_scheduled_task(
            task_id=MUSICBRAINZ_LINK_TASK_ID,
            name="Link library to MusicBrainz",
            handler=self._link_library_to_musicbrainz,
            schedule=TaskSchedule.hourly(),
            translation_key="link_library_to_musicbrainz",
            translation_owner=self.translation_owner,
            metadata={"task_domain": "metadata_musicbrainz_link"},
            allow_retry=True,
        )

    def _on_music_sync_completed(self, _event: MassEvent) -> None:
        """Queue the MusicBrainz link run for what a library sync has just added."""
        # a run already pending or running is not queued twice; the hourly schedule
        # covers whatever such a run misses
        self.mass.call_later(
            MUSICBRAINZ_LINK_SYNC_DELAY,
            self.mass.tasks.run_task,
            MUSICBRAINZ_LINK_TASK_ID,
            task_id=f"{MUSICBRAINZ_LINK_TASK_ID}_after_sync",
        )

    def _store_language(self, locale_code: str) -> None:
        """Store the preferred language, noting when it changes."""
        previous_locale = self.locale
        self.mass.config.set_raw_core_config_value(self.domain, CONF_LANGUAGE, locale_code)
        self._note_language_change(previous_locale)

    def _note_language_change(self, previous_locale: str) -> None:
        """Store that the preferred language changed now, if it differs from the previous one."""
        if previous_locale.split("_", maxsplit=1)[0] != self.preferred_language:
            self.mass.config.set_raw_core_config_value(
                self.domain, CONF_LANGUAGE_CHANGED, int(time())
            )

    @staticmethod
    def _get_metadata_lookup_task_id(uri: str) -> str:
        """Return deterministic task id for a metadata lookup."""
        return f"{METADATA_LOOKUP_TASK_ID_PREFIX}_{uuid5(NAMESPACE_URL, uri).hex}"

    async def _scan_missing_metadata(self) -> None:
        """Collect the metadata of a batch of artists and albums without images, never refreshed."""
        update_current_task_progress_text("Searching for artists and albums without images")
        artists = await self._get_scan_batch(
            self.mass.music.artists,
            DB_TABLE_ARTISTS,
            _missing_images_query(DB_TABLE_ARTISTS),
            limit=MISSING_METADATA_SCAN_BATCH_SIZE,
        )
        albums = await self._get_scan_batch(
            self.mass.music.albums,
            DB_TABLE_ALBUMS,
            _missing_images_query(DB_TABLE_ALBUMS),
            limit=MISSING_METADATA_SCAN_BATCH_SIZE,
        )
        items: list[Artist | Album] = [*artists, *albums]
        if not items:
            update_current_task_progress_text("No artists or albums without images found")
            return
        skipped = 0
        for index, item in enumerate(items, 1):
            feature = (
                ProviderFeature.ARTIST_METADATA
                if isinstance(item, Artist)
                else ProviderFeature.ALBUM_METADATA
            )
            if self._metadata_rate_limited(feature):
                # the item stays never-refreshed, so the next run selects it again
                skipped += 1
                continue
            try:
                update_current_task_progress_from_index(
                    index,
                    len(items),
                    f"Refreshing metadata for {item.media_type.value} {index}/{len(items)}: "
                    f"{item.name}",
                )
                if isinstance(item, Artist):
                    await self._update_artist_metadata(item, force_refresh=False)
                else:
                    await self._update_album_metadata(item, force_refresh=False)
            except Exception as err:
                report_current_task_failure(f"{item.name}: {err}")
                self.logger.warning(
                    "Error while updating metadata for %s %s: %s",
                    item.media_type.value,
                    item.name,
                    str(err),
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
        summary = f"Processed {len(items) - skipped} item(s)"
        if skipped:
            summary += f", skipped {skipped} while a metadata provider is rate limiting"
            self.logger.debug("Missing metadata scan: %s", summary)
        update_current_task_progress(100, summary)

    async def _refresh_playlist_metadata_batch(self) -> None:
        """Refresh metadata for a small batch of library playlists."""
        update_current_task_progress_text("Searching for playlists needing metadata refresh")
        refresh_before = int(time() - REFRESH_INTERVAL)
        query = (
            f"{DB_TABLE_PLAYLISTS}.is_dynamic = 0 AND ("
            f"json_extract({DB_TABLE_PLAYLISTS}.metadata,'$.last_refresh') ISNULL "
            f"OR json_extract({DB_TABLE_PLAYLISTS}.metadata,'$.last_refresh') < {refresh_before})"
        )
        playlists = await self._get_scan_batch(self.mass.music.playlists, DB_TABLE_PLAYLISTS, query)
        if not playlists:
            update_current_task_progress_text("No playlists require metadata refresh")
            return
        for index, playlist in enumerate(playlists, 1):
            try:
                update_current_task_progress_from_index(
                    index,
                    len(playlists),
                    f"Refreshing playlist metadata {index}/{len(playlists)}: {playlist.name}",
                )
                await self._update_playlist_metadata(playlist, force_refresh=False)
            except Exception as err:
                report_current_task_failure(f"{playlist.name}: {err}")
                self.logger.warning(
                    "Error while refreshing playlist metadata for %s: %s",
                    playlist.name,
                    str(err),
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
        update_current_task_progress(100, f"Processed {len(playlists)} playlist(s)")

    async def _cleanup_thumb_cache(self) -> None:
        """Remove oldest thumbnails when the cache folder exceeds the configured limit."""
        max_size_mb = (
            try_parse_int(
                self.config.get_value(CONF_THUMB_CACHE_MAX_SIZE), DEFAULT_THUMB_CACHE_MAX_SIZE_MB
            )
            or DEFAULT_THUMB_CACHE_MAX_SIZE_MB
        )
        removed = await cleanup_thumb_cache(self.mass.cache_path, max_size_mb * 1024 * 1024)
        if removed:
            self.logger.debug("Thumbnail cache cleanup: removed %s file(s)", removed)

    async def _link_library_to_musicbrainz(self) -> None:
        """Identify a batch of library items on MusicBrainz and link them to the music providers."""
        if (musicbrainz := self.musicbrainz) is None:
            update_current_task_progress_text("The MusicBrainz provider is not loaded")
            self.logger.debug(
                "MusicBrainz link run skipped, the MusicBrainz provider is not loaded"
            )
            return
        if not self.link_providers_via_musicbrainz:
            update_current_task_progress_text("Linking through MusicBrainz is disabled")
            self.logger.debug(
                "MusicBrainz link run skipped, linking through MusicBrainz is disabled"
            )
            return
        if sync_tasks := self.mass.music.active_sync_tasks:
            # a sync is still adding items and their mappings, so the run waits for the
            # completed sync to queue it again
            update_current_task_progress_text("Waiting for music sync completion")
            self.logger.debug(
                "MusicBrainz link run skipped, %d music sync task(s) pending or running",
                len(sync_tasks),
            )
            return
        linked_domains = await self._refresh_musicbrainz_linked_domains()
        processed: dict[str, int] = {}
        linked = not_found = failed = 0
        rate_limited = False
        budget = MUSICBRAINZ_LINK_BATCH_SIZE
        for phase in self._musicbrainz_link_phases(linked_domains):
            if budget <= 0 or rate_limited:
                break
            update_current_task_progress_text(f"Searching for {phase.name}")
            items: list[Artist | Album | Track] = await self._get_scan_batch(
                phase.controller,
                phase.table,
                phase.query,
                phase.params,
                limit=budget,
                sort_field=SortField.TIMESTAMP_ADDED,
                sort_direction=SortDirection.DESC,
                in_library_only=False,
            )
            for item in items:
                if musicbrainz.rate_limited:
                    # the pacing already keeps this run within the limit, so a cooldown
                    # means the mirror is busy: leave the rest to the next run
                    update_current_task_progress_text(
                        "MusicBrainz is rate limiting, resuming next run"
                    )
                    rate_limited = True
                    break
                if not await self._in_library(item):
                    # an earlier item of this run may have merged it into another library item
                    self.logger.debug(
                        "Skipping %s %s, it left the library earlier in this run",
                        item.media_type.value,
                        item.name,
                    )
                    continue
                if processed:
                    # the pause between two items, so the run's first one starts right away
                    await asyncio.sleep(MUSICBRAINZ_LINK_ITEM_INTERVAL)
                update_current_task_progress_from_index(
                    MUSICBRAINZ_LINK_BATCH_SIZE - budget + 1,
                    MUSICBRAINZ_LINK_BATCH_SIZE,
                    f"Identifying {item.media_type.value} on MusicBrainz: {item.name}",
                )
                mapping_count = len(item.provider_mappings)
                try:
                    async with asyncio.timeout(MUSICBRAINZ_LINK_ITEM_TIMEOUT):
                        await self.link_item_to_musicbrainz(item)
                except _SCAN_ITEM_ERRORS as err:
                    failed += 1
                    report_current_task_failure(f"{item.name}: {err}")
                    self.logger.warning(
                        "Error while identifying %s %s on MusicBrainz: %s",
                        item.media_type.value,
                        item.name,
                        str(err),
                        exc_info=err if self.logger.isEnabledFor(10) else None,
                    )
                else:
                    if item.metadata.last_musicbrainz_lookup is None:
                        # the identity step logged why it gave up and left the marker unset,
                        # so the item heads the selection again next run
                        failed += 1
                        report_current_task_failure(f"{item.name}: lookup failed")
                    else:
                        linked += len(item.provider_mappings) > mapping_count
                        not_found += item.mbid is None
                processed[phase.name] = processed.get(phase.name, 0) + 1
                budget -= 1
        self._musicbrainz_link_summary = {
            "finished_at": int(time()),
            "processed": cast("SerializableType", processed),
            "linked": linked,
            "not_found": not_found,
            "failed": failed,
            "stopped_on_rate_limit": rate_limited,
        }
        self.logger.debug(
            "MusicBrainz link run processed %s, linked %d, not found %d, failed %d%s",
            ", ".join(f"{count} {name}" for name, count in processed.items()) or "nothing",
            linked,
            not_found,
            failed,
            ", stopped on rate limit" if rate_limited else "",
        )
        update_current_task_progress(100, f"Processed {sum(processed.values())} item(s)")

    def _musicbrainz_link_phases(
        self, linked_domains: dict[str, _LinkedProvider]
    ) -> list[_LinkPhase]:
        """
        Return the selections a MusicBrainz link run works through, in order.

        :param linked_domains: The linked music providers, by domain.
        """
        albums, artists = self.mass.music.albums, self.mass.music.artists
        phases = [
            _LinkPhase(
                "albums",
                albums,
                DB_TABLE_ALBUMS,
                _albums_to_identify_query(),
                {"stale": int(time() - REFRESH_INTERVAL)},
            ),
            _LinkPhase("artists", artists, DB_TABLE_ARTISTS, _artists_to_identify_query(), {}),
            _LinkPhase(
                "tracks", self.mass.music.tracks, DB_TABLE_TRACKS, _tracks_to_identify_query(), {}
            ),
        ]
        # an item looked up while a provider was not available still lacks its (cached) links
        for domain, provider in linked_domains.items():
            params = provider.query_params(domain)
            phases.append(
                _LinkPhase(
                    f"albums missing {domain}",
                    albums,
                    DB_TABLE_ALBUMS,
                    _relink_query(DB_TABLE_ALBUMS, MediaType.ALBUM, ExternalID.MB_ALBUM),
                    params,
                )
            )
            phases.append(
                _LinkPhase(
                    f"artists missing {domain}",
                    artists,
                    DB_TABLE_ARTISTS,
                    _relink_query(DB_TABLE_ARTISTS, MediaType.ARTIST, ExternalID.MB_ARTIST),
                    params,
                )
            )
        return phases

    async def _refresh_musicbrainz_linked_domains(self) -> dict[str, _LinkedProvider]:
        """
        Return the available music providers MusicBrainz links to, with the lookups they missed.

        A provider that is set up but not available is remembered as away, one that is removed
        or disabled is forgotten and a new one starts now. The very first run seeds the
        providers with 0, as the library was linked to those while it was identified.
        """
        stored = self._stored_musicbrainz_linked_domains()
        now = int(time())
        available = self._available_musicbrainz_link_domains()
        linked: dict[str, _LinkedProvider] = {}
        for domain in sorted(available | self._enabled_musicbrainz_link_domains()):
            provider = (stored or {}).get(domain)
            if provider is None:
                if stored is not None and domain not in available:
                    # a new provider starts once it is available
                    continue
                provider = _LinkedProvider(0 if stored is None else now)
            if domain not in available:
                provider = await self._musicbrainz_link_provider_away(domain, provider, now)
            elif provider.is_away:
                provider = replace(provider, away_until=now)
            linked[domain] = provider
        # an empty map is persisted too: it tells the first run apart from a later one
        if stored is None or linked != stored:
            self.mass.config.set_raw_core_config_value(
                self.domain,
                CONF_MUSICBRAINZ_LINKED_DOMAINS,
                [provider.to_entry(domain) for domain, provider in linked.items()],
            )
        return {domain: provider for domain, provider in linked.items() if domain in available}

    async def _musicbrainz_link_provider_away(
        self, domain: str, provider: _LinkedProvider, now: int
    ) -> _LinkedProvider:
        """Return a linked music provider that is not available now, marked as away."""
        if provider.is_away:
            return provider
        if provider.away_from is not None:
            # items of the previous outage may still be waiting, which then becomes part of
            # this one
            for table, media_type, id_type in (
                (DB_TABLE_ALBUMS, MediaType.ALBUM, ExternalID.MB_ALBUM),
                (DB_TABLE_ARTISTS, MediaType.ARTIST, ExternalID.MB_ARTIST),
            ):
                if await self.mass.music.database.get_count_from_query(
                    f"SELECT 1 FROM {table} WHERE {_valid_metadata_guard(table)} "
                    f"AND {_relink_query(table, media_type, id_type)} "
                    f"AND {_musicbrainz_lookup_marker(table)} BETWEEN :away_from AND :away_until",
                    provider.query_params(domain),
                ):
                    return replace(provider, away_until=None)
        return _LinkedProvider(provider.seen, now - MUSICBRAINZ_LINK_AWAY_MARGIN)

    def _stored_musicbrainz_linked_domains(self) -> dict[str, _LinkedProvider] | None:
        """Return the linked music providers as last stored, None before any run."""
        entries = cast(
            "list[str] | None",
            self.mass.config.get_raw_core_config_value(
                self.domain, CONF_MUSICBRAINZ_LINKED_DOMAINS
            ),
        )
        if entries is None:
            return None
        stored: dict[str, _LinkedProvider] = {}
        for entry in entries:
            domain, *dates = entry.split(":")
            if 1 <= len(dates) <= 3 and all(date.isdigit() for date in dates):
                stored[domain] = _LinkedProvider(*map(int, dates))
        return stored

    def _available_musicbrainz_link_domains(self) -> set[str]:
        """Return the music providers MusicBrainz links to that have an available instance."""
        return {
            domain
            for domain in MUSICBRAINZ_LINK_DOMAINS
            if self.mass.music.get_provider_instances(domain)
        }

    def _enabled_musicbrainz_link_domains(self) -> set[str]:
        """Return the music providers MusicBrainz links to that are set up and enabled."""
        return {
            raw_conf["domain"]
            for raw_conf in self.mass.config.get(CONF_PROVIDERS, {}).values()
            if raw_conf["domain"] in MUSICBRAINZ_LINK_DOMAINS and raw_conf.get("enabled", True)
        }

    def _schedule_musicbrainz_relink(self, artist: Artist) -> None:
        """Queue linking an artist to the music providers loaded since its MusicBrainz lookup."""
        if not self._musicbrainz_relink_due(artist):
            return
        assert artist.uri is not None
        uri, item_id = artist.uri, artist.item_id
        self.mass.tasks.run_background_task(
            task_id=f"{MUSICBRAINZ_RELINK_TASK_ID_PREFIX}_{uuid5(NAMESPACE_URL, uri).hex}",
            name=f"Link {artist.name} to your music services",
            handler=lambda: self._relink_artist(item_id),
            translation_key="link_artist_to_music_services",
            translation_args=[artist.name],
            translation_owner=self.translation_owner,
            # the user is looking at the artist, so it goes ahead of other background work
            priority=True,
            metadata={"task_domain": "metadata_musicbrainz_relink", "item_uri": uri},
        )

    async def _relink_artist(self, item_id: str) -> None:
        """Link a library artist to the music providers loaded since its MusicBrainz lookup."""
        try:
            artist = await self.mass.music.artists.get_library_item(item_id)
        except MediaNotFoundError:
            self.logger.debug("Artist %s left the library, skipping its relink", item_id)
            return
        # a metadata refresh or the link run may have linked it while the task waited
        if self._musicbrainz_relink_due(artist):
            await self.link_item_to_musicbrainz(artist)

    def _musicbrainz_relink_due(self, artist: Artist) -> bool:
        """Return whether an artist misses the links of a music provider loaded since its lookup."""
        if not self.link_providers_via_musicbrainz or self.mass.music.active_sync_tasks:
            return False
        if (musicbrainz := self.musicbrainz) is None or musicbrainz.rate_limited:
            return False
        # a provider the link run has not recorded yet is left to that run
        stored = self._stored_musicbrainz_linked_domains() or {}
        linked = {
            domain: stored[domain]
            for domain in self._available_musicbrainz_link_domains()
            if domain in stored
        }
        return _misses_musicbrainz_links(artist, linked)

    async def _pending_musicbrainz_link_counts(self) -> dict[str, int]:
        """Return how many albums, artists and tracks still await their MusicBrainz lookup."""
        counts: dict[str, int] = {}
        stale = {"stale": int(time() - REFRESH_INTERVAL)}
        for name, table, query in (
            ("albums", DB_TABLE_ALBUMS, _albums_to_identify_query()),
            ("artists", DB_TABLE_ARTISTS, _artists_to_identify_query()),
            ("tracks", DB_TABLE_TRACKS, _tracks_to_identify_query()),
        ):
            counts[name] = await self.mass.music.database.get_count_from_query(
                f"SELECT 1 FROM {table} WHERE {_valid_metadata_guard(table)} AND {query}", stale
            )
        return counts

    def _metadata_rate_limited(self, feature: ProviderFeature) -> bool:
        """
        Return whether a metadata provider offering the given feature is rate limiting.

        :param feature: The metadata feature an item's refresh needs, e.g. ARTIST_METADATA.
        """
        return any(
            prov.rate_limited for prov in self.providers if feature in prov.supported_features
        )

    async def _get_scan_batch[ItemCls: MediaItemType](
        self,
        media_controller: MediaControllerBase[ItemCls],
        table: str,
        query: str,
        query_params: dict[str, Any] | None = None,
        *,
        limit: int = METADATA_SCAN_BATCH_SIZE,
        sort_field: SortField = SortField.RANDOM,
        sort_direction: SortDirection | None = None,
        in_library_only: bool = True,
    ) -> list[ItemCls]:
        """
        Fetch a metadata-scan batch, tolerating rows with corrupt metadata JSON.

        :param in_library_only: Only select items in the library; False leaves the scope to
            the query.
        """
        try:
            items = await media_controller.get_library_items_by_query(
                limit=limit,
                sort_field=sort_field,
                sort_direction=sort_direction,
                extra_query_parts=[query],
                extra_query_params=query_params,
                in_library_only=in_library_only,
            )
        except sqlite3.OperationalError as err:
            if "malformed JSON" not in str(err):
                raise
            await self._report_corrupt_metadata_rows(table)
            return await media_controller.get_library_items_by_query(
                limit=limit,
                sort_field=sort_field,
                sort_direction=sort_direction,
                extra_query_parts=[f"{_valid_metadata_guard(table)} AND {query}"],
                extra_query_params=query_params,
                in_library_only=in_library_only,
            )
        # a clean scan proves the table currently holds no corrupt rows
        self._corrupt_metadata_rows.pop(table, None)
        return items

    async def _report_corrupt_metadata_rows(self, table: str) -> None:
        """Report library rows whose metadata column holds invalid JSON."""
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT item_id, name FROM {table} "
            f"WHERE {table}.metadata IS NOT NULL AND NOT json_valid({table}.metadata)",
            limit=25,
        )
        # keep the findings for the diagnostics report, replacing the previous
        # pass so repaired rows drop out again
        if rows:
            self._corrupt_metadata_rows[table] = [
                {"item_id": row["item_id"], "name": row["name"]} for row in rows
            ]
        else:
            self._corrupt_metadata_rows.pop(table, None)
        for row in rows:
            message = (
                f"'{row['name']}' has corrupt metadata and was skipped. To repair, remove "
                f"'{row['name']}' from the library; it will be re-added with fresh metadata "
                f"on the next library sync ({table} id {row['item_id']})."
            )
            report_current_task_failure(message)
            self.logger.warning(message)

    @staticmethod
    def _select_track_lyrics(
        candidate: MediaItemMetadata | None,
        fallback: TrackLyrics,
    ) -> tuple[bool, TrackLyrics]:
        """Select the first lyrics and report whether timed lyrics were found."""
        if candidate is None:
            return False, fallback
        lyrics = TrackLyrics(
            plain=fallback.plain or candidate.lyrics or None,
            lrc=candidate.lrc_lyrics or extract_lrc_lyrics(candidate.lyrics) or fallback.lrc,
            word=candidate.word_lyrics or fallback.word,
        )
        return lyrics.has_timed, lyrics


def _missing_images_query(table: str) -> str:
    """
    Return a query part selecting never-refreshed items without any image.

    :param table: The library table to select from.
    """
    images = f"json_extract({table}.metadata,'$.images')"
    never_refreshed = f"json_extract({table}.metadata,'$.last_refresh') ISNULL"
    return f"({images} ISNULL OR {images} = '[]') AND {never_refreshed}"


def _musicbrainz_lookup_marker(table: str) -> str:
    """Return the SQL expression of when an item was last looked up on MusicBrainz."""
    return f"json_extract({table}.metadata,'$.last_musicbrainz_lookup')"


def _has_musicbrainz_id(item_id: str, media_type: MediaType, id_type: ExternalID) -> str:
    """
    Return a query part that is true for an item carrying the given MusicBrainz id.

    :param item_id: SQL expression of the library item id, e.g. ``albums.item_id``.
    :param media_type: Media type of the item.
    :param id_type: The MusicBrainz id type the item has to carry.
    """
    # without table statistics sqlite picks the unique index, which scans every id of the
    # media type per item, so the index on the item id is forced
    return (
        f"EXISTS (SELECT 1 FROM {DB_TABLE_EXTERNAL_ID_LOOKUP} "
        f"INDEXED BY {DB_TABLE_EXTERNAL_ID_LOOKUP}_item_id_idx "
        f"WHERE {DB_TABLE_EXTERNAL_ID_LOOKUP}.media_type = '{media_type.value}' "
        f"AND {DB_TABLE_EXTERNAL_ID_LOOKUP}.external_id_type = '{id_type.value}' "
        f"AND {DB_TABLE_EXTERNAL_ID_LOOKUP}.item_id = {item_id})"
    )


def _in_library_query(item_id: str, media_type: MediaType) -> str:
    """
    Return a query part that is true for an item in the library.

    :param item_id: SQL expression of the library item id, e.g. ``albums.item_id``.
    :param media_type: Media type of the item.
    """
    # the definition the library listings use (in_library_only)
    return (
        f"EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} "
        f"WHERE {DB_TABLE_PROVIDER_MAPPINGS}.media_type = '{media_type.value}' "
        f"AND {DB_TABLE_PROVIDER_MAPPINGS}.item_id = {item_id} "
        f"AND {DB_TABLE_PROVIDER_MAPPINGS}.in_library = 1)"
    )


def _musicbrainz_link_scope(media_type: MediaType) -> str:
    """
    Return a query part selecting the items a MusicBrainz link run may work on.

    That is every library item, plus an album holding a library track and an artist
    credited on a library album or track.

    :param media_type: Media type of the items: album, artist or track.
    """
    if media_type == MediaType.ALBUM:
        library_track = _in_library_query(f"{DB_TABLE_ALBUM_TRACKS}.track_id", MediaType.TRACK)
        holds_library_track = (
            f"EXISTS (SELECT 1 FROM {DB_TABLE_ALBUM_TRACKS} "
            f"WHERE {DB_TABLE_ALBUM_TRACKS}.album_id = {DB_TABLE_ALBUMS}.item_id "
            f"AND {library_track})"
        )
        in_library = _in_library_query(f"{DB_TABLE_ALBUMS}.item_id", MediaType.ALBUM)
        return f"({in_library} OR {holds_library_track})"
    if media_type == MediaType.ARTIST:
        scope = [_in_library_query(f"{DB_TABLE_ARTISTS}.item_id", MediaType.ARTIST)]
        for credit_table, column, credited_type in (
            (DB_TABLE_ALBUM_ARTISTS, "album_id", MediaType.ALBUM),
            (DB_TABLE_TRACK_ARTISTS, "track_id", MediaType.TRACK),
        ):
            credited_item = _in_library_query(f"{credit_table}.{column}", credited_type)
            scope.append(
                f"EXISTS (SELECT 1 FROM {credit_table} "
                f"WHERE {credit_table}.artist_id = {DB_TABLE_ARTISTS}.item_id "
                f"AND {credited_item})"
            )
        return f"({' OR '.join(scope)})"
    return _in_library_query(f"{DB_TABLE_TRACKS}.item_id", MediaType.TRACK)


def _albums_to_identify_query() -> str:
    """Return a query part selecting albums due for a MusicBrainz lookup (param ``stale``)."""
    marker = _musicbrainz_lookup_marker(DB_TABLE_ALBUMS)
    identified = _has_musicbrainz_id(
        f"{DB_TABLE_ALBUMS}.item_id", MediaType.ALBUM, ExternalID.MB_ALBUM
    )
    # an album MusicBrainz did not know is looked up again once its lookup is stale
    return (
        f"({marker} ISNULL OR ({marker} < :stale AND NOT {identified})) "
        f"AND {_musicbrainz_link_scope(MediaType.ALBUM)}"
    )


def _artists_to_identify_query() -> str:
    """Return a query part selecting artists due for a MusicBrainz lookup."""
    marker = _musicbrainz_lookup_marker(DB_TABLE_ARTISTS)
    identified = _has_musicbrainz_id(
        f"{DB_TABLE_ARTISTS}.item_id", MediaType.ARTIST, ExternalID.MB_ARTIST
    )
    # the credits of an identified album name the artist at the cost of a cached lookup
    album_identified = _has_musicbrainz_id(
        f"{DB_TABLE_ALBUM_ARTISTS}.album_id", MediaType.ALBUM, ExternalID.MB_ALBUM
    )
    has_identified_album = (
        f"EXISTS (SELECT 1 FROM {DB_TABLE_ALBUM_ARTISTS} "
        f"WHERE {DB_TABLE_ALBUM_ARTISTS}.artist_id = {DB_TABLE_ARTISTS}.item_id "
        f"AND {album_identified})"
    )
    return (
        f"({marker} ISNULL AND NOT {identified} AND {has_identified_album}) "
        f"AND {_musicbrainz_link_scope(MediaType.ARTIST)}"
    )


def _tracks_to_identify_query() -> str:
    """Return a query part selecting tracks due for a MusicBrainz lookup."""
    marker = _musicbrainz_lookup_marker(DB_TABLE_TRACKS)
    identified = _has_musicbrainz_id(
        f"{DB_TABLE_TRACKS}.item_id", MediaType.TRACK, ExternalID.MB_RECORDING
    )
    # the tracklist of an identified album names the track at the cost of a cached lookup
    album_identified = _has_musicbrainz_id(
        f"{DB_TABLE_ALBUM_TRACKS}.album_id", MediaType.ALBUM, ExternalID.MB_ALBUM
    )
    has_identified_album = (
        f"EXISTS (SELECT 1 FROM {DB_TABLE_ALBUM_TRACKS} "
        f"WHERE {DB_TABLE_ALBUM_TRACKS}.track_id = {DB_TABLE_TRACKS}.item_id "
        f"AND {album_identified})"
    )
    return (
        f"({marker} ISNULL AND NOT {identified} AND {has_identified_album}) "
        f"AND {_musicbrainz_link_scope(MediaType.TRACK)}"
    )


def _relink_query(table: str, media_type: MediaType, id_type: ExternalID) -> str:
    """
    Return a query part selecting identified items that miss the links of a music provider.

    Selects items not mapped to the provider that were looked up while it was not available or
    never looked up at all; :meth:`_LinkedProvider.query_params` returns the params.
    :func:`_misses_musicbrainz_links` makes the same selection for one item.

    :param table: The library table to select from.
    :param media_type: Media type of the items.
    :param id_type: The MusicBrainz id type an identified item carries.
    """
    identified = _has_musicbrainz_id(f"{table}.item_id", media_type, id_type)
    mapped = (
        f"EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} "
        f"WHERE {DB_TABLE_PROVIDER_MAPPINGS}.media_type = '{media_type.value}' "
        f"AND {DB_TABLE_PROVIDER_MAPPINGS}.item_id = {table}.item_id "
        f"AND {DB_TABLE_PROVIDER_MAPPINGS}.provider_domain = :domain)"
    )
    marker = _musicbrainz_lookup_marker(table)
    # an id taken from tags or a local server leaves the marker unset: never linked at all
    return (
        f"({identified} AND NOT {mapped} AND ({marker} ISNULL OR {marker} <= :seen "
        f"OR {marker} BETWEEN :away_from AND :away_until)) "
        f"AND {_musicbrainz_link_scope(media_type)}"
    )


def _misses_musicbrainz_links(
    item: Artist | Album, linked_domains: dict[str, _LinkedProvider]
) -> bool:
    """
    Return whether an identified item misses the links of one of the given music providers.

    The same selection :func:`_relink_query` makes in the library database, for one item.

    :param item: The library artist or album.
    :param linked_domains: The linked music providers, by domain.
    """
    if not item.mbid:
        return False
    mapped = {mapping.provider_domain for mapping in item.provider_mappings}
    marker = item.metadata.last_musicbrainz_lookup
    return any(
        domain not in mapped and provider.missed(marker)
        for domain, provider in linked_domains.items()
    )


def _valid_metadata_guard(table: str) -> str:
    """Return a query part that excludes rows with invalid JSON in the metadata column."""
    # sqlite's json functions raise a fatal 'malformed JSON' error on invalid input,
    # which would fail the entire scan query because of a single corrupt row
    return f"({table}.metadata IS NULL OR json_valid({table}.metadata))"
