"""Built-in/generic provider to handle media from (remote) urls and on-disk playlists."""

from __future__ import annotations

import asyncio
import os
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlparse

import aiofiles
from aiohttp import ClientError, ClientTimeout
from music_assistant_models.auth import Scope
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.enums import (
    ContentType,
    ExternalID,
    ImageType,
    MediaType,
    PlaylistMatchPolicy,
    ProviderFeature,
    ProviderType,
    SortField,
    StreamType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidProviderID,
    InvalidProviderURI,
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItem,
    MediaItemImage,
    MediaItemMetadata,
    MediaItemType,
    Playlist,
    ProviderMapping,
    Radio,
    SoundEffect,
    Track,
    UniqueList,
    media_from_dict,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CUSTOM_IMAGES_DIRNAME,
    EXTERNAL_ID_PROVIDER,
    GENRE_ICONS_DIR_NAME,
    MASS_LOGO,
    PLAYLIST_MEDIA_TYPES,
    RESOURCES_DIR,
    VARIOUS_ARTISTS_FANART,
    PlaylistPlayableItem,
)
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.music.media.tracks import (
    ProviderMatchFailures,
    rate_limit_issue,
)
from music_assistant.controllers.tasks.context import (
    get_current_task_id,
    report_current_task_failure,
    set_current_task_report,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.aiohttp_client import encoded_request_url
from music_assistant.helpers.compare import (
    TrackMatchConfidence,
    compare_strings,
    compare_track_evidence,
    match_policy_minimum_confidence,
)
from music_assistant.helpers.playlists import (
    ArtistInfo,
    ImageInfo,
    IsHLSPlaylist,
    PlaylistItem,
    ProviderMappingInfo,
    construct_media_item_from_playlist_item,
    escape_markdown,
    fetch_playlist,
    generate_m3u,
    media_item_to_playlist_item,
    move_playlist_block,
    parse_extinf_title,
    parse_m3u,
    parse_m3u_playlist_image,
    parse_m3u_playlist_name,
    sanitize_playlist_filename,
)
from music_assistant.helpers.provider_access import has_visible_source, hidden_music_sources
from music_assistant.helpers.security import is_safe_path
from music_assistant.helpers.tags import AudioTags, async_parse_tags, get_embedded_image
from music_assistant.helpers.track_filter import filter_tracks, get_track_filter
from music_assistant.helpers.uri import BUILTIN_URL_SCHEMES, parse_uri
from music_assistant.models.music_provider import PROVIDER_FETCH_ERRORS, MusicProvider

from .constants import (
    ALL_FAVORITE_TRACKS,
    BUILTIN_PLAYLIST_FANART,
    BUILTIN_PLAYLIST_IMAGE_PATHS,
    BUILTIN_PLAYLIST_THUMBS,
    BUILTIN_PLAYLISTS,
    BUILTIN_PLAYLISTS_ENTRIES,
    CONF_ENTRY_LIBRARY_SYNC_BACK_HIDDEN,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS_HIDDEN,
    CONF_ENTRY_LIBRARY_SYNC_RADIOS_HIDDEN,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS_HIDDEN,
    CONF_KEY_ALBUM_YEARS_FILLED,
    CONF_KEY_RADIOS,
    CONF_KEY_TRACKS,
    DYNAMIC_BUILTIN_PLAYLISTS,
    INFINITE_MIX,
    INFINITE_MIX_FAVORITES,
    MIN_SONG_DURATION_SECONDS,
    RANDOM_ALBUM,
    RANDOM_ARTIST,
    RANDOM_TRACKS,
    RECENTLY_ADDED_TRACKS,
    RECENTLY_PLAYED,
    StoredItem,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CACHE_CATEGORY_MEDIA_INFO: Final[int] = 1
CACHE_CATEGORY_PLAYLISTS: Final[int] = 2

# accepted prefixes for a manual item image: an http(s) URL or an inline data URI, never a
# local file path or a stream-only scheme the image loader does not fetch
REMOTE_IMAGE_PREFIXES: Final[tuple[str, ...]] = ("http://", "https://", "data:image")

# maximum number of detail rows rendered per table in the import matching report
_IMPORT_REPORT_DETAIL_LIMIT: Final[int] = 200
_LIBRARY_QUERY_BATCH_SIZE: Final[int] = 500
# report count bucket for each accepted track-match confidence
_CONFIDENCE_COUNT_KEY: Final[dict[TrackMatchConfidence, str]] = {
    TrackMatchConfidence.EXACT: "exact",
    TrackMatchConfidence.LIKELY: "same_recording",
    TrackMatchConfidence.LOOSE: "best_effort",
}
_CONFIDENCE_TIER_LABELS: Final[dict[str, str]] = {
    "exact": "Exact release",
    "same_recording": "Same recording",
    "best_effort": "Best effort",
}

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_RADIOS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    ProviderFeature.LIBRARY_RADIOS_EDIT,
    ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
    ProviderFeature.PLAYLIST_CREATE,
    ProviderFeature.PLAYLIST_CREATE_AUDIOBOOKS,
    ProviderFeature.PLAYLIST_CREATE_PODCAST_EPISODES,
    ProviderFeature.PLAYLIST_CREATE_RADIOS,
    ProviderFeature.PLAYLIST_CREATE_MIXED,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.PLAYLIST_TRACKS_MOVE,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return BuiltinProvider(mass, manifest, config, SUPPORTED_FEATURES)


@dataclass(slots=True)
class _ImportTrackMatchResult:
    """Resolved outcome for one playlist entry during import matching."""

    label: str
    retained: bool = False
    entry: PlaylistItem | None = None
    confidence: TrackMatchConfidence = TrackMatchConfidence.NO_MATCH
    ambiguous_providers: tuple[str, ...] = ()
    failed_providers: tuple[str, ...] = ()
    rate_limited_providers: tuple[str, ...] = ()
    error: str | None = None
    # True when the error came from provider communication, not local validation.
    error_is_provider_issue: bool = False


class BuiltinProvider(MusicProvider):
    """Built-in/generic provider for (manually added) media urls and on-disk playlists."""

    _playlists_dir: str
    _playlist_lock: asyncio.Lock
    _playlist_locks: dict[str, asyncio.Lock]
    _playlist_generations: dict[str, int]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            *BUILTIN_PLAYLISTS_ENTRIES,
            # hide some of the default (dynamic) entries for library management
            CONF_ENTRY_LIBRARY_SYNC_TRACKS_HIDDEN,
            CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS_HIDDEN,
            CONF_ENTRY_LIBRARY_SYNC_RADIOS_HIDDEN,
            CONF_ENTRY_LIBRARY_SYNC_BACK_HIDDEN,
        )

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        self._playlist_lock = asyncio.Lock()
        self._playlist_locks = {}
        self._playlist_generations = {}
        self._playlists_dir = os.path.join(self.mass.storage_path, "playlists")
        if not await asyncio.to_thread(os.path.exists, self._playlists_dir):
            await asyncio.to_thread(os.mkdir, self._playlists_dir)
        await super().loaded_in_mass()
        # Run in the background: repair stored metadata drift in the user's playlists.
        self.mass.tasks.register_scheduled_task(
            task_id="migrate_builtin_playlists",
            name="Builtin provider playlist migration",
            handler=self._migrate_playlists,
            schedule=TaskSchedule.hourly(every=24),
            initial_delay=60,
        )
        # register API commands for manual item management
        self.mass.register_api_command(
            "builtin/add_radio", self.add_radio, required_scope=Scope.LIBRARY_WRITE
        )
        self.mass.register_api_command(
            "builtin/add_track", self.add_track, required_scope=Scope.LIBRARY_WRITE
        )

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the provider is a streaming provider."""
        return False

    def get_default_library_sync_schedule(self, media_type: MediaType) -> TaskSchedule:
        """Return the default recurring schedule for builtin library sync tasks."""
        return TaskSchedule.hourly(every=3)

    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        parsed_item = await self.parse_item(prov_track_id, requested_media_type=MediaType.TRACK)
        assert isinstance(parsed_item, Track)
        return parsed_item

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get full radio details by id."""
        parsed_item = await self.parse_item(prov_radio_id, force_radio=True)
        assert isinstance(parsed_item, Radio)
        return parsed_item

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        artist = prov_artist_id
        # this is here for compatibility reasons only
        return Artist(
            item_id=artist,
            provider=self.domain,
            name=artist,
            provider_mappings={
                ProviderMapping(
                    item_id=artist,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=False,
                )
            },
        )

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        if prov_playlist_id in BUILTIN_PLAYLISTS:
            # this is one of our builtin/default playlists
            return Playlist(
                item_id=prov_playlist_id,
                provider=self.instance_id,
                name=BUILTIN_PLAYLISTS[prov_playlist_id],
                translation_key=prov_playlist_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=prov_playlist_id,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                    )
                },
                owner="Music Assistant",
                is_editable=False,
                is_dynamic=prov_playlist_id in DYNAMIC_BUILTIN_PLAYLISTS,
                metadata=MediaItemMetadata(
                    images=UniqueList(
                        [BUILTIN_PLAYLIST_THUMBS[prov_playlist_id], BUILTIN_PLAYLIST_FANART]
                    )
                ),
            )
        # user created playlist - read from M3U file on disk
        playlist_file = self._playlist_file(prov_playlist_id)
        if not await asyncio.to_thread(os.path.isfile, playlist_file):
            raise MediaNotFoundError(f"Playlist file not found: {prov_playlist_id}")
        # read playlist name and image from M3U
        m3u_data = await self._read_m3u_file(prov_playlist_id)
        playlist_name = parse_m3u_playlist_name(m3u_data) or prov_playlist_id
        metadata = MediaItemMetadata()
        image_url = parse_m3u_playlist_image(m3u_data)
        # a local path is artwork written back from the library (such as a generated
        # collage), which is not ours to serve
        if image_url and image_url.startswith(REMOTE_IMAGE_PREFIXES):
            metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=image_url,
                        provider=self.domain,
                        remotely_accessible=image_url.startswith("http"),
                    )
                ]
            )
        return Playlist(
            item_id=prov_playlist_id,
            provider=self.instance_id,
            name=playlist_name,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
            owner="Music Assistant",
            # MediaType.SOUND_EFFECT is deliberately left out here: clients that do not
            # know this media type yet reject the entire playlist listing when they
            # receive it. Sound effects can still be added to these playlists, as the
            # builtin provider accepts any uri regardless of this (advisory) set.
            supported_mediatypes={
                MediaType.AUDIOBOOK,
                MediaType.PODCAST_EPISODE,
                MediaType.RADIO,
                MediaType.TRACK,
            },
            is_editable=True,
            metadata=metadata,
        )

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from the provider."""
        stored_items: list[StoredItem] = self.mass.config.get(CONF_KEY_TRACKS, [])
        for item in stored_items:
            try:
                yield await self.get_track(item["item_id"])
            except MediaNotFoundError as err:
                self.report_skipped_sync_item(MediaType.TRACK, item["item_id"], err)

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. builtin://playlists).
        """
        if path.split("://", 1)[-1].split("/", maxsplit=1)[0] == "playlists":
            # the playlists are always library items, as that is where their access record
            # lives: an empty listing means the caller may see none, not a library that
            # is not synced yet, so never fall back to the raw files on disk
            return await self.mass.music.playlists.library_items(
                provider=self.instance_id, summary=False
            )
        return await super().browse(path)

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve library/subscribed playlists from the provider."""
        # return user stored playlists from M3U files on disk
        for filename in await asyncio.to_thread(os.listdir, self._playlists_dir):
            if not filename.endswith(".m3u"):
                continue
            playlist_id = filename[:-4]  # strip .m3u extension
            try:
                yield await self.get_playlist(playlist_id)
            except MediaNotFoundError as err:
                self.report_skipped_sync_item(MediaType.PLAYLIST, playlist_id, err)
        # return builtin playlists
        for item_id in BUILTIN_PLAYLISTS:
            if self.config.get_value(item_id) is False:
                continue
            yield await self.get_playlist(item_id)

    async def get_library_radios(self) -> AsyncGenerator[Radio]:
        """Retrieve library/subscribed radio stations from the provider."""
        stored_items: list[StoredItem] = self.mass.config.get(CONF_KEY_RADIOS, [])
        for item in stored_items:
            try:
                yield await self.get_radio(item["item_id"])
            except (MediaNotFoundError, InvalidDataError) as err:
                self.logger.warning("Radio station %s not found: %s", item, err)
                yield Radio(
                    item_id=item["item_id"],
                    provider=self.instance_id,
                    name=item["name"],
                    provider_mappings={
                        ProviderMapping(
                            item_id=item["item_id"],
                            provider_domain=self.domain,
                            provider_instance=self.instance_id,
                            available=False,
                        )
                    },
                )

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to provider's library. Return true on success."""
        if item.media_type == MediaType.TRACK:
            key = CONF_KEY_TRACKS
        elif item.media_type == MediaType.RADIO:
            key = CONF_KEY_RADIOS
        else:
            return False
        self._ensure_stream_url(item.item_id)
        image = _own_thumb(item)
        if image:
            self._ensure_remote_image_url(image.path)
        stored_item = StoredItem(item_id=item.item_id, name=item.name)
        if image:
            stored_item["image_url"] = image.path
        stored_items: list[StoredItem] = self.mass.config.get(key, [])
        # filter out existing
        stored_items = [x for x in stored_items if x["item_id"] != item.item_id]
        stored_items.append(stored_item)
        self.mass.config.set(key, stored_items)
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from provider's library. Return true on success."""
        if media_type == MediaType.PLAYLIST and prov_item_id in BUILTIN_PLAYLISTS:
            # user wants to disable/remove one of our builtin playlists
            # to prevent it comes back, we mark it as disabled in config
            self._update_config_value(prov_item_id, False)
            return True
        if media_type == MediaType.TRACK:
            # regular manual track URL
            key = CONF_KEY_TRACKS
        elif media_type == MediaType.RADIO:
            # regular manual radio URL
            key = CONF_KEY_RADIOS
        elif media_type == MediaType.PLAYLIST:
            # user-created playlist removal - delete the M3U file
            playlist_file = self._playlist_file(prov_item_id)
            # Hold both locks so the existence check and unlink cannot race other I/O.
            async with self._get_playlist_lock(prov_item_id), self._playlist_lock:
                if await asyncio.to_thread(os.path.isfile, playlist_file):
                    await asyncio.to_thread(os.remove, playlist_file)
            return True
        else:
            return False
        stored_items: list[StoredItem] = self.mass.config.get(key, [])
        stored_items = [x for x in stored_items if x["item_id"] != prov_item_id]
        self.mass.config.set(key, stored_items)
        return True

    async def on_item_updated(self, item: MediaItemType) -> None:
        """
        Update stored item config when a library item is edited.

        :param item: The updated media item with new metadata.
        """
        # find the builtin provider mapping to get the item_id
        builtin_mapping = next(
            (pm for pm in item.provider_mappings if pm.provider_domain == self.domain),
            None,
        )
        if not builtin_mapping:
            return

        if item.media_type == MediaType.PLAYLIST:
            image_url = item.image.path if item.image else None
            await self._update_playlist_metadata(builtin_mapping.item_id, item.name, image_url)
            return

        if item.media_type == MediaType.RADIO:
            key = CONF_KEY_RADIOS
        elif item.media_type == MediaType.TRACK:
            key = CONF_KEY_TRACKS
        else:
            return

        # TODO: also allow updating description and other image types
        image = _own_thumb(item)
        stored_items: list[StoredItem] = self.mass.config.get(key, [])
        for stored_item in stored_items:
            if stored_item["item_id"] == builtin_mapping.item_id:
                stored_item["name"] = item.name
                if image:
                    stored_item["image_url"] = image.path
                elif "image_url" in stored_item:
                    del stored_item["image_url"]
                break
        self.mass.config.set(key, stored_items)

    async def add_radio(self, url: str, name: str, image_url: str | None = None) -> Radio:
        """
        Add a radio station.

        :param url: Stream URL.
        :param name: Display name.
        :param image_url: Image URL.
        """
        url = url.strip()
        self._ensure_stream_url(url)
        if image_url:
            self._ensure_remote_image_url(image_url)
        stored_items: list[StoredItem] = self.mass.config.get(CONF_KEY_RADIOS, [])
        # Remove existing entry with same URL if present
        stored_items = [x for x in stored_items if x["item_id"] != url]
        stored_item = StoredItem(item_id=url, name=name)
        if image_url:
            stored_item["image_url"] = image_url
        stored_items.append(stored_item)
        self.mass.config.set(CONF_KEY_RADIOS, stored_items)
        # Trigger library sync
        self.mass.call_later(
            1,
            self.mass.music.start_sync,
            [MediaType.RADIO],
            [self.instance_id],
        )
        return await self.get_radio(url)

    async def add_track(self, url: str, name: str, image_url: str | None = None) -> Track:
        """
        Add a track.

        :param url: Stream URL.
        :param name: Display name.
        :param image_url: Image URL.
        """
        url = url.strip()
        self._ensure_stream_url(url)
        if image_url:
            self._ensure_remote_image_url(image_url)
        stored_items: list[StoredItem] = self.mass.config.get(CONF_KEY_TRACKS, [])
        # Remove existing entry with same URL if present
        stored_items = [x for x in stored_items if x["item_id"] != url]
        stored_item = StoredItem(item_id=url, name=name)
        if image_url:
            stored_item["image_url"] = image_url
        stored_items.append(stored_item)
        self.mass.config.set(CONF_KEY_TRACKS, stored_items)
        # Trigger library sync
        self.mass.call_later(
            1,
            self.mass.music.start_sync,
            [MediaType.TRACK],
            [self.instance_id],
        )
        return await self.get_track(url)

    async def get_playlist_tracks(
        self, prov_playlist_id: str, page: int = 0
    ) -> list[PlaylistPlayableItem]:
        """Get playlist tracks (paginated, 500 items per page)."""
        if prov_playlist_id in BUILTIN_PLAYLISTS:
            if page > 0:
                return []
            tracks = list(await self._get_builtin_playlist_tracks(prov_playlist_id))
            # a cached list carries the favorite state of whoever filled it
            return list(await with_user_favorites(self.mass, get_current_user(), tracks))
        return await self._get_user_playlist_tracks(prov_playlist_id, page)

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist with full metadata and deduplication."""
        await self.add_playlist_items(prov_playlist_id, prov_track_ids)

    async def add_playlist_items(
        self,
        prov_playlist_id: str,
        uris: list[str],
        listed_items: Mapping[str, PlaylistPlayableItem] | None = None,
    ) -> list[tuple[str, str]]:
        """
        Add items of any provider to a playlist, leaving out what it already holds.

        :param prov_playlist_id: The id of the playlist.
        :param uris: The uris of the items to add.
        :param listed_items: The items a playlist listing already gave, by uri. A track that is
            listed in full is not looked up again.
        :return: The title (or else the uri) and the reason of each item that was left out.
        :raises ResourceTemporarilyUnavailable: A lookup failed after some items were resolved;
            those are added.
        """
        listed_tracks = await self._usable_listed_tracks(uris, listed_items or {})
        left_out: list[tuple[str, str]] = []
        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
            existing_items = parse_m3u(m3u_data)
            # build dedup set from existing URIs and provider item_ids
            existing_item_ids: set[str] = set()
            for item in existing_items:
                await asyncio.sleep(0)  # yield to eventloop
                existing_item_ids.add(item.path)
                for prov in item.providers:
                    existing_item_ids.add(f"{prov.domain}:{prov.item_id}")
            new_entries: list[PlaylistItem] = []
            try:
                for uri in uris:
                    await asyncio.sleep(0)  # yield to eventloop
                    if uri in existing_item_ids:
                        left_out.append((uri, "Already in the playlist"))
                        continue
                    try:
                        if track := listed_tracks.get(uri):
                            entry = media_item_to_playlist_item(track)
                        else:
                            entry = await self._build_m3u_entry_from_uri(uri)
                    except (MediaNotFoundError, InvalidDataError, ProviderUnavailableError) as err:
                        self.logger.warning("Can't add %s to playlist - item not found", uri)
                        report_current_task_failure(f"Can't add {uri} to playlist: {err}")
                        left_out.append((uri, str(err)))
                        continue
                    # check dedup against the newly built entry's providers too
                    new_ids = {entry.path}
                    if entry.providers:
                        new_ids.update(f"{p.domain}:{p.item_id}" for p in entry.providers)
                    if new_ids & existing_item_ids:
                        left_out.append((entry.title or uri, "Already in the playlist"))
                        continue
                    existing_item_ids.update(new_ids)
                    new_entries.append(entry)
            except PROVIDER_FETCH_ERRORS as err:
                if not new_entries:
                    raise
                msg = (
                    f"Added {len(new_entries)} of {len(uris)} item(s), "
                    f"retry to add the rest: {str(err) or type(err).__name__}"
                )
                raise ResourceTemporarilyUnavailable(msg) from err
            finally:
                # a lookup that fails, or a cancelled task, keeps what was resolved before it
                if new_entries:
                    playlist = await self.get_playlist(prov_playlist_id)
                    await self._write_m3u_file(
                        prov_playlist_id,
                        playlist.name,
                        [*existing_items, *new_entries],
                        self._get_playlist_image_url(playlist),
                    )
        return left_out

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
            existing_items = parse_m3u(m3u_data)
            # remove items by position (1-indexed)
            for i in sorted(positions_to_remove, reverse=True):
                del existing_items[i - 1]
            playlist = await self.get_playlist(prov_playlist_id)
            await self._write_m3u_file(
                prov_playlist_id,
                playlist.name,
                list(existing_items),
                self._get_playlist_image_url(playlist),
            )

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one track of a playlist to another position (both 1-based)."""
        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
            items = list(parse_m3u(m3u_data))
            if not (1 <= from_position <= len(items) and 1 <= to_position <= len(items)):
                msg = f"Position out of range for a playlist of {len(items)} item(s)"
                raise InvalidDataError(msg)
            items.insert(to_position - 1, items.pop(from_position - 1))
            playlist = await self.get_playlist(prov_playlist_id)
            await self._write_m3u_file(
                prov_playlist_id,
                playlist.name,
                items,
                self._get_playlist_image_url(playlist),
            )

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """Move tracks of a playlist as one block to another position (all 1-based)."""
        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
            entries = parse_m3u(m3u_data)
            if to_position is None:
                to_position = len(entries) - len(positions) + 1
            items = move_playlist_block(entries, positions, to_position)
            playlist = await self.get_playlist(prov_playlist_id)
            await self._write_m3u_file(
                prov_playlist_id,
                playlist.name,
                items,
                self._get_playlist_image_url(playlist),
            )

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """
        Create a new playlist on provider with given name.

        The playlist name is used as the filename (sanitized for filesystem safety).
        """
        playlist_id, _generation = await self._reserve_playlist_file(name, [])
        return await self.get_playlist(playlist_id)

    async def import_playlist(self, m3u_data: str) -> tuple[Playlist, int]:
        """
        Import a playlist from M3U8 format.

        Creates a new playlist and populates it with items from the M3U data.
        Items with valid MA URIs are added directly. Plain URLs or unresolvable
        URIs are stored as-is for later matching.

        Also returns the playlist generation so deferred work can detect a later
        delete-and-recreate under the same ID.

        :param m3u_data: The M3U8 playlist data as a string.
        """
        parsed_items = parse_m3u(m3u_data)
        if not parsed_items:
            msg = "No items found in M3U data"
            raise InvalidDataError(msg)
        playlist_name = parse_m3u_playlist_name(m3u_data) or "Imported Playlist"
        playlist_image_url = parse_m3u_playlist_image(m3u_data)
        # Reserve the ID and write the final contents in one step.
        playlist_id, generation = await self._reserve_playlist_file(
            playlist_name, parsed_items, playlist_image_url
        )
        return await self.get_playlist(playlist_id), generation

    async def match_imported_playlist_tracks(
        self,
        prov_playlist_id: str,
        expected_generation: int,
        match_policy: PlaylistMatchPolicy,
        allowed_provider_instances: tuple[tuple[str, str], ...],
        search_provider_instances: tuple[str, ...] | None = None,
    ) -> None:
        """
        Match imported playlist tracks against available providers.

        Playable originals are kept. Entries confirmed missing are replaced in place
        with matches that meet ``match_policy``.

        :param prov_playlist_id: The provider-side playlist ID of the playlist to match.
        :param expected_generation: Creation generation captured at import time. If the
            playlist was recreated under the same ID, this call is skipped.
        :param match_policy: Lowest track-match confidence accepted for a substitute.
        :param allowed_provider_instances: Snapshotted ``(instance_id, domain)`` pairs
            used to validate the original source.
        :param search_provider_instances: Optional subset to search for substitutes.
        """
        # Read the playlist and capture its generation under the per-playlist lock.
        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
            parsed_items = parse_m3u(m3u_data)
            if not parsed_items:
                return
            playlist = await self.get_playlist(prov_playlist_id)
            # Distinguish a later delete-and-recreate under the same ID.
            original_generation = await self._get_playlist_generation(prov_playlist_id)
            if original_generation != expected_generation:
                return

        minimum_confidence = match_policy_minimum_confidence(match_policy)
        allowed_provider_instance_map = dict(allowed_provider_instances)
        search_provider_instance_set = (
            set(allowed_provider_instance_map)
            if search_provider_instances is None
            else set(search_provider_instances)
        )
        provider_failures = ProviderMatchFailures()
        # Cache transient source-verification failures for the rest of this pass.
        failed_source_instances: set[str] = set()
        total = len(parsed_items)
        counts = dict.fromkeys(
            (
                "retained",
                "exact",
                "same_recording",
                "best_effort",
                "ambiguous",
                "unmatched",
                "concurrent_edit",
            ),
            0,
        )
        substitutions: list[tuple[str, str, str]] = []
        # Apply substitutions against a fresh read so concurrent edits are preserved.
        pending_substitutions: list[tuple[PlaylistItem, PlaylistItem]] = []
        # Confidence bucket for each pending substitution.
        substitution_tiers: list[str] = []
        # Retained entries that gained a confirmed provider mapping.
        pending_metadata_updates: list[tuple[PlaylistItem, PlaylistItem]] = []
        unmatched_items: list[tuple[str, str]] = []
        provider_issues: list[tuple[str, str]] = []
        # Cache results by full entry content so exact duplicates are resolved once.
        resolved_by_entry: dict[str, _ImportTrackMatchResult] = {}

        for index, item in enumerate(parsed_items):
            update_current_task_progress_from_index(
                index, total, f"Matching track {index + 1}/{total}"
            )
            entry_key = repr(item)
            result = resolved_by_entry.get(entry_key)
            if result is None:
                result = await self._resolve_import_track(
                    item,
                    minimum_confidence,
                    allowed_provider_instance_map,
                    search_provider_instance_set,
                    provider_failures,
                    failed_source_instances,
                )
                resolved_by_entry[entry_key] = result
            self._tally_import_track_result(
                item,
                result,
                counts,
                substitutions,
                unmatched_items,
                provider_issues,
                pending_substitutions,
                substitution_tiers,
                pending_metadata_updates,
            )

        if pending_substitutions:
            not_applied = await self._apply_import_substitutions(
                prov_playlist_id, pending_substitutions, original_generation
            )
            # Drop substitutions that no longer apply after concurrent edits.
            for entry_index in sorted(not_applied, reverse=True):
                counts[substitution_tiers[entry_index]] -= 1
                counts["concurrent_edit"] += 1
                del substitutions[entry_index]

        if pending_metadata_updates:
            not_applied = await self._apply_import_substitutions(
                prov_playlist_id, pending_metadata_updates, original_generation
            )
            for _entry_index in not_applied:
                counts["retained"] -= 1
                counts["concurrent_edit"] += 1

        set_current_task_report(
            _build_import_report(
                playlist.name, total, counts, substitutions, unmatched_items, provider_issues
            )
        )
        update_current_task_progress_from_index(total, total, "Matching complete")

    async def parse_item(
        self,
        url: str,
        force_refresh: bool = False,
        force_radio: bool = False,
        requested_media_type: MediaType | None = None,
    ) -> Track | Radio | SoundEffect:
        """
        Parse a plain URL to a Track, Radio, or SoundEffect item.

        A URL of unknown media type resolves to a radio station only when its stream shows it
        is live: it sends ICY headers or titles, or it is an HLS or DASH playlist without a
        length. Any other such URL resolves to a sound effect when it has no length, is shorter
        than 30 seconds or lacks an artist, title or album tag: a notification or TTS clip is a
        one-off, not music to build a queue around.

        :param url: The stream URL.
        :param force_refresh: Probe the stream again instead of using its cached details.
        :param force_radio: Return a radio station, unless another media type was requested.
        :param requested_media_type: The media type the caller asks for; MediaType.UNKNOWN lets
            the stream decide.
        """
        url = url.strip()
        media_info = await self._get_media_info(url, force_refresh)
        is_live = _is_live_stream(media_info)
        provider_mappings = {
            ProviderMapping(
                item_id=url,
                provider_domain=self.domain,
                provider_instance=self.instance_id,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(media_info.format),
                    sample_rate=media_info.sample_rate,
                    bit_depth=media_info.bits_per_sample,
                    bit_rate=media_info.bit_rate,
                ),
            )
        }
        media_item: Track | Radio | SoundEffect
        if requested_media_type == MediaType.SOUND_EFFECT or (
            requested_media_type == MediaType.UNKNOWN and not is_live and not _is_song(media_info)
        ):
            media_item = SoundEffect(
                item_id=url,
                provider=self.domain,
                name=media_info.title or url,
                provider_mappings=provider_mappings,
            )
            if media_info.duration:
                media_item.duration = int(media_info.duration or 0)
        elif (is_live or force_radio) and requested_media_type != MediaType.TRACK:
            # treat as radio, unless a track was explicitly requested: such a track
            # stays a track, also when its stream carries an ICY name or no duration
            media_item = Radio(
                item_id=url,
                provider=self.domain,
                name=media_info.get("icyname")
                or media_info.get("programtitle")
                or media_info.title
                or url,
                provider_mappings=provider_mappings,
            )
        else:
            media_item = Track(
                item_id=url,
                provider=self.domain,
                name=media_info.title or url,
                duration=int(media_info.duration or 0),
                artists=UniqueList(
                    [await self.get_artist(artist) for artist in media_info.artists]
                ),
                provider_mappings=provider_mappings,
            )

        # embedded art is referenced by the stream's own URL, from which resolve_image
        # only extracts it over http(s)
        if media_info.has_cover_image and url.startswith(("http://", "https://")):
            media_item.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=url,
                        provider=self.domain,
                        remotely_accessible=False,
                    )
                ]
            )
        if isinstance(media_item, Track | Radio):
            self._apply_stored_details(media_item)
        return media_item

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Resolve an image from an image path.

        Returns the file path of a bundled image, the raw bytes of a custom uploaded image,
        the embedded cover of a track URL (None if it can not be extracted), any other
        remote URL / data URI as is, or a bundled provider asset inside our own package
        directory. Any other local path is user-supplied and refused: it would let the image
        route read an arbitrary server file.
        """
        if path == "logo.png":
            return MASS_LOGO
        if path in ("fanart.jpg", "fallback_fanart.jpeg"):
            return VARIOUS_ARTISTS_FANART
        if path in BUILTIN_PLAYLIST_IMAGE_PATHS:
            return str(RESOURCES_DIR.joinpath(path))
        if path.startswith(f"{GENRE_ICONS_DIR_NAME}/"):
            icon_name = path[len(GENRE_ICONS_DIR_NAME) + 1 :]
            icons_base = RESOURCES_DIR.joinpath(GENRE_ICONS_DIR_NAME)
            if not is_safe_path(icon_name, str(icons_base)):
                raise FileNotFoundError(f"Invalid genre icon reference: {path}")
            return str(icons_base.joinpath(icon_name))
        if path.startswith(f"{CUSTOM_IMAGES_DIRNAME}/"):
            file_name = path[len(CUSTOM_IMAGES_DIRNAME) + 1 :]
            images_base = os.path.join(self.mass.storage_path, CUSTOM_IMAGES_DIRNAME)
            if not is_safe_path(file_name, images_base):
                raise FileNotFoundError(f"Invalid custom image reference: {path}")
            # return raw bytes (instead of the local path) so the format is not
            # restricted by the extension allowlist of the local file handling
            async with aiofiles.open(os.path.join(images_base, file_name), "rb") as imgfile:
                return cast("bytes", await imgfile.read())
        if path.startswith(("http://", "https://")) and await self._has_embedded_cover(path):
            return await get_embedded_image(path) or None
        if path.startswith(REMOTE_IMAGE_PREFIXES):
            return path
        # bundled provider assets (e.g. the AI Radio cover) are local files served through
        # this provider; every other local path is user-supplied and refused, so it can not
        # read an arbitrary server file
        package_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        if Path(path).is_absolute() and is_safe_path(path, package_dir):
            return path
        raise FileNotFoundError(f"Invalid image reference: {path}")

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get stream details for a track, radio stream, or sound effect."""
        item_id = item_id.strip()
        media_info = await self._get_media_info(item_id)
        is_radio = media_info.get("icyname") or not media_info.duration
        stream_media_type = (
            MediaType.SOUND_EFFECT
            if media_type == MediaType.SOUND_EFFECT
            else MediaType.RADIO
            if is_radio
            else MediaType.TRACK
        )
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.try_parse(media_info.format),
                sample_rate=media_info.sample_rate,
                bit_depth=media_info.bits_per_sample,
                channels=media_info.channels,
            ),
            media_type=stream_media_type,
            stream_type=StreamType.HTTP,
            path=item_id,
            can_seek=not is_radio,
            allow_seek=not is_radio,
        )

    @staticmethod
    def _get_playlist_image_url(playlist: Playlist) -> str | None:
        """Return the playlist-level image URL to persist in the M3U header."""
        return playlist.image.path if playlist.image else None

    async def _update_playlist_metadata(
        self, playlist_id: str, new_name: str, image_url: str | None
    ) -> None:
        """Update the name and image of a playlist in its M3U file."""
        if playlist_id in BUILTIN_PLAYLISTS:
            # builtin playlists are not editable
            return
        async with self._get_playlist_lock(playlist_id):
            m3u_data = await self._read_m3u_file(playlist_id)
            if not m3u_data:
                return
            existing_items = parse_m3u(m3u_data)
            try:
                await self._write_m3u_file(playlist_id, new_name, list(existing_items), image_url)
            except OSError as err:
                self.logger.warning("Failed to update playlist metadata: %s", err)

    async def _apply_import_substitutions(
        self,
        prov_playlist_id: str,
        pending_substitutions: list[tuple[PlaylistItem, PlaylistItem]],
        expected_generation: int | None,
    ) -> set[int]:
        """
        Write resolved substitutes into the playlist's current contents.

        Matches originals against a fresh read so concurrent edits are preserved.

        :param prov_playlist_id: The provider-side playlist ID to update.
        :param pending_substitutions: (original, replacement) pairs found during matching.
        :param expected_generation: Playlist generation captured at the start of the
            pass. If it changed, nothing is written.
        :return: Indices of substitutions whose original entry was no longer present.
        """
        # Queue replacements by entry value so duplicates are applied in order.
        pending_by_key: dict[str, deque[tuple[int, PlaylistItem]]] = defaultdict(deque)
        for index, (original, replacement) in enumerate(pending_substitutions):
            pending_by_key[repr(original)].append((index, replacement))

        async with self._get_playlist_lock(prov_playlist_id):
            current_generation = await self._get_playlist_generation(prov_playlist_id)
            if expected_generation is None or current_generation != expected_generation:
                return set(range(len(pending_substitutions)))
            current_items = parse_m3u(await self._read_m3u_file(prov_playlist_id))
            updated_items: list[PlaylistItem] = []
            applied_indices: set[int] = set()
            changed = False
            for current_item in current_items:
                queue = pending_by_key.get(repr(current_item))
                if not queue:
                    updated_items.append(current_item)
                    continue
                index, replacement = queue.popleft()
                updated_items.append(replacement)
                applied_indices.add(index)
                changed = True
            not_applied = set(range(len(pending_substitutions))) - applied_indices
            if changed:
                playlist = await self.get_playlist(prov_playlist_id)
                await self._write_m3u_file(
                    prov_playlist_id,
                    playlist.name,
                    updated_items,
                    self._get_playlist_image_url(playlist),
                )
            return not_applied

    def _tally_import_track_result(
        self,
        item: PlaylistItem,
        result: _ImportTrackMatchResult,
        counts: dict[str, int],
        substitutions: list[tuple[str, str, str]],
        unmatched_items: list[tuple[str, str]],
        provider_issues: list[tuple[str, str]],
        pending_substitutions: list[tuple[PlaylistItem, PlaylistItem]],
        substitution_tiers: list[str],
        pending_metadata_updates: list[tuple[PlaylistItem, PlaylistItem]],
    ) -> None:
        """
        Record a resolved track match result into the running import report state.

        :param item: The playlist entry this result applies to.
        :param result: The resolution outcome, possibly reused from an earlier duplicate.
        :param counts: Per-outcome totals, updated in place.
        :param substitutions: Accepted substitution rows, appended in place.
        :param unmatched_items: Ambiguous/unmatched rows, appended in place.
        :param provider_issues: Provider-level issue rows, appended in place.
        :param pending_substitutions: Accepted (original, replacement) pairs, appended in place.
        :param substitution_tiers: Counts key for each pending_substitutions entry, same index.
        :param pending_metadata_updates: Retained (original, normalized) pairs whose bare-URI
            entry gained a confirmed provider mapping, appended in place.
        """
        for provider_name in result.failed_providers:
            issue = f"Matching failed on {provider_name}"
            report_current_task_failure(f"{result.label}: {issue.lower()}")
            provider_issues.append((result.label, issue))
        for provider_name in result.ambiguous_providers:
            issue = f"Ambiguous match on {provider_name}"
            report_current_task_failure(f"{result.label}: {issue.lower()}")
            provider_issues.append((result.label, issue))
        for provider_name in result.rate_limited_providers:
            issue = rate_limit_issue(provider_name)
            report_current_task_failure(f"{result.label}: {issue.lower()}")
            provider_issues.append((result.label, issue))
        if result.retained:
            counts["retained"] += 1
            if result.entry is not None:
                pending_metadata_updates.append((item, result.entry))
            return
        if result.error:
            report_current_task_failure(f"{result.label}: {result.error}")
            if result.error_is_provider_issue:
                provider_issues.append((result.label, result.error))
            counts["unmatched"] += 1
            unmatched_items.append((result.label, result.error))
            return
        if result.entry is None:
            if result.ambiguous_providers:
                counts["ambiguous"] += 1
                reason = "Ambiguous match"
            elif result.rate_limited_providers:
                counts["unmatched"] += 1
                reason = "; ".join(map(rate_limit_issue, result.rate_limited_providers))
            else:
                counts["unmatched"] += 1
                reason = "No acceptable match"
                report_current_task_failure(f"{result.label}: {reason.lower()}")
            unmatched_items.append((result.label, reason))
            return
        pending_substitutions.append((item, result.entry))
        tier = _CONFIDENCE_COUNT_KEY[result.confidence]
        counts[tier] += 1
        substitutions.append(
            (result.label, _entry_label(result.entry), _CONFIDENCE_TIER_LABELS[tier])
        )
        substitution_tiers.append(tier)

    async def _resolve_import_track(
        self,
        item: PlaylistItem,
        minimum_confidence: TrackMatchConfidence,
        allowed_provider_instances: Mapping[str, str],
        search_provider_instances: set[str],
        provider_failures: ProviderMatchFailures,
        failed_source_instances: set[str],
    ) -> _ImportTrackMatchResult:
        """Resolve one imported playlist entry against the allowed providers."""
        # Bare MA URIs still need their real media type to avoid treating radios as tracks.
        default_media_type = MediaType.TRACK
        with suppress(InvalidProviderURI, InvalidProviderID):
            parsed_media_type, _, _ = await parse_uri(item.path)
            if parsed_media_type != MediaType.UNKNOWN:
                default_media_type = parsed_media_type
        media_item = construct_media_item_from_playlist_item(
            item, self.mass, default_media_type=default_media_type
        )
        if not isinstance(media_item, Track):
            return _ImportTrackMatchResult(label=item.title or item.path, retained=True)
        label = _entry_label(media_item)
        (
            is_playable,
            confirmed_mapping,
            confirmed_dead_mappings,
        ) = await self._original_source_is_playable(
            item, allowed_provider_instances, failed_source_instances
        )
        if is_playable:
            normalized_entry = None
            if confirmed_mapping is not None:
                # Persist a confirmed mapping for bare, domain-only, or foreign-instance
                # entries so later loads resolve the same instance directly.
                normalized_entry = replace(
                    item,
                    providers=[
                        confirmed_mapping
                        if (
                            pm.domain == confirmed_mapping.domain
                            and pm.item_id == confirmed_mapping.item_id
                            and pm.instance_id != confirmed_mapping.instance_id
                        )
                        else pm
                        for pm in item.providers
                    ]
                    or [confirmed_mapping],
                )
            return _ImportTrackMatchResult(label=label, retained=True, entry=normalized_entry)
        if not media_item.artists:
            # Foreign M3U entries may need the artist split from the EXTINF title first.
            split_item = _split_artist_from_title(item)
            if split_item is not item:
                rebuilt = construct_media_item_from_playlist_item(split_item, self.mass)
                if isinstance(rebuilt, Track):
                    media_item = rebuilt
                    label = _entry_label(media_item)
        if not media_item.artists:
            return _ImportTrackMatchResult(
                label=label, error="No artist metadata available to search with"
            )
        try:
            enrichment = await self.mass.music.tracks.enrich_provider_mappings(
                media_item,
                minimum_confidence=minimum_confidence,
                provider_instance_ids=search_provider_instances,
                # Imported playlist metadata is untrusted.
                trust_track_mappings=False,
                provider_failures=provider_failures,
                # Skip source mappings already force-refreshed and confirmed dead.
                known_dead_mappings=confirmed_dead_mappings,
                # Keep album-evidence hydration scoped to the full allowed set.
                evidence_provider_instances=set(allowed_provider_instances),
                # Explicit non-streaming fallback targets must still be searched.
                search_non_streaming_without_mapping=True,
            )
        except (
            ResourceTemporarilyUnavailable,
            ProviderUnavailableError,
            ClientError,
            OSError,
            TimeoutError,
            InvalidDataError,
            MediaNotFoundError,
        ) as err:
            message = str(err).strip() or f"Matching failed ({type(err).__name__})"
            return _ImportTrackMatchResult(label=label, error=message, error_is_provider_issue=True)
        if not enrichment.matches:
            # Branch on accepted matches, not the raw mapping set.
            return _ImportTrackMatchResult(
                label=label,
                ambiguous_providers=enrichment.ambiguous_providers,
                failed_providers=enrichment.failed_providers,
                rate_limited_providers=enrichment.rate_limited_providers,
            )
        best_confidence = max(match.confidence for match in enrichment.matches)
        tier_matches = [
            match for match in enrichment.matches if match.confidence == best_confidence
        ]
        # Match serializer ordering so exported metadata describes the chosen primary URI.
        primary_match = min(
            tier_matches,
            key=lambda match: (
                not match.mapping.available,
                -match.mapping.quality,
                match.mapping.provider_domain,
                match.mapping.provider_instance,
                match.mapping.item_id,
            ),
        )
        # Keep sibling mappings only when they resolve to the same exact release.
        matched_track = replace(
            primary_match.track,
            provider_mappings={
                match.mapping
                for match in tier_matches
                if match is primary_match
                or compare_track_evidence(primary_match.track, match.track)
                == TrackMatchConfidence.EXACT
            },
        )
        return _ImportTrackMatchResult(
            label=label,
            entry=media_item_to_playlist_item(matched_track),
            confidence=best_confidence,
            ambiguous_providers=enrichment.ambiguous_providers,
            failed_providers=enrichment.failed_providers,
            rate_limited_providers=enrichment.rate_limited_providers,
        )

    async def _original_source_is_playable(
        self,
        item: PlaylistItem,
        allowed_provider_instances: Mapping[str, str],
        failed_source_instances: set[str],
    ) -> tuple[bool, ProviderMappingInfo | None, frozenset[tuple[str, str]]]:
        """
        Check whether an imported entry's original source is still usable.

        Performs authoritative provider lookups on the entry's own references.
        Domain-only or foreign-instance references expand only within the caller's
        allowed instances, and unverifiable providers stay inconclusive rather than
        being treated as missing.

        Returns the normalized mapping to persist for bare, domain-only, or
        foreign-instance entries, plus any exact ``(instance_id, item_id)`` pairs
        confirmed dead during this pass.

        :param failed_source_instances: Instances that already failed transiently in
            this pass and should be skipped here too.
        """
        candidates: list[tuple[str, str, bool]] = []
        seen: set[tuple[str, str]] = set()
        confirmed_dead: set[tuple[str, str]] = set()
        for prov_info in item.providers:
            # Normalize domain-only or foreign-instance references to the confirming
            # allowed instance.
            needs_provider_metadata = (
                not prov_info.instance_id or prov_info.instance_id not in allowed_provider_instances
            )
            for instance_id in self._allowed_instances_for(
                prov_info.instance_id, prov_info.domain, allowed_provider_instances
            ):
                key = (instance_id, prov_info.item_id)
                if key not in seen:
                    seen.add(key)
                    candidates.append((instance_id, prov_info.item_id, needs_provider_metadata))
        if not item.providers:
            # Bare MA URIs without #EXTPROV need path parsing to build candidates.
            with suppress(InvalidProviderURI, InvalidProviderID, IndexError, ValueError):
                _, provider_instance_or_domain, raw_item_id = await parse_uri(item.path)
                # Raw builtin stream URLs already reconstruct their mapping from the path.
                needs_provider_metadata = provider_instance_or_domain != "builtin"
                # Bare URIs have no separate domain fallback for disallowed instances.
                for instance_id in self._allowed_instances_for(
                    provider_instance_or_domain,
                    provider_instance_or_domain,
                    allowed_provider_instances,
                ):
                    candidates.append((instance_id, raw_item_id, needs_provider_metadata))
        # Track whether any candidate stayed inconclusive.
        any_unverifiable = False
        for provider_instance, provider_item_id, needs_provider_metadata in candidates:
            if provider_instance in failed_source_instances:
                # Skip instances that already failed transiently in this pass.
                any_unverifiable = True
                continue
            provider = self.mass.get_provider(provider_instance, return_unavailable=True)
            if provider is None or not provider.available:
                # Unloaded or unavailable allowed providers are inconclusive, not dead.
                any_unverifiable = True
                continue
            try:
                hydrated = await self.mass.music.tracks.get_provider_item(
                    provider_item_id,
                    provider.instance_id,
                    force_refresh=True,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except MediaNotFoundError, InvalidProviderID:
                # Missing or malformed ids are permanently dead for this provider.
                confirmed_dead.add((provider.instance_id, provider_item_id))
                continue
            except InvalidDataError:
                if provider_item_id.startswith(
                    BUILTIN_URL_SCHEMES
                ) and await self._stream_url_confirmed_gone(provider_item_id):
                    # Only a terminal HTTP failure proves a builtin stream URL is gone.
                    confirmed_dead.add((provider.instance_id, provider_item_id))
                    continue
                any_unverifiable = True
                continue
            except (
                ResourceTemporarilyUnavailable,
                RetriesExhausted,
                ProviderUnavailableError,
                ClientError,
                OSError,
                TimeoutError,
            ):
                # Cache transient verification failures and keep trying siblings.
                failed_source_instances.add(provider.instance_id)
                any_unverifiable = True
                continue
            else:
                if not needs_provider_metadata:
                    return True, None, frozenset(confirmed_dead)
                # Persist the confirmed mapping for bare, domain-only, or foreign
                # instance references.
                own_mapping = next(
                    (
                        pm
                        for pm in hydrated.provider_mappings
                        if pm.provider_instance == provider.instance_id
                    ),
                    None,
                )
                # Only persist audio format fields when the provider supplied them.
                audio_format = own_mapping.audio_format if own_mapping else None
                return (
                    True,
                    ProviderMappingInfo(
                        domain=provider.domain,
                        item_id=provider_item_id,
                        instance_id=provider.instance_id,
                        content_type=audio_format.content_type.value if audio_format else "",
                        sample_rate=audio_format.sample_rate if audio_format else 0,
                        bit_depth=audio_format.bit_depth if audio_format else 0,
                        bit_rate=(audio_format.bit_rate or 0) if audio_format else 0,
                    ),
                    frozenset(confirmed_dead),
                )
        if any_unverifiable:
            # Any inconclusive candidate keeps the entry playable.
            return True, None, frozenset(confirmed_dead)
        return False, None, frozenset(confirmed_dead)

    async def _stream_url_confirmed_gone(self, url: str) -> bool:
        """
        Return whether a stream URL is confirmed to no longer exist.

        Only terminal 404/410 responses count; HEAD results are confirmed with a
        ranged GET.
        """
        if not url.startswith(("http://", "https://")):
            return False
        encoded_url = encoded_request_url(url)
        head_status: int | None = None
        with suppress(ClientError, TimeoutError):
            async with self.mass.http_session.head(
                encoded_url,
                allow_redirects=True,
                timeout=ClientTimeout(total=10),
            ) as resp:
                head_status = resp.status
        if head_status not in (404, 410, 405, 501):
            return False
        with suppress(ClientError, TimeoutError):
            async with self.mass.http_session.get(
                encoded_url,
                allow_redirects=True,
                headers={"Range": "bytes=0-0"},
                timeout=ClientTimeout(total=10),
            ) as resp:
                return resp.status in (404, 410)
        return False

    def _allowed_instances_for(
        self, instance_id: str, domain: str, allowed_provider_instances: Mapping[str, str]
    ) -> list[str]:
        """
        Expand an entry's provider reference to allowed instance ids.

        Keeps exact allowed instances. Domain-only or foreign-instance references
        expand only across allowed streaming instances of the same domain.
        """
        if instance_id and instance_id in allowed_provider_instances:
            return [instance_id]
        if not self._domain_is_streaming(domain, allowed_provider_instances):
            return []
        return [
            allowed_instance_id
            for allowed_instance_id, allowed_domain in allowed_provider_instances.items()
            if allowed_domain == domain
        ]

    def _domain_is_streaming(
        self, domain: str, allowed_provider_instances: Mapping[str, str]
    ) -> bool:
        """
        Return whether providers of this domain share a single portable catalog.

        Defaults to ``True`` when no allowed instance of the domain can be resolved.

        :param domain: The provider domain to check.
        :param allowed_provider_instances: ``(instance_id, domain)`` pairs to search.
        """
        for allowed_instance_id, allowed_domain in allowed_provider_instances.items():
            if allowed_domain != domain:
                continue
            if provider := self.mass.get_provider(
                allowed_instance_id, return_unavailable=True, provider_type=MusicProvider
            ):
                return provider.is_streaming_provider
        return True

    def _get_stored_item(
        self, item: PlaylistItem, stored_by_media_type: Mapping[str, Mapping[str, StoredItem]]
    ) -> StoredItem | None:
        """
        Return the stored details of a manually added playlist entry, if it is one.

        :param item: The playlist entry as parsed from an M3U file.
        :param stored_by_media_type: Stored items per media type, each keyed on item_id.
        """
        prov_mapping = next((x for x in item.providers if x.domain == self.domain), None)
        if prov_mapping is None:
            return None
        media_type = (item.metadata or {}).get("media_type", "")
        return stored_by_media_type.get(media_type, {}).get(prov_mapping.item_id)

    def _stored_details_differ(
        self, item: PlaylistItem, stored_by_media_type: Mapping[str, Mapping[str, StoredItem]]
    ) -> bool:
        """
        Return True when a playlist entry no longer carries its manually set name or image.

        :param item: The playlist entry as parsed from an M3U file.
        :param stored_by_media_type: Stored items per media type, each keyed on item_id.
        """
        stored_item = self._get_stored_item(item, stored_by_media_type)
        if stored_item is None:
            return False
        # an M3U file cannot hold the surrounding whitespace of a name, so comparing
        # against the raw stored name would report a difference that no rewrite can settle
        if stored_item["name"].strip() != (item.metadata or {}).get("name"):
            return True
        # a stored item without an image is not a difference: cover art from the stream
        # is a valid fallback for as long as the user has set no image of their own
        if image_url := stored_item.get("image_url"):
            # only the thumbnail counts: the same url as another image type still leaves
            # the stream's cover art as the one that shows
            return not any(
                image.type == ImageType.THUMB.value and image.path == image_url
                for image in item.images
            )
        return False

    def _restore_stored_details(
        self, item: PlaylistItem, stored_by_media_type: Mapping[str, Mapping[str, StoredItem]]
    ) -> None:
        """
        Write the manually set name and image of a playlist entry back into it.

        :param item: The playlist entry to update in place.
        :param stored_by_media_type: Stored items per media type, each keyed on item_id.
        """
        stored_item = self._get_stored_item(item, stored_by_media_type)
        if stored_item is None:
            return
        name = stored_item["name"]
        item.metadata = {**(item.metadata or {}), "name": name}
        # #EXTINF holds "<artists> - <name>" for a track and the plain name for a radio
        # station, which has no artists; mirror how the entry would have been written
        item.title = f"{', '.join(x.name for x in item.artists)} - {name}" if item.artists else name
        if image_url := stored_item.get("image_url"):
            item.images = [
                ImageInfo(
                    type=ImageType.THUMB.value,
                    path=image_url,
                    provider=self.domain,
                    remotely_accessible=image_url.startswith("http"),
                ),
                *(x for x in item.images if x.type != ImageType.THUMB.value),
            ]

    def _apply_stored_details(self, media_item: Track | Radio) -> None:
        """Apply the name and image stored for a manually added track or radio station."""
        key = CONF_KEY_RADIOS if isinstance(media_item, Radio) else CONF_KEY_TRACKS
        stored_items: list[StoredItem] = self.mass.config.get(key, [])
        stored_item = next(
            (x for x in stored_items if x["item_id"] == media_item.item_id),
            None,
        )
        if stored_item is None:
            return
        media_item.name = stored_item["name"]
        if image_url := stored_item.get("image_url"):
            # the stored image replaces any cover art on the stream, so exactly one
            # thumbnail is left to serialise into a playlist entry
            media_item.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=image_url,
                        provider=self.domain,
                        remotely_accessible=image_url.startswith("http"),
                    ),
                    *(x for x in (media_item.metadata.images or []) if x.type != ImageType.THUMB),
                ]
            )

    async def _resolve_url(self, url: str) -> str:
        """
        Resolve a URL to the actual stream URL.

        ffprobe cannot analyze PLS/M3U files directly as it sees them as text.
        This method extracts the actual audio stream URL from playlist files.

        :param url: The URL to check and potentially resolve.
        :returns: The resolved stream URL, or the original URL if not a playlist.
        """
        parsed = urlparse(url)
        path_lower = parsed.path.lower()
        is_playlist = path_lower.endswith(".pls")
        if not is_playlist:
            return url

        try:
            playlist_items = await fetch_playlist(self.mass, url, raise_on_hls=False)
            for item in playlist_items:
                if item.is_url:
                    return item.path
        except (InvalidDataError, IsHLSPlaylist) as err:
            self.logger.debug("Failed to resolve playlist URL %s: %s", url, err)

        return url

    @staticmethod
    def _ensure_stream_url(item_id: str) -> None:
        """
        Guard against a builtin track or radio that points at a local filesystem path.

        The builtin provider streams remote URLs only. Local files belong to a
        filesystem music provider, which is set up and access-controlled separately.

        :param item_id: The track/radio identifier, expected to be a stream URL.
        :raises MediaNotFoundError: If item_id is not an http(s)/rtsp/rtmp URL.
        """
        if not item_id.startswith(BUILTIN_URL_SCHEMES):
            raise MediaNotFoundError(
                "The builtin provider only supports stream URLs "
                "(http, https, rtsp, rtmp), not local file paths"
            )

    @staticmethod
    def _ensure_remote_image_url(image_url: str) -> None:
        """
        Guard against a manual item image that points at a local filesystem path.

        A manually added track or radio image must be an http(s) URL or data URI. A local
        path would let the image route read an arbitrary server file.

        :param image_url: The image reference supplied for a manual item.
        :raises MediaNotFoundError: If image_url is not an http(s) URL or data URI.
        """
        if not image_url.startswith(REMOTE_IMAGE_PREFIXES):
            raise MediaNotFoundError(
                "The builtin provider only supports http(s) image URLs or data URIs "
                "for manual items"
            )

    async def _get_media_info(self, url: str, force_refresh: bool = False) -> AudioTags:
        """Retrieve mediainfo for url."""
        # never hand a local filesystem path to ffprobe: the builtin provider streams
        # remote URLs only, and this is the single choke point every track/radio
        # resolve and stream call passes through
        self._ensure_stream_url(url)
        # do we have some cached info for this url ?
        cached_info = await self.mass.cache.get(
            url, provider=self.instance_id, category=CACHE_CATEGORY_MEDIA_INFO
        )
        if cached_info and not force_refresh:
            return AudioTags.parse(cached_info)
        resolved_url = await self._resolve_url(url)
        # a .pls can resolve to a nested entry, so re-check: a file:// entry must
        # never reach ffprobe
        self._ensure_stream_url(resolved_url)
        # parse info with ffprobe (and store in cache)
        media_info = await async_parse_tags(resolved_url)
        if "authSig" in url:
            media_info.has_cover_image = False
        await self.mass.cache.set(
            url, media_info.raw, provider=self.instance_id, category=CACHE_CATEGORY_MEDIA_INFO
        )
        return media_info

    async def _has_embedded_cover(self, url: str) -> bool:
        """Return whether url is already known as a stream with a cover inside."""
        # only look in the cache: the url may just as well be a picture, which must not be probed
        cached_info = await self.mass.cache.get(
            url,
            provider=self.instance_id,
            category=CACHE_CATEGORY_MEDIA_INFO,
            allow_bypass=False,
        )
        if not cached_info:
            return False
        media_info = AudioTags.parse(cached_info)
        # extracting a cover reads the stream to its end, which a live stream does not have
        return media_info.has_cover_image and not _is_live_stream(media_info)

    async def _get_builtin_playlist_random_favorite_tracks(self) -> list[Track]:
        # favorites are personal, so the cached playlist is keyed on the user asking
        user = get_current_user()
        return await self._random_favorite_tracks(user.user_id if user else None)

    @use_cache(expiration=120, category=CACHE_CATEGORY_PLAYLISTS)
    async def _random_favorite_tracks(self, user_id: str | None) -> list[Track]:
        """
        Return the calling user's favorite tracks in random order, cached per user.

        :param user_id: Only shapes the cache key: favorites are personal, the query reads
            the calling user's own.
        """
        result: list[Track] = []
        res = await self.mass.music.tracks.library_items(
            favorite=True, limit=250000, sort_field=SortField.RANDOM_PLAY_COUNT, summary=False
        )
        for idx, item in enumerate(res, 1):
            item.position = idx
            result.append(item)
        return result

    @use_cache(expiration=120, category=CACHE_CATEGORY_PLAYLISTS)
    async def _get_builtin_playlist_random_tracks(self) -> list[Track]:
        result: list[Track] = []
        res = await self.mass.music.tracks.library_items(
            limit=500, sort_field=SortField.RANDOM_PLAY_COUNT, summary=False
        )
        for idx, item in enumerate(res, 1):
            item.position = idx
            result.append(item)
        return result

    @use_cache(expiration=3600, category=CACHE_CATEGORY_PLAYLISTS)
    async def _get_builtin_playlist_random_album(self) -> list[Track]:
        for random_album in await self.mass.music.albums.get_library_items_by_query(
            limit=1,
            sort_field=SortField.RANDOM,
            extra_query_parts=["album_type != :excluded_album_type"],
            extra_query_params={"excluded_album_type": "single"},
        ):
            tracks = await self.mass.music.albums.tracks(
                random_album.item_id, random_album.provider, limit=None
            )
            for idx, track in enumerate(tracks, 1):
                track.position = idx
            return tracks
        return []

    @use_cache(expiration=3600, category=CACHE_CATEGORY_PLAYLISTS)
    async def _get_builtin_playlist_random_artist(self) -> list[Track]:
        for source in ("library", "top"):
            for min_tracks_required in (25, 10, 5, 1):
                for random_artist in await self.mass.music.artists.library_items(
                    limit=25, sort_field=SortField.RANDOM, summary=False
                ):
                    if source == "library":
                        tracks = await self.mass.music.artists.tracks(
                            random_artist.item_id, "library", limit=None
                        )
                    else:
                        tracks = await self.mass.music.artists.top_tracks(
                            random_artist.item_id, random_artist.provider, limit=None
                        )
                    if len(tracks) < min_tracks_required:
                        continue
                    for idx, track in enumerate(tracks, 1):
                        track.position = idx
                    return tracks
        return []

    async def _get_builtin_playlist_recently_played(self) -> list[Track]:
        result: list[Track] = []
        recent_tracks = await self.mass.music.recently_played(100, [MediaType.TRACK])
        # "library" rows have no provider instance to resolve, so read them from the db in one go
        library_ids = [int(x.item_id) for x in recent_tracks if x.provider == "library"]
        library_tracks: dict[str, Track] = {}
        if library_ids:
            library_tracks = {
                track.item_id: track
                for track in await self.mass.music.tracks.get_library_items_by_query(
                    extra_query_parts=["tracks.item_id IN :item_ids"],
                    extra_query_params={"item_ids": library_ids},
                    in_library_only=False,
                )
            }
        for idx, item in enumerate(recent_tracks, 1):
            if item.provider == "library":
                # pop so a track played by several users is listed once (newest play first)
                if track := library_tracks.pop(item.item_id, None):
                    track.position = idx
                    result.append(track)
                continue
            if not (item_provider := self.mass.get_provider(item.provider)):
                continue
            track = Track(
                item_id=item.item_id,
                provider=item.provider,
                name=item.name,
                provider_mappings={
                    ProviderMapping(
                        item_id=item.item_id,
                        provider_domain=item_provider.domain,
                        provider_instance=item_provider.instance_id,
                    )
                },
            )
            if item.image:
                track.metadata.add_image(item.image)
            track.position = idx
            result.append(track)
        return result

    @use_cache(expiration=60, category=CACHE_CATEGORY_PLAYLISTS)
    async def _get_builtin_playlist_recently_added_tracks(self) -> list[Track]:
        result: list[Track] = []
        recent_tracks = await self.mass.music.recently_added_tracks(100)
        for idx, track in enumerate(recent_tracks, 1):
            track.position = idx
            result.append(track)
        return result

    async def _get_builtin_playlist_infinite_mix(self) -> list[Track]:
        """Return 25 random library tracks for the Infinite Mix dynamic playlist."""
        return await self._infinite_mix_tracks(favorite=None)

    async def _get_builtin_playlist_infinite_mix_favorites(self) -> list[Track]:
        """Return 25 random favorited tracks for the Infinite Mix (favorites) dynamic playlist."""
        return await self._infinite_mix_tracks(favorite=True)

    async def _infinite_mix_tracks(self, *, favorite: bool | None) -> list[Track]:
        """
        Return up to 25 random (optionally favorited) library tracks for an Infinite Mix.

        :param favorite: Restrict to favorited tracks when True; all library tracks when None.
        """
        # over-fetch when a recency filter is published so dropping recently-played tracks still
        # leaves a full mix; the pool is trimmed back to the mix size after filtering
        limit = 25 * 3 if get_track_filter() is not None else 25
        candidates = list(
            await self.mass.music.tracks.library_items(
                favorite=favorite, limit=limit, sort_field=SortField.RANDOM, summary=False
            )
        )
        tracks = filter_tracks(candidates)[:25]
        for idx, track in enumerate(tracks, 1):
            track.position = idx
        return tracks

    async def _get_builtin_playlist_tracks(
        self, builtin_playlist_id: str
    ) -> list[Track] | UniqueList[Track]:
        """Get all playlist tracks for given builtin playlist id."""
        try:
            return await {
                ALL_FAVORITE_TRACKS: self._get_builtin_playlist_random_favorite_tracks,
                RANDOM_TRACKS: self._get_builtin_playlist_random_tracks,
                RANDOM_ALBUM: self._get_builtin_playlist_random_album,
                RANDOM_ARTIST: self._get_builtin_playlist_random_artist,
                RECENTLY_PLAYED: self._get_builtin_playlist_recently_played,
                RECENTLY_ADDED_TRACKS: self._get_builtin_playlist_recently_added_tracks,
                INFINITE_MIX: self._get_builtin_playlist_infinite_mix,
                INFINITE_MIX_FAVORITES: self._get_builtin_playlist_infinite_mix_favorites,
            }[builtin_playlist_id]()
        except KeyError:
            raise MediaNotFoundError(f"No built in playlist: {builtin_playlist_id}")

    def _playlist_file(self, playlist_id: str) -> str:
        """
        Return the path of a playlist's M3U file inside the playlists folder.

        :param playlist_id: The provider-side playlist id, used verbatim as the file name.
        :raises MediaNotFoundError: The id is not a plain file name and would reach elsewhere.
        """
        # a playlist id doubles as its file name, so anything with a path separator
        # ("../x", "./x", an absolute path) or a null byte must not become a file path
        if (
            playlist_id in ("", os.curdir, os.pardir)
            or "\x00" in playlist_id
            or os.sep in playlist_id
            or (os.altsep is not None and os.altsep in playlist_id)
        ):
            raise MediaNotFoundError(f"Playlist not found: {playlist_id}")
        return os.path.join(self._playlists_dir, f"{playlist_id}.m3u")

    async def _read_m3u_file(self, playlist_id: str) -> str:
        """Read the raw M3U file content for a playlist."""
        playlist_file = self._playlist_file(playlist_id)
        # Hold the same lock delete uses for the existence check and open.
        async with self._playlist_lock:
            if not await asyncio.to_thread(os.path.isfile, playlist_file):
                return ""
            async with aiofiles.open(playlist_file, encoding="utf-8") as _file:
                result: str = await _file.read()
                return result

    async def _get_playlist_generation(self, playlist_id: str) -> int | None:
        """
        Return the current creation generation for a playlist's M3U file.

        Bumped whenever a new file is created under this sanitized ID. Returns
        ``None`` when the file does not currently exist.

        :param playlist_id: The provider-side playlist ID to fingerprint.
        """
        playlist_file = self._playlist_file(playlist_id)
        if not await asyncio.to_thread(os.path.isfile, playlist_file):
            return None
        return self._playlist_generations.get(playlist_id, 0)

    async def _reserve_playlist_file(
        self,
        name: str,
        entries: list[PlaylistItem],
        playlist_image_url: str | None = None,
    ) -> tuple[str, int]:
        """
        Reserve a unique playlist ID and write its initial M3U file with given content.

        Claims and writes each candidate ID while holding that playlist's edit lock,
        so concurrent edits cannot overwrite a newly created file.

        :param name: The playlist's display name, used to derive its sanitized id.
        :param entries: The initial playlist items to write.
        :param playlist_image_url: Optional playlist image URL to embed in the header.
        """
        base_id = sanitize_playlist_filename(name)
        playlist_id = base_id
        counter = 1
        while True:
            async with self._get_playlist_lock(playlist_id), self._playlist_lock:
                if not await asyncio.to_thread(os.path.isfile, self._playlist_file(playlist_id)):
                    # Bump the generation before creating a new file under this ID.
                    generation = self._playlist_generations[playlist_id] = (
                        self._playlist_generations.get(playlist_id, 0) + 1
                    )
                    await self._write_m3u_file_locked(
                        playlist_id, name, entries, playlist_image_url
                    )
                    return playlist_id, generation
            playlist_id = f"{base_id} ({counter})"
            counter += 1

    async def _write_m3u_file(
        self,
        playlist_id: str,
        playlist_name: str,
        entries: list[PlaylistItem],
        playlist_image_url: str | None = None,
    ) -> None:
        """Write an M3U playlist file to disk."""
        async with self._playlist_lock:
            await self._write_m3u_file_locked(
                playlist_id, playlist_name, entries, playlist_image_url
            )

    async def _write_m3u_file_locked(
        self,
        playlist_id: str,
        playlist_name: str,
        entries: list[PlaylistItem],
        playlist_image_url: str | None = None,
    ) -> None:
        """
        Write an M3U playlist file to disk, assuming the caller already holds `_playlist_lock`.

        :param playlist_id: The provider-side playlist ID to write.
        :param playlist_name: The playlist's display name to embed in the M3U header.
        :param entries: The playlist items to write.
        :param playlist_image_url: Optional playlist image URL to embed in the M3U header.
        """
        m3u_content = generate_m3u(playlist_name, entries, playlist_image_url)
        playlist_file = self._playlist_file(playlist_id)
        async with aiofiles.open(playlist_file, "w", encoding="utf-8") as _file:
            await _file.write(m3u_content)

    def _get_playlist_lock(self, playlist_id: str) -> asyncio.Lock:
        """Get or create a per-playlist lock for concurrent access protection."""
        if playlist_id not in self._playlist_locks:
            self._playlist_locks[playlist_id] = asyncio.Lock()
        return self._playlist_locks[playlist_id]

    async def _resolve_playlist_item(self, item: PlaylistItem) -> MediaItemType | None:
        """
        Resolve a PlaylistItem to a MediaItem.

        Constructs from stored metadata first. If no providers are available,
        falls back to a library lookup by domain.
        """
        media_item = construct_media_item_from_playlist_item(item, self.mass)
        if media_item is None:
            return None
        # if at least one provider mapping is available, we're done
        if any(pm.available for pm in media_item.provider_mappings):
            return media_item
        # all stored provider instances are unavailable - try library lookup by domain
        media_type = MediaType((item.metadata or {}).get("media_type", "track"))
        if media_type == MediaType.SOUND_EFFECT:
            return media_item
        media_controller = self.mass.music.get_controller(media_type)
        # the entry's own instances first: another instance of the domain can hold
        # a different track under the same item id
        lookups = [(p.item_id, p.instance_id) for p in item.providers if p.instance_id]
        lookups += [(p.item_id, p.domain) for p in item.providers]
        for item_id, prov_ref in lookups:
            try:
                library_item = await media_controller.get_library_item_by_prov_id(item_id, prov_ref)
                if library_item is not None:
                    return library_item
            except InvalidDataError, KeyError, NotImplementedError:
                continue
        # return unresolved media item so the entry still shows in the playlist
        return media_item

    async def _get_user_playlist_tracks(
        self, prov_playlist_id: str, page: int
    ) -> list[PlaylistPlayableItem]:
        """Get user-created playlist tracks with caching and parallel resolution."""
        playlist_file = self._playlist_file(prov_playlist_id)
        # use file mtime as cache checksum so edits invalidate the cache; nanosecond
        # resolution avoids two writes within the same second (e.g. import immediately
        # followed by a background match) sharing a checksum and hiding the second write
        try:
            stat = await asyncio.to_thread(os.stat, playlist_file)
            cache_checksum = str(stat.st_mtime_ns)
        except OSError:
            cache_checksum = "0"
        # entries resolve against the music sources that are up, so a source loading or
        # going down builds the page again
        music_sources = sorted(
            prov.instance_id
            for prov in self.mass.providers
            if prov.type == ProviderType.MUSIC and prov.available
        )
        cache_checksum = f"{cache_checksum}|{','.join(music_sources)}"

        cache_key = f"playlist_tracks.{prov_playlist_id}.{page}"
        cached = await self.mass.cache.get(
            cache_key,
            provider=self.instance_id,
            checksum=cache_checksum,
            category=CACHE_CATEGORY_PLAYLISTS,
        )
        if cached is not None:
            # cached data is a list of dicts, deserialize back to media items
            return [
                cast("PlaylistPlayableItem", media_from_dict(item_dict))
                if isinstance(item_dict, dict)
                else item_dict
                for item_dict in cached
            ]

        async with self._get_playlist_lock(prov_playlist_id):
            m3u_data = await self._read_m3u_file(prov_playlist_id)
        all_items = parse_m3u(m3u_data)
        page_size = 500
        start = page * page_size
        if start >= len(all_items):
            return []
        page_items = all_items[start : start + page_size]

        # resolve items in parallel with bounded concurrency
        semaphore = asyncio.Semaphore(50)

        async def _resolve(index: int, item: PlaylistItem) -> PlaylistPlayableItem | None:
            async with semaphore:
                try:
                    media_item = await self._resolve_playlist_item(item)
                    if media_item is None:
                        return None
                    if media_item.media_type not in PLAYLIST_MEDIA_TYPES:
                        self.logger.warning(
                            "Unsupported media type in playlist %s: %s",
                            prov_playlist_id,
                            type(media_item),
                        )
                        return None
                    playlist_item = cast("PlaylistPlayableItem", media_item)
                    playlist_item.position = index
                    return playlist_item
                except (
                    MediaNotFoundError,
                    InvalidDataError,
                    ProviderUnavailableError,
                ) as err:
                    self.logger.warning(
                        "Skipping %s in playlist %s: %s",
                        item.path,
                        prov_playlist_id,
                        str(err),
                    )
                return None

        tasks = [_resolve(start + idx + 1, item) for idx, item in enumerate(page_items)]
        resolved = await asyncio.gather(*tasks)
        result = [item for item in resolved if item is not None]

        await self.mass.cache.set(
            key=cache_key,
            data=result,
            expiration=3600 * 24,
            provider=self.instance_id,
            checksum=cache_checksum,
            category=CACHE_CATEGORY_PLAYLISTS,
        )
        return result

    async def _usable_listed_tracks(
        self, uris: list[str], listed_items: Mapping[str, PlaylistPlayableItem]
    ) -> dict[str, Track]:
        """Return the listed tracks, by uri, that can be saved without looking them up."""
        usable: dict[str, Track] = {}
        user = get_current_user()
        hidden_sources = hidden_music_sources(self.mass, user) if user else set()
        # per provider, the uri of each item id
        uri_by_id: dict[str, dict[str, str]] = defaultdict(dict)
        for uri in uris:
            await asyncio.sleep(0)  # yield to eventloop
            track = listed_items.get(uri)
            if not isinstance(track, Track) or not _is_listed_in_full(track):
                continue
            _, provider_instance_id_or_domain, item_id = await parse_uri(uri)
            if provider_instance_id_or_domain in ("library", EXTERNAL_ID_PROVIDER):
                continue
            # a track that is also on a source this user may not see is looked up on one they may
            if not hidden_sources.isdisjoint(m.provider_instance for m in track.provider_mappings):
                continue
            usable[uri] = track
            uri_by_id[provider_instance_id_or_domain][item_id] = uri
        # a track of the library is looked up there, for the mappings of all its sources
        for provider, uris_of_provider in uri_by_id.items():
            for item_ids in batched(uris_of_provider, _LIBRARY_QUERY_BATCH_SIZE, strict=False):
                for library_track in await self.mass.music.tracks.get_library_items_by_prov_id(
                    provider_instance_id_or_domain=provider,
                    provider_item_ids=list(item_ids),
                    limit=0,
                ):
                    await asyncio.sleep(0)  # yield to eventloop
                    if not has_visible_source(self.mass, library_track.provider_mappings, user):
                        continue
                    for mapping in library_track.provider_mappings:
                        if provider in (mapping.provider_instance, mapping.provider_domain):
                            usable.pop(uris_of_provider.get(mapping.item_id, ""), None)
        return usable

    async def _build_m3u_entry_from_uri(self, uri: str) -> PlaylistItem:
        """Fetch a media item by URI and convert it to a PlaylistItem with full metadata."""
        full_item: MediaItemType | BrowseFolder
        if uri.startswith(f"{EXTERNAL_ID_PROVIDER}://"):
            # a track known only by an external id costs its lookup and nothing more: the
            # entry takes the names of its album and artists as the lookup found them
            _, _, item_id = await parse_uri(uri)
            try:
                full_item = await self.mass.music.tracks.get(
                    item_id, EXTERNAL_ID_PROVIDER, allow_update_metadata=False, recursive=False
                )
            except ProviderUnavailableError as err:
                # an unavailable source ends the save, as one that asks to back off does,
                # instead of the track being left out
                raise ResourceTemporarilyUnavailable(str(err)) from err
        else:
            full_item = await self.mass.music.get_item_by_uri(uri, allow_update_metadata=False)
        if not isinstance(full_item, MediaItem):
            msg = f"Unsupported media type for playlist: {uri}"
            raise InvalidDataError(msg)
        return media_item_to_playlist_item(full_item)

    async def _migrate_playlists(self) -> None:  # noqa: PLR0915
        """
        Repair incomplete or stale entries in the stored playlists.

        Raises RuntimeError when too many entries could not be resolved to keep a broken
        install from rewriting every playlist.
        """
        # fix user playlists that have unresolved URIs, or entries whose
        # manually set name or artwork was lost, by re-saving them with enriched metadata;
        # track entries without an album year get it from the library, in one clean run only:
        # an entry whose track is not in the library would be looked up again on every start
        errors = 0
        fill_album_years = not self.mass.config.get(CONF_KEY_ALBUM_YEARS_FILLED, False)
        # built once: a lookup per entry would rescan the entire config list each time
        stored_by_media_type = {
            MediaType.RADIO.value: {
                x["item_id"]: x for x in self.mass.config.get(CONF_KEY_RADIOS, [])
            },
            MediaType.TRACK.value: {
                x["item_id"]: x for x in self.mass.config.get(CONF_KEY_TRACKS, [])
            },
        }
        for filename in await asyncio.to_thread(os.listdir, self._playlists_dir):
            if not filename.endswith(".m3u"):
                continue
            playlist_id = filename[:-4]  # strip .m3u extension
            async with self._get_playlist_lock(playlist_id):
                m3u_data = await self._read_m3u_file(playlist_id)
                playlist = await self.get_playlist(playlist_id)
                self.logger.debug("Checking playlist '%s' for unresolved entries...", playlist.name)
                update_current_task_progress_text(f"Checking playlist '{playlist.name}'")
                all_items = parse_m3u(m3u_data)
                has_changes = False
                orphaned: set[int] = set()
                for index, item in enumerate(all_items):
                    if _is_orphaned_entry_path(item.path):
                        # leftover text from a value that once contained a line break: it is no
                        # reference to anything and never will be, so drop it instead of failing
                        # this (and every future) migration run on it
                        self.logger.warning(
                            "Dropping unresolvable entry %s from playlist '%s'",
                            item.path,
                            playlist.name,
                        )
                        orphaned.add(index)
                        has_changes = True
                        continue
                    if _trim_builtin_provider_ids(item, self.domain):
                        has_changes = True
                    force_migration = (
                        item.metadata and item.metadata.get("album") and not item.album
                    )
                    unresolved = bool(force_migration) or not (
                        item.title and item.providers and item.metadata
                    )
                    if not unresolved and not self._stored_details_differ(
                        item, stored_by_media_type
                    ):
                        if fill_album_years and await self._fill_album_year(item):
                            has_changes = True
                        continue
                    self.logger.debug(
                        "Found %s entry in playlist '%s': %s",
                        "unresolved" if unresolved else "outdated",
                        playlist_id,
                        item.path,
                    )
                    try:
                        enriched = await self._build_m3u_entry_from_uri(item.path)
                        item.length = enriched.length
                        item.title = enriched.title
                        item.images = enriched.images
                        item.providers = enriched.providers
                        item.metadata = enriched.metadata
                        item.album = enriched.album
                        item.artists = enriched.artists
                        item.podcast = enriched.podcast
                    except (
                        MediaNotFoundError,
                        InvalidDataError,
                        InvalidProviderURI,
                        ProviderUnavailableError,
                    ) as err:
                        if unresolved:
                            self.logger.warning(
                                "Could not enrich playlist entry %s during migration: %s",
                                item.path,
                                err,
                            )
                            report_current_task_failure(
                                f"Could not enrich playlist entry: {item.path}"
                            )
                            errors += 1
                            continue
                        # an outdated entry is still playable, so failing to reach the stream is
                        # no migration error; restore the stored details without any IO so a
                        # permanently unreachable stream keeps its name and image
                        self.logger.debug(
                            "Could not refresh playlist entry %s, restoring stored details: %s",
                            item.path,
                            err,
                        )
                        self._restore_stored_details(item, stored_by_media_type)
                    else:
                        # writing an entry the refresh did not bring back in step would leave
                        # it outdated, and every later run would rewrite the file again
                        if self._stored_details_differ(item, stored_by_media_type):
                            self._restore_stored_details(item, stored_by_media_type)
                        self.logger.debug("Enriched playlist entry %s", item.path)
                    has_changes = True
                if has_changes:
                    await self._write_m3u_file(
                        playlist_id,
                        playlist.name,
                        [item for idx, item in enumerate(all_items) if idx not in orphaned],
                        self._get_playlist_image_url(playlist),
                    )
                    self.logger.info("Updated playlist '%s' with enriched metadata", playlist.name)
            if errors > 25:
                raise RuntimeError("Too many errors during playlist migration")
        self.logger.info("Playlist migration completed with %d errors", errors)
        if errors == 0 and fill_album_years:
            self.mass.config.set(CONF_KEY_ALBUM_YEARS_FILLED, True)
        # if there were no errors, we can safely unregister the migration task
        if errors == 0 and (current_task_id := get_current_task_id()):
            # defer unregistering the scheduled task to avoid cancelling the current task
            self.mass.call_later(0, self.mass.tasks.unregister_scheduled_task, current_task_id)

    async def _fill_album_year(self, item: PlaylistItem) -> bool:
        """
        Add the album year from the library to a track entry that has none.

        :param item: The playlist entry, updated in place.
        :return: True when the entry was updated.
        """
        metadata = item.metadata
        if (
            not metadata
            or not item.album
            or metadata.get("album_year")
            or metadata.get("media_type", MediaType.TRACK.value) != MediaType.TRACK.value
        ):
            return False
        # the entry's own instances first: another instance of the domain can hold
        # a different track under the same item id
        lookups = [(p.item_id, p.instance_id) for p in item.providers if p.instance_id]
        lookups += [(p.item_id, p.domain) for p in item.providers]
        for item_id, prov_ref in lookups:
            if not item_id:
                continue
            track = await self.mass.music.tracks.get_library_item_by_prov_id(item_id, prov_ref)
            if track is None:
                continue
            album = track.album
            # a track can be on several albums: only take the year of the stored one
            if album and album.year and compare_strings(album.name, item.album.name, strict=False):
                metadata["album_year"] = str(album.year)
                return True
            return False
        return False


def _trim_builtin_provider_ids(item: PlaylistItem, domain: str) -> bool:
    """Trim surrounding whitespace from builtin provider item_ids and paths in place."""
    changed = False
    for prov_mapping in item.providers:
        if prov_mapping.domain != domain:
            continue
        stripped_id = prov_mapping.item_id.strip()
        if stripped_id != prov_mapping.item_id:
            if item.path.endswith(prov_mapping.item_id):
                item.path = item.path[: -len(prov_mapping.item_id)] + stripped_id
            prov_mapping.item_id = stripped_id
            changed = True
    stripped_path = item.path.strip()
    if stripped_path != item.path and any(p.domain == domain for p in item.providers):
        item.path = stripped_path
        changed = True
    return changed


def _is_orphaned_entry_path(path: str) -> bool:
    """Return True if the path is leftover text rather than a reference to a media item."""
    # a URI, URL or file path always carries one of these separators, so a path without
    # any of them cannot resolve to anything - not now and not on a later run either
    return not any(sep in path for sep in ("/", "\\", ":"))


def _is_song(media_info: AudioTags) -> bool:
    """Return True if the stream is as long and as fully tagged as a song."""
    # notification and TTS clips are short or untagged, which is what tells them apart from a
    # music file someone plays by URL. The title/artists/album properties fall back to the
    # filename, so the raw tags are what has to be checked here.
    return (
        (media_info.duration or 0) >= MIN_SONG_DURATION_SECONDS
        and bool(media_info.get("title"))
        and bool(media_info.get("album"))
        and any(media_info.get(tag) for tag in ("artist", "artists", "albumartist", "albumartists"))
    )


def _is_live_stream(media_info: AudioTags) -> bool:
    """Return True if the stream shows it is live: ICY details, or a playlist without a length."""
    # a missing length alone proves nothing: a TTS reply streams without one too.
    # ffprobe reports each ICY header but icy-metaint as a tag, and the titles it reads in the audio
    return any(key.startswith("icy") or key == "streamtitle" for key in media_info.tags) or (
        not media_info.duration and media_info.format in ("hls", "dash")
    )


def _own_thumb(item: MediaItemType) -> MediaItemImage | None:
    """Return the thumb an item holds itself (the image of a track prefers its album's)."""
    return next((img for img in item.metadata.images or () if img.type == ImageType.THUMB), None)


def _split_artist_from_title(item: PlaylistItem) -> PlaylistItem:
    """
    Return a copy of item with a structured artist parsed from its combined EXTINF title.

    Playlists imported from outside Music Assistant only carry a combined "Artist - Title"
    string; the shared track matcher needs a structured artist to search and compare
    candidates against.

    :param item: Parsed PlaylistItem to derive a structured artist for.
    """
    if item.artists or not item.title:
        return item
    artist_name, track_name = parse_extinf_title(item.title)
    if not artist_name or not track_name:
        return item
    return replace(
        item,
        title=track_name,
        artists=[
            ArtistInfo(name=artist_name, provider_domain="", item_id="", provider_instance="")
        ],
    )


def _entry_label(item: Track | PlaylistItem) -> str:
    """Return a readable "artist - title" label for a report."""
    if isinstance(item, Track):
        return f"{item.artist_str} - {item.name}" if item.artist_str else item.name
    artist_name, track_name = parse_extinf_title(item.title)
    if artist_name and track_name:
        return f"{artist_name} - {track_name}"
    return track_name or item.title or item.path


def _build_import_report(
    playlist_name: str,
    total: int,
    counts: Mapping[str, int],
    substitutions: Sequence[tuple[str, str, str]],
    unmatched_items: Sequence[tuple[str, str]],
    provider_issues: Sequence[tuple[str, str]],
) -> str:
    """Build the human-readable Markdown report for an import matching task."""
    name = escape_markdown(playlist_name)
    matched = counts["exact"] + counts["same_recording"] + counts["best_effort"]
    lines = [
        "## Playlist import matching complete",
        "",
        f"Retained **{counts['retained']}** original entries and matched **{matched}** of the "
        f"remaining **{total - counts['retained']}** items in **{name}**.",
        "",
        "| Result | Items |",
        "| --- | ---: |",
        f"| Retained | {counts['retained']} |",
        f"| Exact release | {counts['exact']} |",
        f"| Same recording | {counts['same_recording']} |",
        f"| Best effort | {counts['best_effort']} |",
        f"| Ambiguous | {counts['ambiguous']} |",
        f"| Unmatched | {counts['unmatched']} |",
    ]
    if counts["concurrent_edit"]:
        lines.append(
            f"| Skipped (playlist changed during matching) | {counts['concurrent_edit']} |"
        )
    _add_report_table(lines, "Substitutions", ("Original", "Substitute", "Match"), substitutions)
    _add_report_table(lines, "Unmatched items", ("Item", "Reason"), unmatched_items)
    _add_report_table(lines, "Provider lookup issues", ("Track", "Issue"), provider_issues)
    return "\n".join(lines)


def _is_listed_in_full(track: Track) -> bool:
    """Return whether a listed track has all details that its playlist entry keeps."""
    album = track.album
    if not (track.duration and track.artists and album and album.year):
        return False
    if track.get_external_id(ExternalID.ISRC) is None:
        return False
    # a service can list the name of an artist or album in place of its id, and the listing of
    # a library album refers to that album by its id in the library
    return all(
        item.provider != "library" and item.item_id != item.name for item in (*track.artists, album)
    )


def _add_report_table(
    lines: list[str],
    title: str,
    headers: tuple[str, ...],
    rows: Sequence[tuple[str, ...]],
) -> None:
    """Append a Markdown report table when it has rows."""
    if not rows:
        return
    visible_rows = rows[:_IMPORT_REPORT_DETAIL_LIMIT]
    lines.extend(
        (
            "",
            f"### {title}",
            "",
            f"| {' | '.join(headers)} |",
            f"| {' | '.join('---' for _ in headers)} |",
        )
    )
    lines.extend(
        f"| {' | '.join(escape_markdown(value, table=True) for value in row)} |"
        for row in visible_rows
    )
    if omitted_count := len(rows) - len(visible_rows):
        lines.extend(("", f"_{omitted_count} additional rows omitted._"))
