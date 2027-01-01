"""Main Spotify provider implementation."""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, cast

import aiohttp
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.media_items.metadata import MediaItemChapter
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_ENTRY_UNOFFICIAL_PROVIDER
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.app_vars import app_var
from music_assistant.helpers.external_ids import (
    barcode_to_upc,
    is_valid_barcode,
    is_valid_isrc,
    normalize_external_id,
)
from music_assistant.helpers.json import SerializableType
from music_assistant.helpers.playlists import validate_playlist_block_move
from music_assistant.helpers.throttle_retry import (
    Burst,
    RequestPriority,
    ThrottlerManager,
    current_priority,
)
from music_assistant.helpers.util import collect_cooperatively, lock
from music_assistant.models.music_provider import (
    ARTIST_ALBUMS_LIMIT,
    MusicProvider,
    ProviderStreamLimitError,
)
from music_assistant.providers.spotify_connect.base import (
    AUDIO_QUALITY_LOSSLESS,
    AUDIO_QUALITY_OPTIONS,
)

from .backends import (
    LibrespotBackend,
    SoloistBackend,
    SpotifyPlaybackBackend,
    StreamSupersededError,
)
from .constants import (
    AUDIOBOOK_RECHECK_TIMEOUT,
    BACKEND_SOLOIST,
    CACHE_KEY_LIKED_SONG_ORIGINALS,
    CONF_ACCOUNT_COUNTRY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_NAME,
    CONF_AUDIO_QUALITY,
    CONF_AUDIOBOOKS_SUPPORTED,
    CONF_CLIENT_ID,
    CONF_PLAYBACK_BACKEND,
    CONF_PLAYING_ELSEWHERE,
    CONF_REFRESH_TOKEN_DEV,
    CONF_REFRESH_TOKEN_GLOBAL,
    CONF_SPOTIFY_NORMALIZATION,
    CONF_SYNC_AUDIOBOOK_PROGRESS,
    CONF_SYNC_PODCAST_PROGRESS,
    CREDENTIALS_FILE,
    EPISODE_LIST_CHECK_INTERVAL,
    EPISODE_LIST_EXPIRATION,
    EPISODE_PAGE_SIZE,
    EPISODE_PROGRESS_CHECK_INTERVAL,
    GLOBAL_SEARCH_LIMIT,
    GLOBAL_SEARCH_TIMEOUT,
    LIBRARY_FULL_READ_INTERVAL,
    LIKED_SONGS_FAKE_PLAYLIST_ID_PREFIX,
    PLAYING_ELSEWHERE_LEAVE_PLAYING,
    PLAYING_ELSEWHERE_TAKE_OVER,
    PLAYING_ELSEWHERE_TIMEOUT,
    PLAYLIST_ITEM_TYPES,
    PLAYLIST_PAGE_SIZE,
    PLAYLIST_REMOVE_LIMIT,
    SOLOIST_DATA_DIR_NAME,
    SOLOIST_DEVICE_NAME,
)
from .helpers import get_spotify_token
from .parsers import (
    parse_album,
    parse_artist,
    parse_audiobook,
    parse_images,
    parse_playlist,
    parse_podcast,
    parse_podcast_episode,
    parse_track,
)
from .session import SpotifySession

_PLAYLIST_PAGINATION_STATE_LIMIT = 32

# the throttlers of an instance outlive the provider object, so a (re)load of the
# provider does not lift a rate limit the service imposed. Spotify limits per app, so
# the key carries the client id: a changed custom Client ID starts with a clean slate
_THROTTLERS: dict[tuple[str, str, str], ThrottlerManager] = {}


@dataclass(slots=True)
class _PlaylistPaginationState:
    """Hold the synchronization and metadata snapshot for one playlist."""

    lock: asyncio.Lock
    snapshot: dict[str, Any] | None = None


class SpotifyProvider(MusicProvider):
    """Implementation of a Spotify MusicProvider."""

    # Global session (MA's client ID) - always present
    _auth_info_global: dict[str, Any] | None = None
    # Developer session (user's custom client ID) - optional
    _auth_info_dev: dict[str, Any] | None = None
    _sp_user: dict[str, Any] | None = None
    _audiobooks_supported = False
    _playlist_pagination_states: OrderedDict[str, _PlaylistPaginationState]
    _episode_list_locks: dict[str, asyncio.Lock]
    # True if user has configured a custom client ID with valid authentication
    dev_session_active: bool = False
    _global_session: SpotifySession
    _dev_session: SpotifySession
    # monotonic time until which the fallback to the global session is not logged again
    _dev_fallback_logged_until: float = 0.0
    backend: SpotifyPlaybackBackend

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return Config entries to setup this provider.

        Authentication is handled by the setup flow (see setup_flow.py); only the genuine
        options are configurable here.
        """
        # audiobook progress sync is only offered where the account's region supports audiobooks
        audiobooks_supported = bool(getattr(self, "audiobooks_supported", False))
        return (
            CONF_ENTRY_UNOFFICIAL_PROVIDER,
            ConfigEntry(
                key=CONF_SPOTIFY_NORMALIZATION,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                required=False,
                # librespot hands over Spotify's own file untouched, so there is
                # nothing on that backend to normalize with
                hidden=not self._soloist_configured,
            ),
            ConfigEntry(
                key=CONF_AUDIO_QUALITY,
                type=ConfigEntryType.STRING,
                default_value=AUDIO_QUALITY_LOSSLESS,
                required=False,
                options=AUDIO_QUALITY_OPTIONS,
                # librespot streams Spotify's own file untouched, so there is
                # nothing to choose there
                hidden=not self._soloist_configured,
            ),
            ConfigEntry(
                key=CONF_PLAYING_ELSEWHERE,
                type=ConfigEntryType.STRING,
                default_value=PLAYING_ELSEWHERE_TAKE_OVER,
                required=False,
                options=[
                    ConfigValueOption(PLAYING_ELSEWHERE_TAKE_OVER),
                    ConfigValueOption(PLAYING_ELSEWHERE_LEAVE_PLAYING),
                ],
                # librespot fetches each item on its own and never takes the account over
                hidden=not self._soloist_configured,
            ),
            ConfigEntry(
                key=CONF_SYNC_PODCAST_PROGRESS,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                category="sync_options",
            ),
            ConfigEntry(
                key=CONF_SYNC_AUDIOBOOK_PROGRESS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                category="sync_options",
                hidden=not audiobooks_supported,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.cache_dir = os.path.join(self.mass.cache_path, self.instance_id)
        self._playlist_pagination_states = OrderedDict()
        self._episode_list_locks = {}
        # global session (heavy rate limited) and developer session (custom client id)
        self._global_session = self._create_session(
            "global",
            "shared client",
            app_var("spotify_client_id"),
            self.login,
            self._clear_auth_info_global,
            rate_limit=1,
            period=2,
            # all installs without their own Client ID share the quota of one app, so what the
            # user does may go faster, but only for a while: 100 requests read 5000 songs
            burst=Burst(size=100, interval=0.5),
            shared_app=True,
        )
        self._dev_session = self._create_session(
            "dev",
            "custom Client ID",
            str(self.get_setup_value(CONF_CLIENT_ID) or ""),
            self.login_dev,
            self._clear_auth_info_dev,
            rate_limit=30,
            period=30,
            has_fallback=True,
        )

        # playback authorization is independent of the Web API tokens
        self.backend = self._create_backend()
        await self.backend.setup()
        try:
            # try login which will raise if it fails (logs in global session)
            try:
                await self.login()
            except ResourceTemporarilyUnavailable:
                # Spotify does not answer the login right now: load on the stored account
                # details, the first request retries the login through its throttler
                if (stored := self._stored_account()) is None:
                    raise
                self._set_account(stored)
                self.logger.info(
                    "Spotify did not answer the login, loaded with the stored account details"
                )

            # Check if user has a custom client ID with valid dev token
            client_id = self.get_setup_value(CONF_CLIENT_ID)
            dev_token = self.get_setup_value(CONF_REFRESH_TOKEN_DEV)

            if client_id and dev_token and self._sp_user:
                try:
                    await self.login_dev()
                except ResourceTemporarilyUnavailable:
                    # Spotify does not answer for the custom Client ID right now: the first
                    # request on it retries the login, the shared session carries the rest
                    self.logger.info(
                        "Spotify did not answer the login of the custom Client ID, retrying later"
                    )
                self.dev_session_active = True
                self.logger.info("Developer Spotify session active.")

            self._audiobooks_supported = await self._test_audiobook_support()
            if not self._audiobooks_supported:
                self.logger.info(
                    "Audiobook support disabled: Audiobooks are not available in your region. "
                    "See https://support.spotify.com/us/authors/article/audiobooks-availability/ "
                    "for supported countries."
                )
            # login material the other backend left behind is of no further use:
            # remove it — only now that the load succeeded, so a failed load (and
            # its config rollback) still has the working credential
            await asyncio.to_thread(self._remove_unused_playback_credentials)
        except BaseException:
            # a failed load is never registered, so unload() will not run:
            # release whatever the backend acquired (e.g. the shared pulse
            # capture server) before propagating
            with suppress(Exception):
                await self.backend.unload()
            raise

    async def unload(self, is_removed: bool = False) -> None:
        """Handle close/cleanup of the provider."""
        try:
            if (backend := getattr(self, "backend", None)) is not None:
                await backend.unload()
        finally:
            if is_removed:
                for key in [key for key in _THROTTLERS if key[0] == self.instance_id]:
                    del _THROTTLERS[key]
                # Both hold reusable login material - the soloist session in the
                # storage dir, librespot's credential in the cache - so a removed
                # instance keeps neither, even if the teardown above failed.
                await asyncio.to_thread(self._remove_login_material)

    @property
    def spotify_normalization_configured(self) -> bool:
        """
        Return whether the configuration asks Spotify to normalize this audio.

        Only the soloist backend can: librespot hands over Spotify's file
        untouched, so its audio arrives at the master's own level.
        """
        return self._soloist_backend is not None and bool(
            # the default is stated here too: get_value answers with the argument,
            # not the entry's default, if the key was never parsed into the config
            self.config.get_value(CONF_SPOTIFY_NORMALIZATION, True)
        )

    @property
    def catalog_audio_format(self) -> AudioFormat:
        """Return the audio format the tracks and albums of this instance are listed at."""
        quality = self.config.get_value(CONF_AUDIO_QUALITY) or AUDIO_QUALITY_LOSSLESS
        if quality == AUDIO_QUALITY_LOSSLESS and self._soloist_configured:
            # the bit depth Spotify serves is never reported, so lossless is not claimed as hi-res
            return AudioFormat(
                content_type=ContentType.FLAC,
                codec_type=ContentType.FLAC,
                sample_rate=44100,
                bit_depth=16,
                channels=2,
            )
        return AudioFormat(content_type=ContentType.OGG, bit_rate=320)

    def delivers_normalized_audio(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether Spotify's own loudness normalization handles this audio.

        The session serving this item's queue answers for itself. The engine reads
        its settings only at startup, so a setting changed mid-playback must not make
        the streams core normalize on top of what the engine is still doing - it
        takes effect on the next playback instead.

        :param streamdetails: Stream details of the item being asked about.
        """
        backend = self._soloist_backend
        if backend is not None and (live := backend.session_normalizes(streamdetails)) is not None:
            return live
        return self.spotify_normalization_configured

    @property
    def max_concurrent_streams(self) -> int:
        """
        Return how many source streams Music Assistant may run against this provider.

        Three for librespot (two playing queues plus a prebuffer); one for
        Soloist, whose engine serves a single run at a time.
        """
        # read from the stored setup choice: MusicProvider sizes the stream
        # semaphore from this in __init__, before the backend object exists
        if self._soloist_configured:
            return 1
        return 3

    @property
    def audiobooks_supported(self) -> bool:
        """Check if audiobooks are supported for this user/region."""
        return self._audiobooks_supported

    @property
    def audiobook_progress_sync_enabled(self) -> bool:
        """Check if audiobook progress sync is enabled."""
        return bool(self.config.get_value(CONF_SYNC_AUDIOBOOK_PROGRESS, False))

    @property
    def podcast_progress_sync_enabled(self) -> bool:
        """Check if played status sync is enabled."""
        value = self.config.get_value(CONF_SYNC_PODCAST_PROGRESS, True)
        return bool(value) if value is not None else True

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features supported by this Provider."""
        features = self._supported_features.copy()
        # Add audiobook features if enabled
        if self.audiobooks_supported:
            features.add(ProviderFeature.LIBRARY_AUDIOBOOKS)
            features.add(ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT)
        return features

    @property
    def library_tracks_are_likes(self) -> bool:
        """Return True: the saved tracks of a Spotify account are its Liked Songs."""
        return True

    @property
    def account_id(self) -> str | None:
        """Return the Spotify user id of the logged-in account, if known."""
        return str(self._sp_user["id"]) if self._sp_user else None

    @property
    def instance_name_postfix(self) -> str | None:
        """Return a (default) instance name postfix for this provider instance."""
        if self._sp_user:
            return str(self._sp_user["display_name"])
        return None

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this provider to include in diagnostics reports."""
        return {
            "logged_in": self._sp_user is not None,
            "token_expires_in_sec": (
                round(self._auth_info_global["expires_at"] - time.time())
                if self._auth_info_global
                else None
            ),
            "dev_session_active": self.dev_session_active,
            "global_session_rate_limit": self._global_session.get_diagnostics(),
            "dev_session_rate_limit": self._dev_session.get_diagnostics(),
            "playback_backend": str(self.get_setup_value(CONF_PLAYBACK_BACKEND) or "librespot"),
            "audiobooks_supported": self._audiobooks_supported,
            **(await self.backend.get_diagnostics() if hasattr(self, "backend") else {}),
        }

    ## Library retrieval methods (generators)
    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve library artists from spotify."""
        endpoint = "me/following"
        while True:
            spotify_artists = await self._get_data(
                endpoint,
                type="artist",
                limit=50,
            )
            for item in spotify_artists["artists"]["items"]:
                if item and item["id"]:
                    yield parse_artist(item, self)
            if spotify_artists["artists"]["next"]:
                endpoint = spotify_artists["artists"]["next"]
                endpoint = endpoint.replace("https://api.spotify.com/v1/", "")
            else:
                break

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library albums from the provider."""
        async for item in self._get_all_items("me/albums", newest_first=True):
            if item["album"] and item["album"]["id"]:
                yield parse_album(item["album"], self)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from the provider."""
        originals: dict[str, list[str]] = {}
        async for item in self._get_all_items("me/tracks", newest_first=True):
            if item and item["track"] and item["track"]["id"]:
                # Spotify lists a song that is unavailable in the account's country as a
                # playable copy under another id
                if linked_from := item["track"].get("linked_from"):
                    originals.setdefault(item["track"]["id"], []).append(linked_from["id"])
                yield parse_track(item["track"], self)
            await asyncio.sleep(0)  # yield to eventloop
        await self.mass.cache.set(
            CACHE_KEY_LIKED_SONG_ORIGINALS,
            originals,
            provider=self.instance_id,
            expiration=86400 * 90,
            persistent=True,
        )

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve library podcasts from spotify."""
        async for item in self._get_all_items("me/shows", newest_first=True):
            if item["show"] and item["show"]["id"]:
                show_obj = item["show"]
                # Filter out audiobooks - they have a distinctive description format
                description = show_obj.get("description", "")
                if description.startswith("Author(s):") and "Narrator(s):" in description:
                    continue
                yield parse_podcast(show_obj, self)

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Retrieve library audiobooks from spotify."""
        if not self.audiobooks_supported:
            return
        async for item in self._get_all_items("me/audiobooks"):
            if item and item["id"]:
                # Parse the basic audiobook
                audiobook = parse_audiobook(item, self)
                # Add chapters from Spotify API data
                await self._add_audiobook_chapters(audiobook)
                yield audiobook

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """
        Retrieve playlists from the provider.

        Note: We use the global session here because playlists like "Daily Mix"
        are only returned when using the non-dev (global) token. When the global session
        is rate limited and a custom Client ID is set, the playlists are listed with that
        one instead, without the playlists Spotify generates.
        """
        yield await self._get_liked_songs_playlist()
        listed_ids: set[str] = set()
        try:
            # the page cache only checks the first playlist for changes, so it would miss a
            # rename or new cover of any playlist further down the list
            async for item in self._get_all_items(
                "me/playlists", use_cache=False, use_global_session=True
            ):
                if item and item["id"]:
                    listed_ids.add(item["id"])
                    yield parse_playlist(item, self)
        except RetriesExhausted as err:
            if not self.dev_session_active:
                raise
            self.logger.info(
                "The shared client could not list the library playlists (%s), "
                "listing them with the custom Client ID",
                err,
            )
            # the custom Client ID leaves out the playlists Spotify generates (Daily Mix and
            # the like), so this run must not read them as removed from the library
            self.report_skipped_sync_item(MediaType.PLAYLIST, None, err)
            # from the start: the offsets of the two listings do not line up
            async for item in self._get_all_items("me/playlists", use_cache=False):
                if item and item["id"] and item["id"] not in listed_ids:
                    yield parse_playlist(item, self)

    async def get_library_sync_marker(self, media_type: MediaType) -> str | None:
        """
        Return a marker of the library listing of the given media type.

        :param media_type: The media type of the library listing.
        :return: The marker, or None when the listing gives no ETag or count to build it from,
            or for a media type whose changes do not all show at the start of its listing.
        """
        endpoint = {
            MediaType.TRACK: "me/tracks",
            MediaType.ALBUM: "me/albums",
            MediaType.AUDIOBOOK: "me/audiobooks" if self.audiobooks_supported else None,
        }.get(media_type)
        # podcasts and playlists are left out: a new episode or a playlist edit changes no listing
        # followed artists too: their first page shows only part of them, in an undocumented order
        if endpoint is None:
            return None
        # the change check of the listing itself, so a sync right after it reuses the answer
        meta = await self._get_cached_paginated_meta(endpoint, limit=1, offset=0)
        # a missing count reads as 0, so an empty listing gives no marker either
        if not (meta["etag"] and meta["total"]):
            return None
        return f"{meta['total']}|{meta['etag']}"

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse Spotify items, including curated sections (new releases, genres & moods, recently played).

        :param path: The path to browse (e.g. provider_id:// or provider_id://new-releases).
        """
        path_parts = path.split("://")[1].split("/") if "://" in path else []
        subpath = path_parts[0] if path_parts else None
        sub_subpath = path_parts[1] if len(path_parts) > 1 else None
        locale = self.mass.metadata.locale

        if subpath == "new-releases":
            return await self._get_new_releases()

        if subpath == "categories" and sub_subpath:
            return await self._get_category_playlists(sub_subpath, locale)

        if subpath == "categories":
            return await self._get_categories(locale)

        if subpath == "recently-played":
            return await self._get_recently_played()

        if subpath == "recently-played-collections":
            return await self._get_recently_played_collections()

        # For root path, add curated folders on top of standard library folders.
        # At the root the path always ends in "://", so curated paths can be appended directly.
        if not subpath:
            curated: list[BrowseFolder] = [
                BrowseFolder(
                    item_id="new-releases",
                    provider=self.instance_id,
                    path=f"{path}new-releases",
                    name="New Releases",
                    translation_key="new_releases",
                    is_playable=True,
                ),
                BrowseFolder(
                    item_id="categories",
                    provider=self.instance_id,
                    path=f"{path}categories",
                    name="Genres & Moods",
                    translation_key="genres_and_moods",
                    is_playable=False,
                ),
                BrowseFolder(
                    item_id="recently-played",
                    provider=self.instance_id,
                    path=f"{path}recently-played",
                    name="Recently Played",
                    translation_key="recently_played",
                    is_playable=True,
                ),
                BrowseFolder(
                    item_id="recently-played-collections",
                    provider=self.instance_id,
                    path=f"{path}recently-played-collections",
                    name="Recently Played Albums & Playlists",
                    translation_key="recently_played_collections",
                    is_playable=False,
                ),
            ]
            standard = await super().browse(path)
            return [*curated, *standard]

        return await super().browse(path)

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get Spotify's recommendation row descriptors without fetching items."""
        return [
            RecommendationFolder(
                item_id="recently_played",
                provider=self.instance_id,
                name="Recently played on Spotify",
                translation_key="recently_played",
                icon="mdi-history",
                enabled_by_default=False,
            ),
            RecommendationFolder(
                item_id="recently_played_collections",
                provider=self.instance_id,
                name="Recently played albums and playlists on Spotify",
                translation_key="recently_played_collections",
                icon="mdi-history",
                enabled_by_default=False,
            ),
            RecommendationFolder(
                item_id="new_releases",
                provider=self.instance_id,
                name="New Releases",
                translation_key="new_releases",
                icon="mdi-album",
                enabled_by_default=False,
            ),
            RecommendationFolder(
                item_id="genres_and_moods",
                provider=self.instance_id,
                name="Genres & Moods",
                translation_key="genres_and_moods",
                icon="mdi-star-four-points",
                enabled_by_default=False,
            ),
        ]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single Spotify recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if item_id == "recently_played":
            return UniqueList(await self._get_recently_played())
        if item_id == "recently_played_collections":
            return UniqueList(await self._get_recently_played_collections())
        if item_id == "new_releases":
            return UniqueList(await self._get_new_releases())
        if item_id == "genres_and_moods":
            return UniqueList(await self._get_categories(self.mass.metadata.locale))
        return UniqueList()

    @use_cache(cache_checksum="global_session_v1")
    async def search(
        self, search_query: str, media_types: list[MediaType] | None = None, limit: int = 5
    ) -> SearchResults:
        """
        Perform search on musicprovider.

        :param search_query: Search query.
        :param media_types: A list of media_types to include.
        :param limit: Number of items to return in the search (per type).
        """
        searchresult = SearchResults()
        if media_types is None:
            return searchresult

        search_query = search_query.replace("'", "")
        if not self.dev_session_active:
            limit = min(limit, GLOBAL_SEARCH_LIMIT)
        searches: list[tuple[list[MediaType], bool]] = [(media_types, False)]
        if self.dev_session_active and MediaType.PLAYLIST in media_types:
            # Spotify returns the playlists a developer app may not access (its own
            # editorial ones) as null search items, which can leave a playlist search
            # almost empty. Search playlists on the global session, which sees them.
            other_types: list[MediaType] = [mt for mt in media_types if mt != MediaType.PLAYLIST]
            searches = [([MediaType.PLAYLIST], True)]
            if other_types:
                searches.append((other_types, False))
        await asyncio.gather(
            *(
                self._search_playlists_on_global_session(search_query, limit, searchresult)
                if use_global
                else self._search_pages(search_query, types, limit, searchresult, False)
                for types, use_global in searches
            )
        )
        return searchresult

    @use_cache()
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        artist_obj = await self._get_data(f"artists/{prov_artist_id}")
        return parse_artist(artist_obj, self)

    @use_cache()
    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        album_obj = await self._get_album_data(prov_album_id)
        return parse_album(album_obj, self)

    @use_cache()
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        track_obj = await self._get_data(f"tracks/{prov_track_id}")
        return parse_track(track_obj, self)

    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """Retrieve track by external ID (ISRC)."""
        if external_id_type != ExternalID.ISRC or not is_valid_isrc(external_id):
            return None
        normalized_isrc = normalize_external_id(ExternalID.ISRC, external_id)
        return await self._get_track_by_external_id(normalized_isrc)

    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """Retrieve album by external ID (UPC/Barcode)."""
        if external_id_type != ExternalID.BARCODE or not is_valid_barcode(external_id):
            return None
        normalized_upc = barcode_to_upc(external_id)
        return await self._get_album_by_external_id(normalized_upc)

    @use_cache()
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        if prov_playlist_id == self._get_liked_songs_playlist_id():
            return await self._get_liked_songs_playlist()

        use_global = await self._playlist_requires_global_token(prov_playlist_id)
        if use_global:
            playlist_obj = await self._get_data(
                f"playlists/{prov_playlist_id}", use_global_session=True
            )
            return parse_playlist(playlist_obj, self)

        # Try with dev token first (if available), fallback to global on 400 error
        # Some playlists like Spotify-owned (Daily Mix) only work with global token
        try:
            playlist_obj = await self._get_data(f"playlists/{prov_playlist_id}")
            return parse_playlist(playlist_obj, self)
        except MediaNotFoundError:
            if self.dev_session_active:
                # Remember that this playlist requires global token
                await self._set_playlist_requires_global_token(prov_playlist_id)
                playlist_obj = await self._get_data(
                    f"playlists/{prov_playlist_id}", use_global_session=True
                )
                return parse_playlist(playlist_obj, self)
            raise

    @use_cache()
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        podcast_obj = await self._get_data(f"shows/{prov_podcast_id}")
        if not podcast_obj:
            raise MediaNotFoundError(f"Podcast not found: {prov_podcast_id}")
        return parse_podcast(podcast_obj, self)

    @use_cache()
    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details by id."""
        if not self.audiobooks_supported:
            raise UnsupportedFeaturedException("Audiobooks are not supported with this account")

        audiobook_obj = await self._get_data(f"audiobooks/{prov_audiobook_id}")
        if not audiobook_obj:
            raise MediaNotFoundError(f"Audiobook not found: {prov_audiobook_id}")

        # Parse basic audiobook without chapters first
        audiobook = parse_audiobook(audiobook_obj, self)

        # Add chapters from Spotify API data
        await self._add_audiobook_chapters(audiobook)

        # Note: Resume position will be handled by MA's internal system
        # which calls get_resume_position() when needed

        return audiobook

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all podcast episodes."""
        podcast = await self.get_podcast(prov_podcast_id)

        # Get (cached) episode data
        episodes_data = await self._get_podcast_episodes_data(prov_podcast_id)

        # API lists newest-first; number down so bigger position = newer
        total = len(episodes_data)
        for idx, episode_data in enumerate(episodes_data):
            episode = parse_podcast_episode(episode_data, self, podcast)
            episode.position = total - idx
            self._apply_resume_point(episode, episode_data)
            yield episode

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get full podcast episode details by id."""
        episode_obj = await self._get_podcast_episode_data(prov_episode_id)
        if not episode_obj:
            raise MediaNotFoundError(f"Episode not found: {prov_episode_id}")
        episode = parse_podcast_episode(episode_obj, self)
        self._apply_resume_point(episode, episode_obj)
        return episode

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """Get resume position for episode/audiobook from Spotify."""
        if media_type == MediaType.PODCAST_EPISODE:
            if not self.podcast_progress_sync_enabled:
                raise NotImplementedError("Spotify podcast resume sync disabled in settings")

            try:
                episode_obj = await self._get_data(f"episodes/{item_id}")
            except MediaNotFoundError:
                raise NotImplementedError("Episode not found on Spotify")
            except (ResourceTemporarilyUnavailable, RetriesExhausted, aiohttp.ClientError) as e:
                self.logger.debug("Error fetching episode %s: %s", item_id, e)
                raise NotImplementedError("Unable to fetch episode data from Spotify")

            if (
                not episode_obj
                or "resume_point" not in episode_obj
                or not episode_obj["resume_point"]
            ):
                raise NotImplementedError("No resume point data from Spotify")

            resume_point = episode_obj["resume_point"]
            fully_played = resume_point.get("fully_played", False)
            position_ms = resume_point.get("resume_position_ms", 0)
            return fully_played, position_ms, None

        if media_type == MediaType.AUDIOBOOK:
            if not self.audiobooks_supported:
                raise NotImplementedError("Audiobook support is disabled")
            if not self.audiobook_progress_sync_enabled:
                raise NotImplementedError("Spotify audiobook resume sync disabled in settings")

            try:
                total_position_ms = 0
                fully_played = True
                has_chapters = False

                chapters = self._get_all_items(f"audiobooks/{item_id}/chapters", use_cache=False)
                async with aclosing(chapters):
                    async for chapter in chapters:
                        if not chapter.get("id"):
                            continue
                        has_chapters = True
                        resume_point = chapter.get("resume_point", {})
                        chapter_fully_played = resume_point.get("fully_played", False)
                        chapter_position_ms = resume_point.get("resume_position_ms", 0)

                        if chapter_fully_played:
                            total_position_ms += chapter.get("duration_ms", 0)
                        elif chapter_position_ms > 0:
                            total_position_ms += chapter_position_ms
                            fully_played = False
                            break
                        else:
                            fully_played = False
                            break

                if not has_chapters:
                    raise NotImplementedError("No chapters data available")

                return fully_played, total_position_ms, None

            except (
                MediaNotFoundError,
                ResourceTemporarilyUnavailable,
                RetriesExhausted,
                aiohttp.ClientError,
            ) as e:
                self.logger.debug("Failed to get audiobook resume position for %s: %s", item_id, e)
                raise NotImplementedError("Unable to get audiobook resume position from Spotify")

        else:
            raise NotImplementedError(f"Resume position not supported for {media_type}")

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """
        Call when an episode/audiobook is played in MA.

        MA automatically handles internal position tracking - this method is for
        provider-specific actions like syncing to external services.
        """
        if media_type == MediaType.PODCAST_EPISODE:
            if not isinstance(media_item, PodcastEpisode):
                return

            # Log the playback for monitoring/debugging
            safe_position = position or 0
            if media_item.duration > 0:
                completion_percentage = (safe_position / media_item.duration) * 100
            else:
                completion_percentage = 0

            self.logger.debug(
                "Episode played: %s at %ss (%.1f%%, fully_played: %s)",
                prov_item_id,
                safe_position,
                completion_percentage,
                fully_played,
            )

            # Note: No API exists to sync playback position back to Spotify for episodes
            # MA handles all internal position tracking automatically

        elif media_type == MediaType.AUDIOBOOK:
            if not isinstance(media_item, Audiobook):
                return

            # Log the playback for monitoring/debugging
            safe_position = position or 0
            if media_item.duration > 0:
                completion_percentage = (safe_position / media_item.duration) * 100
            else:
                completion_percentage = 0

            self.logger.debug(
                "Audiobook played: %s at %ss (%.1f%%, fully_played: %s)",
                prov_item_id,
                safe_position,
                completion_percentage,
                fully_played,
            )

            # No API exists to sync playback position back to Spotify for audiobooks:
            # the resume position stays in MA's own tracking, and Spotify's chapter
            # resume points are read separately via get_resume_position()

    @use_cache(86400 * 365, allow_expired_cache=True)  # 1 year - album track listings are immutable
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get all album tracks for given album id."""
        # the album carries its first page of tracks, and shares this request with a
        # lookup of the album itself
        album_obj = await self._get_album_data(prov_album_id)
        first_page = album_obj["tracks"]
        items = list(first_page["items"])
        if first_page.get("next"):
            # the result cache outlives the page cache, which would only add a request
            items += [
                item
                async for item in self._get_all_items(
                    f"albums/{prov_album_id}/tracks", use_cache=False, start=first_page["limit"]
                )
            ]
        return [parse_track(item, self) for item in items if item and item["id"]]

    @use_cache(3600 * 3, allow_expired_cache=True)  # 3 hours
    async def get_playlist_tracks(
        self, prov_playlist_id: str, page: int = 0
    ) -> list[Track | PodcastEpisode]:
        """Get playlist tracks and podcast episodes."""
        is_liked_songs = prov_playlist_id == self._get_liked_songs_playlist_id()
        uri = "me/tracks" if is_liked_songs else f"playlists/{prov_playlist_id}/items"
        # Without additional_types Spotify returns an episode in a playlist as a track
        # object carrying the episode id, which then 404s on the tracks endpoint.
        page_kwargs: dict[str, Any] = (
            {} if is_liked_songs else {"additional_types": PLAYLIST_ITEM_TYPES}
        )

        # Liked songs are read with the same session as the library sync,
        # so both share their cached pages
        if is_liked_songs:
            use_global = False
        else:
            use_global = await self._playlist_requires_global_token(prov_playlist_id)

        page_size = PLAYLIST_PAGE_SIZE
        offset = page * page_size
        known_global = use_global
        spotify_result: dict[str, Any] = {}

        while True:
            try:
                meta = await self._get_playlist_pagination_meta(prov_playlist_id, page, use_global)
                cache_checksum = meta["checksum"]
                total = meta["total"]

                # Spotify has started returning 5xx for offset >= total on some
                # playlists (notably algorithmic ones like Daily Mix). The retry
                # storm that follows surfaces as "No playable items found".
                if total and offset >= total:
                    spotify_result = {"total": total, "items": []}
                else:
                    spotify_result = await self._get_data_with_caching(
                        uri,
                        cache_checksum,
                        limit=page_size,
                        offset=offset,
                        use_global_session=use_global,
                        **page_kwargs,
                    )
            except MediaNotFoundError:
                if use_global or not self.dev_session_active:
                    raise
                # Development Mode exposes metadata but restricts items for non-owned playlists.
                use_global = True
                continue
            entries = spotify_result.get("items") or []
            # Development Mode can also list the entries of a non-owned playlist with the
            # track of each entry left out
            if (
                self.dev_session_active
                and not use_global
                and entries
                and not any(
                    entry and (entry.get("item") or entry.get("track")) for entry in entries
                )
            ):
                use_global = True
                continue
            break

        if use_global and not known_global:
            await self._set_playlist_requires_global_token(prov_playlist_id)

        result: list[Track | PodcastEpisode] = []
        total = spotify_result.get("total", 0)
        items = spotify_result.get("items", [])
        # playlists/{id}/items is transitioning from item["track"] to item["item"]
        # during Spotify's Feb 2026 rollout, so accept either shape.
        for index, item in enumerate(items, 1):
            # Spotify wraps/recycles items for offsets beyond the playlist size,
            # so we need to break when we've reached the total.
            if (offset + index) > total:
                break
            item_data = item and (item.get("item") or item.get("track"))
            if not (item_data and item_data.get("id")):
                continue
            playlist_item: Track | PodcastEpisode
            if item_data.get("type") == "episode":
                playlist_item = parse_podcast_episode(item_data, self)
            else:
                playlist_item = parse_track(item_data, self)
            playlist_item.position = offset + index
            result.append(playlist_item)
        return result

    @use_cache(86400 * 14, allow_expired_cache=True)  # 14 days
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of albums for the given artist."""
        albums: list[Album] = []
        try:
            async for item in self._get_all_items(
                f"artists/{prov_artist_id}/albums?include_groups=album,single,compilation",
                # Spotify's maximum page size for this endpoint
                limit=10,
            ):
                if item and item["id"]:
                    albums.append(parse_album(item, self))
                if len(albums) >= ARTIST_ALBUMS_LIMIT:
                    break
        except MediaNotFoundError:
            self.logger.warning("Unable to fetch albums for artist %s", prov_artist_id)
            return []
        return albums

    @use_cache(
        86400 * 14,  # 14 days
        cache_checksum="global_session_v1",
        allow_expired_cache=True,
    )
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of 10 most popular tracks for the given artist."""
        try:
            artist = await self.get_artist(prov_artist_id)
            endpoint = f"artists/{prov_artist_id}/top-tracks"
            # top tracks are not available to developer apps
            items = await self._get_data(endpoint, use_global_session=True)
            return [
                parse_track(item, self, artist=artist)
                for item in items["tracks"]
                if (item and item["id"])
            ]
        except MediaNotFoundError:
            self.logger.warning(
                "Top tracks search for artist %s appears to have been removed by Spotify for this account.",
                prov_artist_id,
            )
            return []

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to library."""
        uri_type_map = {
            MediaType.ARTIST: "artist",
            MediaType.ALBUM: "album",
            MediaType.TRACK: "track",
            MediaType.PLAYLIST: "playlist",
            MediaType.PODCAST: "show",
            MediaType.AUDIOBOOK: "audiobook",
        }
        if item.media_type == MediaType.AUDIOBOOK and not self.audiobooks_supported:
            return False
        uri_type = uri_type_map.get(item.media_type)
        if not uri_type:
            return False
        uri = f"spotify:{uri_type}:{item.item_id}"
        await self._put_data("me/library", uris=uri)
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from library."""
        uri_type_map = {
            MediaType.ARTIST: "artist",
            MediaType.ALBUM: "album",
            MediaType.TRACK: "track",
            MediaType.PLAYLIST: "playlist",
            MediaType.PODCAST: "show",
            MediaType.AUDIOBOOK: "audiobook",
        }
        if media_type == MediaType.AUDIOBOOK and not self.audiobooks_supported:
            return False
        uri_type = uri_type_map.get(media_type)
        if not uri_type:
            return False
        item_ids = [prov_item_id]
        if media_type == MediaType.TRACK:
            # Spotify silently ignores a removal that names only the copy of a liked song
            originals = await self.mass.cache.get(
                CACHE_KEY_LIKED_SONG_ORIGINALS, provider=self.instance_id, default={}
            )
            item_ids += originals.get(prov_item_id, [])
        uris = ",".join(f"spotify:{uri_type}:{item_id}" for item_id in item_ids)
        await self._delete_data("me/library", uris=uris)
        return True

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        track_uris = [f"spotify:track:{track_id}" for track_id in prov_track_ids]
        data = {"uris": track_uris}
        await self._post_data(f"playlists/{prov_playlist_id}/items", data=data)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        endpoint = f"playlists/{prov_playlist_id}/items"
        track_uris: list[dict[str, str]] = []
        remaining = sorted(positions_to_remove)
        while remaining:
            # look up the positions that fit on one page of the playlist in one request
            first = remaining[0]
            page = [pos for pos in remaining if pos < first + PLAYLIST_PAGE_SIZE]
            remaining = remaining[len(page) :]
            # With a market Spotify replaces a track that is unavailable there by a playable
            # copy, and silently ignores a removal that names the copy.
            spotify_result = await self._get_data(
                endpoint,
                limit=page[-1] - first + 1,
                offset=first - 1,
                additional_types=PLAYLIST_ITEM_TYPES,
                market=None,
                country=None,
            )
            wanted = {pos - first for pos in page}
            for index, item in enumerate(spotify_result["items"]):
                item_data = item and (item.get("item") or item.get("track"))
                if index not in wanted or not (item_data and item_data.get("id")):
                    continue
                item_type = "episode" if item_data.get("type") == "episode" else "track"
                track_uris.append({"uri": f"spotify:{item_type}:{item_data['id']}"})
        for batch in batched(track_uris, PLAYLIST_REMOVE_LIMIT, strict=False):
            await self._delete_data(endpoint, data={"items": list(batch)})

    async def forget_playlist_tracks(self, prov_playlist_id: str) -> None:
        """Drop the kept pages of a playlist, so the next read fetches them anew."""
        # Spotify still hands out the old snapshot id up to a minute after an edit, so that id
        # does not tell that the pages kept under it are outdated
        await self.mass.cache.delete_prefix(
            f"playlists/{prov_playlist_id}/items.", provider=self.instance_id
        )
        await super().forget_playlist_tracks(prov_playlist_id)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """
        Move one track of a playlist to another position.

        :param prov_playlist_id: The playlist id on the provider.
        :param from_position: The current position of the track, 1-based.
        :param to_position: The position the track ends up at after the move, 1-based.
        :raises InvalidDataError: A position is outside the playlist.
        """
        await self._move_playlist_range(prov_playlist_id, from_position, 1, to_position)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """
        Move tracks of a playlist as one block to another position.

        The moved tracks keep their order.

        :param prov_playlist_id: The playlist id on the provider.
        :param positions: The current positions of the tracks, 1-based.
        :param to_position: The position the block's first track ends up at, 1-based. None
            moves the tracks to the end of the playlist.
        :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
        """
        selected = sorted(positions)
        if not selected or selected[-1] - selected[0] + 1 != len(selected):
            # not one contiguous run, move the tracks one by one
            await super().move_playlist_tracks(prov_playlist_id, positions, to_position)
            return
        # a contiguous run moves in a single request, to spare API calls
        if to_position is None:
            result = await self._get_data(
                f"playlists/{prov_playlist_id}/items", limit=1, fields="total"
            )
            total = int(result.get("total", 0))
            to_position = total - len(selected) + 1
            validate_playlist_block_move(total, selected, to_position)
        await self._move_playlist_range(prov_playlist_id, selected[0], len(selected), to_position)

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """Create a new playlist on provider with given name."""
        data = {"name": name, "public": False}
        new_playlist = await self._post_data("me/playlists", data=data)
        self._fix_create_playlist_api_bug(new_playlist)
        return parse_playlist(new_playlist, self)

    @use_cache(86400 * 14, allow_expired_cache=True)  # 14 days
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Retrieve a dynamic list of tracks based on the provided item."""
        # Recommendations endpoint is only available on global session (not developer API)
        # https://developer.spotify.com/blog/2024-11-27-changes-to-the-web-api
        endpoint = "recommendations"
        items = await self._get_data(
            endpoint, seed_tracks=prov_track_id, limit=limit, use_global_session=True
        )
        return [parse_track(item, self) for item in items["tracks"] if (item and item["id"])]

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return content details for the given track/episode/audiobook when it will be streamed."""
        if media_type == MediaType.AUDIOBOOK and self.audiobooks_supported:
            chapters_data = await self._get_playable_audiobook_chapters(item_id)

            # Calculate total duration and convert to seconds for StreamDetails
            total_duration_ms = sum(chapter.get("duration_ms", 0) for chapter in chapters_data)
            duration_seconds = total_duration_ms / 1000

            # Create chapter URIs for streaming
            chapter_uris = []
            for chapter in chapters_data:
                chapter_id = chapter["id"]
                chapter_uri = f"spotify:episode:{chapter_id}"
                chapter_uris.append(chapter_uri)

            return StreamDetails(
                item_id=item_id,
                provider=self.instance_id,
                media_type=MediaType.AUDIOBOOK,
                # what Spotify serves, for display; the bytes that actually
                # arrive are described by decoded_audio_format
                audio_format=self.backend.source_audio_format(MediaType.AUDIOBOOK),
                decoded_audio_format=self.backend.handoff_audio_format,
                stream_type=StreamType.CUSTOM,
                is_realtime=self.backend.is_realtime,
                allow_seek=True,
                can_seek=True,
                duration=duration_seconds,
                data={"chapters": chapter_uris, "chapters_data": chapters_data},
            )

        # For all other media types (tracks, podcast episodes)
        return StreamDetails(
            item_id=item_id,
            provider=self.instance_id,
            media_type=media_type,
            audio_format=self.backend.source_audio_format(media_type),
            decoded_audio_format=self.backend.handoff_audio_format,
            stream_type=StreamType.CUSTOM,
            is_realtime=self.backend.is_realtime,
            allow_seek=True,
            can_seek=True,
        )

    async def playing_elsewhere(self, alternative_available: bool) -> str | None:
        """
        Return the device outside Music Assistant this account plays on, unless it is taken over.

        :param alternative_available: Whether another source can still play the item.
        """
        backend = self._soloist_backend
        # librespot never takes the account over, and while a queue plays Music Assistant
        # is the device the account plays on
        if backend is None or backend.holds_account:
            return None
        if not alternative_available and not self._leaves_playback_elsewhere:
            return None
        if (playback := await self._get_playback()) is None:
            # not knowing where the account plays must not keep the item from playing
            return None
        device = playback.get("device") or {}
        if not playback.get("is_playing") or device.get("name") == SOLOIST_DEVICE_NAME:
            return None
        device_name = str(device.get("name") or "another device")
        self.logger.debug("This Spotify account plays on %s", device_name)
        return device_name

    async def account_is_idle(self) -> bool:
        """Return whether Spotify confirms that no device plays this account or holds it paused."""
        playback = await self._get_playback()
        return playback is not None and not playback.get("device")

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Get the audio stream for the given item from the configured playback backend."""
        if streamdetails.media_type == MediaType.AUDIOBOOK and isinstance(streamdetails.data, dict):
            chapter_uris = streamdetails.data.get("chapters", [])
            chapters_data = streamdetails.data.get("chapters_data", [])

            # Calculate which chapter to start from based on seek_position
            seek_position_ms = seek_position * 1000
            current_seek_ms = seek_position_ms
            start_chapter = 0

            if seek_position > 0 and chapters_data:
                accumulated_duration_ms = 0

                for i, chapter_data in enumerate(chapters_data):
                    chapter_duration_ms = chapter_data.get("duration_ms", 0)

                    if accumulated_duration_ms + chapter_duration_ms > seek_position_ms:
                        start_chapter = i
                        current_seek_ms = seek_position_ms - accumulated_duration_ms
                        break
                    accumulated_duration_ms += chapter_duration_ms
                else:
                    start_chapter = len(chapter_uris) - 1
                    current_seek_ms = 0

            # back to seconds: that is the unit the backend's seek_position takes
            current_seek_seconds = int(current_seek_ms // 1000)

            # Stream chapters starting from the calculated position
            consecutive_failures = 0
            for i in range(start_chapter, len(chapter_uris)):
                chapter_uri = chapter_uris[i]
                chapter_seek = current_seek_seconds if i == start_chapter else 0

                try:
                    chunk_count = 0
                    async for chunk in self.backend.stream_spotify_uri(
                        chapter_uri,
                        chapter_seek,
                        streamdetails=streamdetails,
                        continuation=i > start_chapter,
                    ):
                        yield chunk
                        chunk_count += 1
                    if chunk_count > 0:
                        consecutive_failures = 0
                except StreamSupersededError:
                    # a new stream of this audiobook took over (a seek): the
                    # chapters from here on are its to deliver, not this one's
                    return
                except ProviderStreamLimitError:
                    # capacity, not a broken chapter: skipping ahead would burn
                    # chapters and end as a plain error, which costs the item its
                    # availability and the caller its chance to wait or reselect
                    raise
                except Exception as e:
                    self.logger.warning("Chapter %s streaming failed", i + 1)
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        raise AudioError("Audiobook streaming failed") from e
                    continue
        else:
            # Handle normal tracks and podcast episodes
            spotify_uri = _spotify_uri(streamdetails)
            # a new stream of this item taking over (a seek) simply ends this one
            with suppress(StreamSupersededError):
                async for chunk in self.backend.stream_spotify_uri(
                    spotify_uri, seek_position, streamdetails=streamdetails
                ):
                    yield chunk

    @lock
    async def login(self, force_refresh: bool = False) -> dict[str, Any]:
        """
        Log-in Spotify global session and return Auth/token info.

        This uses MA's global client ID which has full API access but heavy rate limits.
        """
        # return the cached access token while it is still valid (refreshed before expiry)
        if (
            not force_refresh
            and self._auth_info_global
            and (self._auth_info_global["expires_at"] > (time.time() + 600))
        ):
            return self._auth_info_global
        # read the refresh token from the persisted store rather than the in-memory config copy,
        # which can lag a rotation and would make us refresh with a stale (revoked) token
        if not (refresh_token := self._stored_refresh_token(CONF_REFRESH_TOKEN_GLOBAL)):
            raise LoginFailed("Authentication required")

        try:
            auth_info = await get_spotify_token(
                self.mass.http_session,
                app_var("spotify_client_id"),  # Always use MA's global client ID
                refresh_token,
                "global",
            )
            self.logger.debug("Successfully refreshed global access token")
        except LoginFailed as err:
            if "revoked" in str(err) or "invalid_grant" in str(err):
                # Spotify rotates the refresh token on refresh and revokes the previous one.
                # If the stored token was rotated while this refresh was in flight, the token
                # we tried is merely stale, so keep the newer one instead of forcing re-auth.
                if not self._refresh_token_superseded(CONF_REFRESH_TOKEN_GLOBAL, refresh_token):
                    self._update_setup_data(CONF_REFRESH_TOKEN_GLOBAL, None)
                    if self.available:
                        self.unload_with_error(err)
            elif self.available:
                self.mass.create_task(self.mass.unload_provider_with_error(self.instance_id, err))
            raise

        # make sure that our updated creds get stored in memory + config
        self._auth_info_global = auth_info
        # Spotify revokes the previous refresh token only when it rotates one, so on rotation
        # persist immediately to ensure the new token survives a crash within the debounced-save
        # window and avoids a forced re-auth; an unchanged token uses the normal debounced save.
        token_rotated = auth_info["refresh_token"] != refresh_token
        self._update_setup_data(
            CONF_REFRESH_TOKEN_GLOBAL,
            auth_info["refresh_token"],
            immediate=token_rotated,
        )

        # get logged-in user info
        if not self._sp_user:
            try:
                userinfo = await self._get_data("me", auth_info=auth_info, use_global_session=True)
            except RetriesExhausted, ResourceTemporarilyUnavailable:
                if (stored := self._stored_account()) is None:
                    raise
                userinfo = stored
                self.logger.info(
                    "Spotify did not answer the account lookup, loaded with the stored "
                    "account details of %s",
                    userinfo["display_name"],
                )
            else:
                # instances configured before the account was recorded fill it in here,
                # so the setup flow can spot a duplicate account without loading them;
                # the stored details also let a later load go ahead while Spotify does not answer
                for key, value in (
                    (CONF_ACCOUNT_ID, userinfo["id"]),
                    (CONF_ACCOUNT_NAME, userinfo.get("display_name")),
                    (CONF_ACCOUNT_COUNTRY, userinfo.get("country")),
                ):
                    if self.get_setup_value(key) != value:
                        self._update_setup_data(key, value, immediate=False)
                self.logger.info(
                    "Successfully logged in to Spotify as %s", userinfo["display_name"]
                )
            self._set_account(userinfo)
        return auth_info

    @lock
    async def login_dev(self, force_refresh: bool = False) -> dict[str, Any]:
        """
        Log-in Spotify developer session and return Auth/token info.

        This uses the user's custom client ID which has less rate limits but limited API access.
        """
        # return the cached access token while it is still valid (refreshed before expiry)
        if (
            not force_refresh
            and self._auth_info_dev
            and (self._auth_info_dev["expires_at"] > (time.time() + 600))
        ):
            return self._auth_info_dev
        # read the refresh token from the persisted store rather than the in-memory config copy,
        # which can lag a rotation and would make us refresh with a stale (revoked) token
        refresh_token = self._stored_refresh_token(CONF_REFRESH_TOKEN_DEV)
        client_id = self.get_setup_value(CONF_CLIENT_ID)
        if not refresh_token or not client_id:
            raise LoginFailed("Developer authentication not configured")

        try:
            auth_info = await get_spotify_token(
                self.mass.http_session,
                cast("str", client_id),
                refresh_token,
                "developer",
            )
            self.logger.debug("Successfully refreshed developer access token")
        except LoginFailed as err:
            if "revoked" in str(err) or "invalid_grant" in str(err):
                # Spotify rotates the refresh token on refresh and revokes the previous one.
                # If the stored token was rotated while this refresh was in flight, the token
                # we tried is merely stale, so keep the newer one instead of forcing re-auth.
                if not self._refresh_token_superseded(CONF_REFRESH_TOKEN_DEV, refresh_token):
                    self._update_setup_data(CONF_REFRESH_TOKEN_DEV, None)
                    self._update_setup_data(CONF_CLIENT_ID, None)
            # Don't unload - we can still use the global session
            self.dev_session_active = False
            self.logger.warning(str(err))
            raise

        # make sure that our updated creds get stored in memory + config
        self._auth_info_dev = auth_info
        # Spotify revokes the previous refresh token only when it rotates one, so on rotation
        # persist immediately to ensure the new token survives a crash within the debounced-save
        # window and avoids a forced re-auth; an unchanged token uses the normal debounced save.
        token_rotated = auth_info["refresh_token"] != refresh_token
        self._update_setup_data(
            CONF_REFRESH_TOKEN_DEV,
            auth_info["refresh_token"],
            immediate=token_rotated,
        )

        self.logger.info("Successfully logged in to Spotify developer session")
        return auth_info

    async def _search_pages(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int,
        searchresult: SearchResults,
        use_global_session: bool,
        offset: int = 0,
    ) -> None:
        """
        Page through Spotify search results for the given media types.

        :param search_query: Search query.
        :param media_types: The media types to search for.
        :param limit: Number of results per media type to page up to, those before offset included.
        :param searchresult: The search result to add the found items to.
        :param use_global_session: Force use of global session (for features not available on dev).
        :param offset: Index of the first result to fetch.
        """
        searchtype = self._build_search_types(media_types)
        if not searchtype:
            return

        page_limit = min(limit, 10)

        while offset < limit:
            api_result = await self._get_data(
                "search",
                q=search_query,
                type=searchtype,
                limit=page_limit,
                offset=offset,
                use_global_session=use_global_session,
            )
            items_received = self._process_search_results(api_result, searchresult)

            offset += page_limit
            if items_received < page_limit:
                break

    async def _search_playlists_on_global_session(
        self, search_query: str, limit: int, searchresult: SearchResults
    ) -> None:
        """Search playlists on the global session, topped up by the dev session if it fails."""
        limit = min(limit, GLOBAL_SEARCH_LIMIT)
        global_result = SearchResults()
        try:
            async with asyncio.timeout(GLOBAL_SEARCH_TIMEOUT):
                await self._search_pages(
                    search_query, [MediaType.PLAYLIST], limit, global_result, True
                )
        except RetriesExhausted, TimeoutError:
            self.logger.debug("Global session is slow or rate limited, topping up on the dev one")
            # continue after the playlists the global session did return
            await self._search_pages(
                search_query,
                [MediaType.PLAYLIST],
                limit,
                global_result,
                False,
                offset=len(global_result.playlists),
            )
        searchresult.playlists = UniqueList(global_result.playlists)[:limit]

    def _build_search_types(self, media_types: list[MediaType]) -> str:
        """Build comma-separated search types string from media types."""
        searchtypes = []
        if MediaType.ARTIST in media_types:
            searchtypes.append("artist")
        if MediaType.ALBUM in media_types:
            searchtypes.append("album")
        if MediaType.TRACK in media_types:
            searchtypes.append("track")
        if MediaType.PLAYLIST in media_types:
            searchtypes.append("playlist")
        if MediaType.PODCAST in media_types:
            searchtypes.append("show")
        if MediaType.AUDIOBOOK in media_types and self.audiobooks_supported:
            searchtypes.append("audiobook")
        return ",".join(searchtypes)

    def _process_search_results(
        self, api_result: dict[str, Any], searchresult: SearchResults
    ) -> int:
        """
        Process API search results and update searchresult object.

        Returns the total number of items received.
        """
        items_received = 0

        if "artists" in api_result:
            artists = [
                parse_artist(item, self)
                for item in api_result["artists"]["items"]
                if (item and item["id"] and item["name"])
            ]
            searchresult.artists = [*searchresult.artists, *artists]
            items_received += len(api_result["artists"]["items"])

        if "albums" in api_result:
            albums = [
                parse_album(item, self)
                for item in api_result["albums"]["items"]
                if (item and item["id"])
            ]
            searchresult.albums = [*searchresult.albums, *albums]
            items_received += len(api_result["albums"]["items"])

        if "tracks" in api_result:
            tracks = [
                parse_track(item, self)
                for item in api_result["tracks"]["items"]
                if (item and item["id"])
            ]
            searchresult.tracks = [*searchresult.tracks, *tracks]
            items_received += len(api_result["tracks"]["items"])

        if "playlists" in api_result:
            playlists = [
                parse_playlist(item, self)
                for item in api_result["playlists"]["items"]
                if (item and item["id"])
            ]
            searchresult.playlists = [*searchresult.playlists, *playlists]
            items_received += len(api_result["playlists"]["items"])

        if "shows" in api_result:
            podcasts = []
            for item in api_result["shows"]["items"]:
                if not (item and item["id"]):
                    continue
                # Filter out audiobooks - they have a distinctive description format
                description = item.get("description", "")
                if description.startswith("Author(s):") and "Narrator(s):" in description:
                    continue
                podcasts.append(parse_podcast(item, self))
            searchresult.podcasts = [*searchresult.podcasts, *podcasts]
            items_received += len(api_result["shows"]["items"])

        if "audiobooks" in api_result and self.audiobooks_supported:
            audiobooks = [
                parse_audiobook(item, self)
                for item in api_result["audiobooks"]["items"]
                if (item and item["id"])
            ]
            searchresult.audiobooks = [*searchresult.audiobooks, *audiobooks]
            items_received += len(api_result["audiobooks"]["items"])

        return items_received

    def _create_backend(self) -> SpotifyPlaybackBackend:
        """Return the playback backend selected by this instance's configuration."""
        if self._soloist_configured:
            return SoloistBackend(self)
        return LibrespotBackend(self)

    def _remove_unused_playback_credentials(self) -> None:
        """Remove the login material the unselected playback backend left behind (blocking)."""
        if isinstance(self.backend, SoloistBackend):
            credentials_file = Path(self.cache_dir) / CREDENTIALS_FILE
            if credentials_file.is_file():
                self.logger.debug("Removing leftover librespot credential %s", credentials_file)
                credentials_file.unlink(missing_ok=True)
            return
        session_dir = self._instance_storage_dir / SOLOIST_DATA_DIR_NAME
        if session_dir.is_dir():
            self.logger.debug("Removing leftover soloist session at %s", session_dir)
            self._remove_tree(session_dir)

    def _remove_login_material(self) -> None:
        """Remove everything this instance stored that could log in again (blocking)."""
        self._remove_tree(self._instance_storage_dir)
        self._remove_tree(Path(self.cache_dir))

    def _remove_tree(self, path: Path) -> None:
        """
        Remove a directory tree holding login material (blocking).

        A failure is logged rather than swallowed: what is left behind is a
        reusable Spotify login, so it should not disappear quietly.
        """

        def _report(_func: object, failed: str, err: BaseException) -> None:
            if not isinstance(err, FileNotFoundError):
                self.logger.warning("Failed to remove %s: %s", failed, err)

        shutil.rmtree(path, onexc=_report)

    @property
    def _soloist_configured(self) -> bool:
        """
        Return True if this instance is set up to play through the soloist backend.

        Answers from the stored setup choice, so it is also valid before the
        backend object exists.
        """
        return self.get_setup_value(CONF_PLAYBACK_BACKEND) == BACKEND_SOLOIST

    @property
    def _soloist_backend(self) -> SoloistBackend | None:
        """Return the playback backend when the soloist one is in use, else None."""
        backend = getattr(self, "backend", None)
        return backend if isinstance(backend, SoloistBackend) else None

    @property
    def _leaves_playback_elsewhere(self) -> bool:
        """Return whether playback leaves this account to a device outside Music Assistant."""
        # the default is stated here too: get_value answers with the argument, not the
        # entry's default, if the key was never parsed into the config
        setting = self.config.get_value(CONF_PLAYING_ELSEWHERE, PLAYING_ELSEWHERE_TAKE_OVER)
        return setting == PLAYING_ELSEWHERE_LEAVE_PLAYING

    @property
    def _instance_storage_dir(self) -> Path:
        """Return this instance's private storage directory."""
        return Path(self.mass.storage_path) / "spotify" / self.instance_id

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def _get_track_by_external_id(self, external_id: str) -> Track | None:
        """Retrieve a track by its normalized ISRC using the Spotify API."""
        result = await self._get_data("search", q=f"isrc:{external_id}", type="track", limit=1)
        if not result.get("tracks", {}).get("items"):
            return None
        track_obj = result["tracks"]["items"][0]
        return parse_track(track_obj, self)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def _get_album_by_external_id(self, external_id: str) -> Album | None:
        """Retrieve an album by its normalized UPC using the Spotify API."""
        result = await self._get_data("search", q=f"upc:{external_id}", type="album", limit=1)
        if not result.get("albums", {}).get("items"):
            return None
        album_obj = result["albums"]["items"][0]
        return parse_album(album_obj, self)

    def _get_liked_songs_playlist_id(self) -> str:
        return f"{LIKED_SONGS_FAKE_PLAYLIST_ID_PREFIX}-{self.instance_id}"

    @use_cache(
        86400,  # 24h; serve stale + refresh in background
        cache_checksum="global_session_v1",
        allow_expired_cache=True,
    )
    async def _get_new_releases(self) -> list[Album]:
        """Get Spotify's curated 'new releases' albums."""
        try:
            # new releases are not available to developer apps
            result = await self._get_data("browse/new-releases", limit=50, use_global_session=True)
        except MediaNotFoundError:
            return []
        return [
            parse_album(item, self)
            for item in result.get("albums", {}).get("items", [])
            if item and item.get("id")
        ]

    @use_cache(
        86400 * 7,  # 7d; serve stale + refresh in background
        cache_checksum="global_session_v1",
        allow_expired_cache=True,
    )
    async def _get_categories(self, locale: str) -> list[BrowseFolder]:
        """Get Spotify's curated browse categories (genres & moods) as browse folders."""
        try:
            # browse categories are not available to developer apps
            result = await self._get_data(
                "browse/categories", locale=locale, limit=50, use_global_session=True
            )
        except MediaNotFoundError:
            return []
        return [
            BrowseFolder(
                item_id=cat["id"],
                provider=self.instance_id,
                path=f"{self.instance_id}://categories/{cat['id']}",
                name=cat["name"],
                image=next(iter(parse_images(cat.get("icons") or [], self.instance_id)), None),
                is_playable=False,
            )
            for cat in result.get("categories", {}).get("items", [])
            if cat and cat.get("id") and cat.get("name")
        ]

    @use_cache(86400, allow_expired_cache=True)  # 24h; serve stale + refresh in background
    async def _get_category_playlists(self, category_id: str, locale: str) -> list[Playlist]:
        """Get the playlists for a single Spotify browse category."""
        try:
            result = await self._get_data(
                f"browse/categories/{category_id}/playlists",
                locale=locale,
                limit=50,
                use_global_session=True,
            )
        except MediaNotFoundError:
            return []
        return [
            parse_playlist(item, self)
            for item in result.get("playlists", {}).get("items", [])
            if item and item.get("id") and item.get("name")
        ]

    @use_cache(300)
    async def _get_recently_played_entries(self) -> list[dict[str, Any]]:
        """Get the raw entries of the user's Spotify listening history, most recent first."""
        try:
            result = await self._get_data("me/player/recently-played", limit=50)
        except MediaNotFoundError:
            return []
        return [entry for entry in result.get("items") or [] if isinstance(entry, dict)]

    async def _get_recently_played(self) -> list[Track]:
        """Get the user's recently played tracks from Spotify without mutating the playlog."""
        tracks: list[Track] = []
        seen_ids: set[str] = set()
        for entry in await self._get_recently_played_entries():
            track_obj = entry.get("track")
            if (
                not isinstance(track_obj, dict)
                or not (track_id := track_obj.get("id"))
                or track_obj.get("is_local")
                or track_id in seen_ids
            ):
                continue
            seen_ids.add(track_id)
            tracks.append(parse_track(track_obj, self))
        return tracks

    async def _get_recently_played_collections(self) -> list[Album | Playlist]:
        """
        Get the albums and playlists the user recently played from on Spotify, most recent first.

        Spotify only reports the album or playlist for tracks that were started from one, so
        plays started from search, the queue or a radio are not represented.
        """
        collections: list[Album | Playlist] = []
        seen_uris: set[str] = set()
        for entry in await self._get_recently_played_entries():
            context = entry.get("context")
            if not isinstance(context, dict):
                continue
            context_type = context.get("type")
            context_uri = context.get("uri")
            if (
                context_type not in ("album", "playlist")
                or not isinstance(context_uri, str)
                or context_uri in seen_uris
            ):
                continue
            seen_uris.add(context_uri)
            context_id = context_uri.rsplit(":", 1)[-1]
            if context_type == "album":
                # the history entry already carries the album of its track, which spares a request
                track_obj = entry.get("track")
                album_obj = track_obj.get("album") if isinstance(track_obj, dict) else None
                if isinstance(album_obj, dict) and album_obj.get("id") == context_id:
                    collections.append(parse_album(album_obj, self))
                    continue
            try:
                if context_type == "album":
                    collections.append(await self.get_album(context_id))
                else:
                    collections.append(await self.get_playlist(context_id))
            except MediaNotFoundError:
                continue
        return collections

    async def _get_liked_songs_playlist(self) -> Playlist:
        if self._sp_user is None:
            raise LoginFailed("User info not available - not logged in")

        liked_songs = Playlist(
            item_id=self._get_liked_songs_playlist_id(),
            provider=self.instance_id,
            name=f"Liked Songs {self._sp_user['display_name']}",
            translation_key="liked_songs",
            translation_params=[self._sp_user["display_name"]],
            owner=self._sp_user["display_name"],
            provider_mappings={
                ProviderMapping(
                    item_id=self._get_liked_songs_playlist_id(),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url="https://open.spotify.com/collection/tracks",
                    is_unique=True,  # liked songs is user-specific
                )
            },
        )

        liked_songs.is_editable = False  # TODO Editing requires special endpoints

        # Add image to the playlist metadata
        image = MediaItemImage(
            type=ImageType.THUMB,
            path="https://misc.scdn.co/liked-songs/liked-songs-64.png",
            provider=self.instance_id,
            remotely_accessible=True,
        )
        if liked_songs.metadata.images is None:
            liked_songs.metadata.images = UniqueList([image])
        else:
            liked_songs.metadata.add_image(image)

        return liked_songs

    async def _get_playlist_pagination_meta(
        self, prov_playlist_id: str, page: int, use_global_session: bool
    ) -> dict[str, Any]:
        """
        Return the page cache checksum and item total for a Spotify playlist traversal.

        Page 0 fetches fresh metadata, later pages of the same traversal reuse it.

        :param prov_playlist_id: The Spotify playlist ID, or the Liked Songs playlist ID.
        :param page: Requested playlist page.
        :param use_global_session: Whether the global Spotify session is required.
        :returns: A dict with the page cache ``checksum`` and the item ``total``.
        """
        if state := self._playlist_pagination_states.get(prov_playlist_id):
            self._playlist_pagination_states.move_to_end(prov_playlist_id)
        else:
            state = _PlaylistPaginationState(lock=asyncio.Lock())
            self._playlist_pagination_states[prov_playlist_id] = state
            while len(self._playlist_pagination_states) > _PLAYLIST_PAGINATION_STATE_LIMIT:
                self._playlist_pagination_states.popitem(last=False)

        observed_snapshot = state.snapshot
        async with state.lock:
            snapshot = state.snapshot
            # A concurrent page may have populated this snapshot while this call waited.
            if snapshot and (page > 0 or snapshot is not observed_snapshot):
                return snapshot

            if page == 0:
                state.snapshot = None
            if prov_playlist_id == self._get_liked_songs_playlist_id():
                # Liked Songs has no snapshot id, but it lists newest first, so the ETag
                # of a one-item page (first item and total) changes on every edit
                liked_meta = await self._get_paginated_meta(
                    "me/tracks",
                    limit=1,
                    offset=0,
                    use_global_session=use_global_session,
                )
                meta = {"checksum": liked_meta["etag"], "total": liked_meta["total"]}
            else:
                meta = await self._get_playlist_snapshot(
                    prov_playlist_id, use_global_session=use_global_session
                )
            state.snapshot = meta
            return meta

    async def _get_playlist_snapshot(
        self, prov_playlist_id: str, use_global_session: bool
    ) -> dict[str, Any]:
        """
        Return the page cache checksum and item total of a Spotify playlist as it is now.

        :param prov_playlist_id: The Spotify playlist ID.
        :param use_global_session: Whether the global Spotify session is required.
        :returns: A dict with the page cache ``checksum`` and the item ``total``.
        :raises MediaNotFoundError: If the developer session may not read the playlist's items.
        """
        playlist = await self._get_data(
            f"playlists/{prov_playlist_id}",
            fields="snapshot_id,items(total)",
            use_global_session=use_global_session,
        )
        items = playlist.get("items")
        # Development Mode returns only the metadata of a playlist the user does not own
        # or collaborate on
        if items is None and self.dev_session_active and not use_global_session:
            raise MediaNotFoundError(
                f"Items of playlist {prov_playlist_id} need the global session"
            )
        total = (items or {}).get("total", 0)
        # the snapshot id changes up to a minute after an edit, the total along with the items
        return {"checksum": f"{playlist.get('snapshot_id')}.{total}", "total": total}

    async def _playlist_requires_global_token(self, prov_playlist_id: str) -> bool:
        """
        Check if a playlist requires global token (cached).

        :param prov_playlist_id: The Spotify playlist ID.
        :returns: True if the playlist requires global token.
        """
        cache_key = f"playlist_global_token_{prov_playlist_id}"
        # which session may read a playlist does not change with its contents, so a refresh
        # does not try the developer session again
        return bool(
            await self.mass.cache.get(cache_key, provider=self.instance_id, allow_bypass=False)
        )

    async def _set_playlist_requires_global_token(self, prov_playlist_id: str) -> None:
        """
        Mark a playlist as requiring global token in cache.

        :param prov_playlist_id: The Spotify playlist ID.
        """
        cache_key = f"playlist_global_token_{prov_playlist_id}"
        # Cache for 90 days - playlist ownership doesn't change
        await self.mass.cache.set(cache_key, True, provider=self.instance_id, expiration=86400 * 90)

    async def _add_audiobook_chapters(self, audiobook: Audiobook) -> None:
        """Add chapter metadata to an audiobook from Spotify API data."""
        try:
            chapters_data = await self._get_audiobook_chapters_data(audiobook.item_id)
            if chapters_data:
                chapters = []
                total_duration_seconds = 0.0

                for idx, chapter in enumerate(chapters_data):
                    duration_ms = chapter.get("duration_ms", 0)
                    duration_seconds = duration_ms / 1000.0

                    chapter_obj = MediaItemChapter(
                        position=idx + 1,
                        name=chapter.get("name", f"Chapter {idx + 1}"),
                        start=total_duration_seconds,
                        end=total_duration_seconds + duration_seconds,
                    )
                    chapters.append(chapter_obj)
                    total_duration_seconds += duration_seconds

                audiobook.metadata.chapters = chapters
                audiobook.duration = total_duration_seconds

        except (MediaNotFoundError, ResourceTemporarilyUnavailable, ProviderUnavailableError) as e:
            self.logger.warning("Failed to get chapters for audiobook %s: %s", audiobook.item_id, e)

    async def _get_podcast_episodes_data(self, prov_podcast_id: str) -> list[dict[str, Any]]:
        """
        Get raw episode data from Spotify API, newest first.

        :param prov_podcast_id: Spotify podcast ID.
        """
        # simultaneous callers, such as browsing and playback, share one update
        async with self._episode_list_locks.setdefault(prov_podcast_id, asyncio.Lock()):
            cache_key = f"podcast_episodes.{prov_podcast_id}"
            stored = await self.mass.cache.get(
                cache_key, provider=self.instance_id, allow_bypass=False
            )
            # a refresh, or a sync that saw the episode count change, skips the recent check
            if stored and await self.mass.cache.get(
                f"{cache_key}.checked", provider=self.instance_id, allow_bypass=True
            ):
                return await self._update_episode_progress(prov_podcast_id, stored)
            try:
                updated, read_whole = await self._update_podcast_episodes(prov_podcast_id, stored)
            except MediaNotFoundError:
                self.logger.warning("Podcast %s not found", prov_podcast_id)
                return []
            except ResourceTemporarilyUnavailable as err:
                self.logger.warning(
                    "Temporary error fetching episodes for %s: %s", prov_podcast_id, err
                )
                raise
            await self.mass.cache.set(
                cache_key,
                updated,
                expiration=EPISODE_LIST_EXPIRATION,
                provider=self.instance_id,
            )
            await self.mass.cache.set(
                f"{cache_key}.checked",
                True,
                expiration=EPISODE_LIST_CHECK_INTERVAL,
                provider=self.instance_id,
            )
            if read_whole:
                # the pages just read carry the played state of every episode
                await self.mass.cache.set(
                    f"{cache_key}.progress_checked",
                    True,
                    expiration=EPISODE_PROGRESS_CHECK_INTERVAL,
                    provider=self.instance_id,
                )
                return cast("list[dict[str, Any]]", updated["episodes"])
            return await self._update_episode_progress(prov_podcast_id, updated)

    async def _update_podcast_episodes(
        self, prov_podcast_id: str, stored: dict[str, Any] | None
    ) -> tuple[dict[str, Any], bool]:
        """
        Return the cache entry of an episode list, brought up to date with Spotify.

        :param prov_podcast_id: Spotify podcast ID.
        :param stored: The cache entry held so far, None when there is none.
        :return: The cache entry, and whether the whole listing was read for it.
        """
        endpoint = f"shows/{prov_podcast_id}/episodes"
        # the listing is newest first, so new episodes show up on its first page; the whole
        # listing is only requested when that page and the last cannot explain a change
        first_page = await self._get_data(endpoint, limit=EPISODE_PAGE_SIZE, offset=0)
        total = int(first_page.get("total", 0))
        page_episodes = self._page_episodes(first_page)
        if total <= EPISODE_PAGE_SIZE:
            return {"total": total, "episodes": page_episodes}, True
        if stored:
            page_ids = [episode["id"] for episode in page_episodes]
            held_ids = [episode["id"] for episode in stored["episodes"]]
            new_count = _count_added_on_top(page_ids, held_ids)
            # new episodes come on top of the listing and the rest of the page repeats the
            # start of the held list; otherwise an episode was replaced, removed or can no
            # longer be resolved, which the first page alone cannot sort out
            if new_count is not None:
                episodes = page_episodes + stored["episodes"][len(page_ids) - new_count :]
                dropped = stored["total"] + new_count - total
                if dropped == 0:
                    return {**stored, "total": total, "episodes": episodes}, False
                # a feed that keeps a fixed number of episodes drops its oldest for a new one
                if dropped > 0 and await self._last_page_matches(
                    endpoint, total, episodes[:-dropped]
                ):
                    return {**stored, "total": total, "episodes": episodes[:-dropped]}, False
        other_episodes = await collect_cooperatively(
            self._get_all_items(
                endpoint, limit=EPISODE_PAGE_SIZE, use_cache=False, start=EPISODE_PAGE_SIZE
            )
        )
        episodes = page_episodes + [item for item in other_episodes if item.get("id")]
        return {"total": total, "episodes": episodes}, True

    async def _update_episode_progress(
        self, prov_podcast_id: str, entry: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """
        Return the episodes of an episode list, with the played state a person needs.

        Playing a podcast starts at its oldest unplayed episode, so for a person's request the
        page of the listing that ends with that episode is read again, at most once an hour.

        :param prov_podcast_id: Spotify podcast ID.
        :param entry: The cache entry of the podcast's episode list.
        """
        episodes = cast("list[dict[str, Any]]", entry["episodes"])
        if (
            not self.podcast_progress_sync_enabled
            or current_priority() is RequestPriority.LOW
            or len(episodes) <= EPISODE_PAGE_SIZE
        ):
            return episodes
        oldest_unplayed = next(
            (
                idx
                for idx in range(len(episodes) - 1, -1, -1)
                if not (episodes[idx].get("resume_point") or {}).get("fully_played")
            ),
            None,
        )
        # the first page is read on every check of the list
        if oldest_unplayed is None or oldest_unplayed < EPISODE_PAGE_SIZE:
            return episodes
        cache_key = f"podcast_episodes.{prov_podcast_id}"
        if await self.mass.cache.get(
            f"{cache_key}.progress_checked", provider=self.instance_id, allow_bypass=True
        ):
            return episodes
        await self.mass.cache.set(
            f"{cache_key}.progress_checked",
            True,
            expiration=EPISODE_PROGRESS_CHECK_INTERVAL,
            provider=self.instance_id,
        )
        # Spotify counts the entries it cannot resolve, which the list leaves out, so the
        # episode can be that many places further down the listing
        missing = min(max(entry["total"] - len(episodes), 0), EPISODE_PAGE_SIZE - 1)
        try:
            page = await self._get_data(
                f"shows/{prov_podcast_id}/episodes",
                limit=EPISODE_PAGE_SIZE,
                offset=oldest_unplayed + missing - EPISODE_PAGE_SIZE + 1,
            )
        except (
            MediaNotFoundError,
            ResourceTemporarilyUnavailable,
            RetriesExhausted,
            aiohttp.ClientError,
        ) as err:
            self.logger.debug("Error fetching episode progress of %s: %s", prov_podcast_id, err)
            return episodes
        fresh = {episode["id"]: episode for episode in self._page_episodes(page)}
        episodes = [fresh.get(episode["id"], episode) for episode in episodes]
        await self.mass.cache.set(
            cache_key,
            {**entry, "episodes": episodes},
            expiration=EPISODE_LIST_EXPIRATION,
            provider=self.instance_id,
        )
        return episodes

    async def _last_page_matches(
        self, endpoint: str, total: int, episodes: list[dict[str, Any]]
    ) -> bool:
        """Return whether the last page of an episode listing ends like the given episodes."""
        last_page = await self._get_data(
            endpoint, limit=EPISODE_PAGE_SIZE, offset=total - EPISODE_PAGE_SIZE
        )
        last_ids = [episode["id"] for episode in self._page_episodes(last_page)]
        return (
            bool(last_ids) and [episode["id"] for episode in episodes[-len(last_ids) :]] == last_ids
        )

    @staticmethod
    def _page_episodes(page: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the episodes of one page, without the entries Spotify could not resolve."""
        return [item for item in page.get("items") or [] if item and item.get("id")]

    @use_cache(43200)  # 12 hours, as the episode carries the playback progress
    async def _get_podcast_episode_data(self, prov_episode_id: str) -> dict[str, Any]:
        """
        Get raw episode data from Spotify API (cached).

        :param prov_episode_id: Spotify episode ID.
        """
        return await self._get_data(f"episodes/{prov_episode_id}")

    def _apply_resume_point(self, episode: PodcastEpisode, episode_obj: dict[str, Any]) -> None:
        """
        Fill in the played state and resume position Spotify reports, when progress sync is on.

        :param episode: The parsed episode to fill in.
        :param episode_obj: The raw Spotify episode object it was parsed from.
        """
        if not self.podcast_progress_sync_enabled or "resume_point" not in episode_obj:
            return
        resume_point = episode_obj["resume_point"]
        fully_played = resume_point.get("fully_played", False)
        position_ms = resume_point.get("resume_position_ms", 0)
        episode.fully_played = fully_played or None
        episode.resume_position_ms = position_ms if position_ms > 0 else None

    async def _get_playable_audiobook_chapters(
        self, prov_audiobook_id: str
    ) -> list[dict[str, Any]]:
        """
        Get the raw chapter data of an audiobook this account may play.

        :param prov_audiobook_id: Spotify audiobook ID.
        :raises MediaNotFoundError: If Spotify lists no chapters for the audiobook.
        :raises AudioError: If Spotify does not let this account play any of the chapters.
        """
        chapters_data = await self._get_audiobook_chapters_data(prov_audiobook_id)
        if chapters_data and not _has_playable_chapter(chapters_data):
            # the chapters are cached and the account may have gained access since; when
            # Spotify cannot be reached in time, the cached answer stands
            try:
                async with (
                    asyncio.timeout(AUDIOBOOK_RECHECK_TIMEOUT),
                    self.mass.cache.handle_refresh(True),
                ):
                    chapters_data = await self._get_audiobook_chapters_data(prov_audiobook_id)
            except (
                ResourceTemporarilyUnavailable,
                RetriesExhausted,
                aiohttp.ClientError,
                TimeoutError,
            ) as err:
                self.logger.debug(
                    "Could not check the chapters of audiobook %s again: %s", prov_audiobook_id, err
                )
        if not chapters_data:
            raise MediaNotFoundError(f"No chapters found for audiobook {prov_audiobook_id}")
        if not _has_playable_chapter(chapters_data):
            raise AudioError(
                f"Audiobook {prov_audiobook_id} is not available with {self.name}",
                translation_key="audiobook_not_playable",
                translation_owner="provider.spotify",
                translation_args=[self.name],
            )
        return chapters_data

    @use_cache()
    async def _get_audiobook_chapters_data(self, prov_audiobook_id: str) -> list[dict[str, Any]]:
        """
        Get raw chapter data from Spotify API (cached).

        :param prov_audiobook_id: Spotify audiobook ID.
        """
        chapters_data: list[dict[str, Any]] = []

        try:
            # the result cache lasts as long as the page cache, which would only add a request
            async for item in self._get_all_items(
                f"audiobooks/{prov_audiobook_id}/chapters", use_cache=False
            ):
                if item and item.get("id"):
                    chapters_data.append(item)
        except MediaNotFoundError:
            self.logger.warning("Audiobook %s not found", prov_audiobook_id)
            return []
        except ResourceTemporarilyUnavailable as err:
            self.logger.warning(
                "Temporary error fetching chapters for %s: %s", prov_audiobook_id, err
            )
            raise

        return chapters_data

    async def _get_all_items(
        self,
        endpoint: str,
        key: str = "items",
        limit: int = 50,
        use_cache: bool = True,
        start: int = 0,
        newest_first: bool = False,
        **kwargs: Any,
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        Get all items from a paged list.

        :param endpoint: API endpoint of the paged list.
        :param key: Key of the items in each page.
        :param limit: Number of items to request per page.
        :param use_cache: Serve pages from the page cache, at the cost of one extra request that
            checks the list for changes; when False, every page is requested from the API.
        :param start: Offset of the first item to list.
        :param newest_first: The list is a library listing that takes new items on top and wraps
            each item with the date it was saved, so after a change that only added items there,
            the pages are taken from the page cache.
        """
        offset = start
        cache_checksum: str | None = None
        total = 0
        if use_cache:
            # single request to fetch the etag (used as cache checksum) and total
            meta = await self._get_cached_paginated_meta(endpoint, limit=1, offset=0, **kwargs)
            cache_checksum = meta["etag"]
            total = meta["total"]
            if newest_first:
                await self._reuse_held_pages(endpoint, cache_checksum, total, limit, **kwargs)
        while True:
            # Avoid requesting beyond the known end. Spotify can return 5xx
            # for offset >= total on some endpoints (e.g. algorithmic playlists).
            if total and offset >= total:
                break
            if use_cache:
                result = await self._get_data_with_caching(
                    endpoint, cache_checksum=cache_checksum, limit=limit, offset=offset, **kwargs
                )
            else:
                result = await self._get_data(endpoint, limit=limit, offset=offset, **kwargs)
                total = result.get("total", 0)
            offset += limit
            if not result or key not in result or not result[key]:
                break
            for item in result[key]:
                # Spotify returns a null entry for items the account can no longer resolve
                if item is None:
                    continue
                yield item
            # Spotify can return a short page mid-list while total says there is more,
            # so a short page only ends the listing when the total is unknown
            if not total and len(result[key]) < limit:
                break

    async def _get_data_with_caching(
        self, endpoint: str, cache_checksum: str | None, **kwargs: Any
    ) -> dict[str, Any]:
        """Get data from api with caching."""
        cache_key = self._page_cache_key(endpoint, **kwargs)
        if cached := await self.mass.cache.get(
            cache_key, provider=self.instance_id, checksum=cache_checksum, allow_bypass=False
        ):
            return cast("dict[str, Any]", cached)
        result = await self._get_data(endpoint, **kwargs)
        await self.mass.cache.set(
            cache_key, result, provider=self.instance_id, checksum=cache_checksum
        )
        return result

    async def _reuse_held_pages(
        self, endpoint: str, checksum: str | None, total: int, limit: int, **kwargs: Any
    ) -> None:
        """
        Fill the page cache of a library listing for its current state from the pages it holds.

        Only a change that added items on top of the listing is filled in, at the cost of one
        request for its first page; the pages of any other change are left to be requested.

        :param endpoint: API endpoint of the library listing.
        :param checksum: Page cache checksum of the current state of the listing.
        :param total: Number of items in the current state of the listing.
        :param limit: Number of items per page.
        """
        state_key = f"{endpoint}.page_state"
        state = await self.mass.cache.get(state_key, provider=self.instance_id, allow_bypass=False)
        if not checksum:
            return
        if state and state["checksum"] == checksum:
            if total > limit and not await self._get_held_page(
                endpoint, checksum, limit, limit, **kwargs
            ):
                # the rebuilt pages have expired, so the listing requests them again
                await self.mass.cache.set(
                    state_key, {**state, "full_read_at": time.time()}, provider=self.instance_id
                )
            return
        held_first_page = None
        if state and time.time() - state["full_read_at"] < LIBRARY_FULL_READ_INTERVAL:
            # read before the first page of the current state replaces it under the same key
            held_first_page = await self._get_held_page(
                endpoint, state["checksum"], 0, limit, **kwargs
            )
        first_page = await self._get_data_with_caching(
            endpoint, checksum, limit=limit, offset=0, **kwargs
        )
        rebuilt = held_first_page is not None and await self._rebuild_held_pages(
            endpoint, checksum, total, limit, state, held_first_page, first_page, **kwargs
        )
        first_items = first_page.get("items") or []
        await self.mass.cache.set(
            state_key,
            {
                "checksum": checksum,
                "total": total,
                "first_key": self._library_entry_key(first_items[0]) if first_items else None,
                # the time the pages after the first were last requested from Spotify
                "full_read_at": state["full_read_at"] if rebuilt else time.time(),
            },
            provider=self.instance_id,
        )

    async def _rebuild_held_pages(
        self,
        endpoint: str,
        checksum: str,
        total: int,
        limit: int,
        state: dict[str, Any],
        held_first_page: dict[str, Any],
        first_page: dict[str, Any],
        **kwargs: Any,
    ) -> bool:
        """
        Store the pages after the first of a library listing that only gained items on top.

        :param endpoint: API endpoint of the library listing.
        :param checksum: Page cache checksum of the current state of the listing.
        :param total: Number of items in the current state of the listing.
        :param limit: Number of items per page.
        :param state: The held state of the listing.
        :param held_first_page: The first page held for that state.
        :param first_page: The first page of the current state.
        :return: Whether any page was taken from the held pages.
        """
        held_total = state["total"]
        held_items = held_first_page.get("items") or []
        first_items = first_page.get("items") or []
        held_first_key = self._library_entry_key(held_items[0]) if held_items else None
        if (
            held_first_page.get("total") != held_total
            or held_first_key != state["first_key"]
            or first_page.get("total") != total
            or len(held_items) != min(limit, held_total)
            or len(first_items) != min(limit, total)
        ):
            return False
        new_count = _count_added_on_top(
            [self._library_entry_key(item) for item in first_items],
            [self._library_entry_key(item) for item in held_items],
        )
        if new_count is None or total != held_total + new_count:
            return False
        # the held items moved down new_count places, so a page ends early in the next held one
        pending = held_items[len(first_items) - new_count :]
        # rebuilt pages are requested again once all pages are due to be read again
        expiration = int(state["full_read_at"] + LIBRARY_FULL_READ_INTERVAL - time.time())
        rebuilt = False
        for offset in range(limit, total, limit):
            if offset < held_total:
                held_page = (
                    await self._get_held_page(endpoint, state["checksum"], offset, limit, **kwargs)
                    or {}
                )
                held_items = held_page.get("items") or []
                # a page read after the listing changed belongs to another state of it
                if held_page.get("total") != held_total or len(held_items) != min(
                    limit, held_total - offset
                ):
                    return rebuilt
                pending += held_items
            await self.mass.cache.set(
                self._page_cache_key(endpoint, limit=limit, offset=offset, **kwargs),
                {"total": total, "items": pending[:limit]},
                expiration=expiration,
                provider=self.instance_id,
                checksum=checksum,
            )
            rebuilt = True
            pending = pending[limit:]
        return rebuilt

    async def _get_held_page(
        self, endpoint: str, checksum: str, offset: int, limit: int, **kwargs: Any
    ) -> dict[str, Any] | None:
        """Return a page of a listing from the page cache, None when it holds no such page."""
        return cast(
            "dict[str, Any] | None",
            await self.mass.cache.get(
                self._page_cache_key(endpoint, limit=limit, offset=offset, **kwargs),
                provider=self.instance_id,
                checksum=checksum,
                allow_bypass=False,
            ),
        )

    @staticmethod
    def _page_cache_key(endpoint: str, **kwargs: Any) -> str:
        """Return the page cache key of a request to the given endpoint."""
        cache_key_parts = [endpoint]
        for key in sorted(kwargs.keys()):
            # use_global_session=False is the same request as omitting it, so it stays out of the key
            if key == "use_global_session" and not kwargs[key]:
                continue
            cache_key_parts.append(f"{key}{kwargs[key]}")
        return ".".join(map(str, cache_key_parts))

    @staticmethod
    def _library_entry_key(entry: dict[str, Any] | None) -> str | None:
        """Return the Spotify ID and save date of an entry of a library listing, None if empty."""
        if not entry:
            return None
        # saved tracks, albums and shows wrap the item together with the date it was saved
        item = entry.get("track") or entry.get("album") or entry.get("show")
        if not (item and item.get("id")):
            return None
        return f"{item['id']}:{entry.get('added_at')}"

    @use_cache(120)  # short cache: the album and its track listing share one request
    async def _get_album_data(self, prov_album_id: str) -> dict[str, Any]:
        """Get the raw album object, including its first page of tracks."""
        return await self._get_data(f"albums/{prov_album_id}")

    @use_cache(120, allow_bypass=False)  # short cache: repeated traversals reuse metadata
    async def _get_cached_paginated_meta(self, /, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """Get cached pagination metadata for a paginated API endpoint."""
        return await self._get_paginated_meta(endpoint, **kwargs)

    async def _get_paginated_meta(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """Get etag and total item count for a paginated api endpoint."""
        _res = await self._get_data(endpoint, **kwargs)
        return {"etag": _res.get("etag"), "total": _res.get("total", 0)}

    async def _get_playback(self) -> dict[str, Any] | None:
        """Return what this account plays and where, empty for nowhere, None if unknown."""
        try:
            async with asyncio.timeout(PLAYING_ELSEWHERE_TIMEOUT):
                return await self._get_data("me/player")
        except Exception as err:  # noqa: BLE001 - every caller copes with not knowing
            self.logger.debug("Could not ask Spotify where this account plays: %s", err)
            return None

    async def _get_data(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """
        Get data from api.

        :param endpoint: API endpoint to call.
        :param use_global_session: Force use of global session (for features not available on dev).
        """
        use_global_session = kwargs.pop("use_global_session", False)
        return await self._request_on_session(
            use_global_session, lambda session: session.get(endpoint, **kwargs)
        )

    async def _delete_data(self, endpoint: str, data: Any = None, **kwargs: Any) -> None:
        """Delete data from api."""
        use_global_session = kwargs.pop("use_global_session", False)
        await self._request_on_session(
            use_global_session, lambda session: session.delete(endpoint, data, **kwargs)
        )

    async def _put_data(self, endpoint: str, data: Any = None, **kwargs: Any) -> None:
        """Put data on api."""
        use_global_session = kwargs.pop("use_global_session", False)
        await self._request_on_session(
            use_global_session, lambda session: session.put(endpoint, data, **kwargs)
        )

    async def _post_data(
        self, endpoint: str, data: Any = None, want_result: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        """Post data on api."""
        use_global_session = kwargs.pop("use_global_session", False)
        return await self._request_on_session(
            use_global_session,
            lambda session: session.post(endpoint, data, want_result, **kwargs),
        )

    async def _move_playlist_range(
        self, prov_playlist_id: str, from_position: int, length: int, to_position: int
    ) -> None:
        """Move a contiguous range of playlist tracks, doing nothing if it stays in place."""
        if from_position == to_position:
            return
        # insert_before counts positions before the range is taken out
        insert_before = to_position - 1 + length if to_position > from_position else to_position - 1
        data = {
            "range_start": from_position - 1,
            "range_length": length,
            "insert_before": insert_before,
        }
        try:
            await self._put_data(f"playlists/{prov_playlist_id}/items", data=data)
        except aiohttp.ClientResponseError as err:
            # the upper bound is left to Spotify, which answers a range outside the playlist with 400
            if err.status != 400:
                raise
            msg = f"Spotify refused to move tracks of playlist {prov_playlist_id}"
            raise InvalidDataError(msg) from err
        await self.forget_playlist_tracks(prov_playlist_id)

    async def _request_on_session[T](
        self, use_global_session: bool, request: Callable[[SpotifySession], Awaitable[T]]
    ) -> T:
        """
        Run an api request on the session that should serve it.

        :param use_global_session: Force use of global session (for features not available on dev).
        :param request: Sends the request on the given session.
        """
        session = self._session_for(use_global_session)
        try:
            return await request(session)
        except LoginFailed:
            if session is not self._dev_session:
                raise
            # Fall back to global session
            self.logger.debug("Falling back to global session after dev session failure")
            return await request(self._global_session)
        except RetriesExhausted:
            # the request that runs into a limit of the custom Client ID is served by
            # the shared client as well, when the limit is one that moves requests there
            if session is not self._dev_session or (
                self._session_for(use_global_session) is not self._global_session
            ):
                raise
            return await request(self._global_session)

    def _session_for(self, use_global_session: bool) -> SpotifySession:
        """
        Return the session a request should use, preferring the dev session if available.

        :param use_global_session: Force use of global session (for features not available on dev).
        """
        if use_global_session or not self.dev_session_active:
            return self._global_session
        cooldown = self._dev_session.throttler.cooldown_remaining
        priority = current_priority()
        # background work stays on the custom Client ID, so it never eats into the budget
        # of the shared client. User actions and playback do not wait for a limit at all
        # and take the shared client as soon as there is one.
        if priority is RequestPriority.LOW or cooldown <= 0:
            return self._dev_session
        if (now := time.monotonic()) >= self._dev_fallback_logged_until:
            self._dev_fallback_logged_until = now + cooldown
            self.logger.info(
                "Spotify limits the custom Client ID for another %d seconds, "
                "user actions use the shared client meanwhile",
                math.ceil(cooldown),
            )
        return self._global_session

    def _create_session(
        self,
        name: str,
        label: str,
        client_id: str,
        get_auth: Callable[[], Awaitable[dict[str, Any]]],
        on_unauthorized: Callable[[], None],
        rate_limit: int,
        period: float,
        burst: Burst | None = None,
        has_fallback: bool = False,
        shared_app: bool = False,
    ) -> SpotifySession:
        """
        Return a session of this instance on its stored throttler, created on first use.

        :param name: Name of the session.
        :param label: Readable name of the Spotify app of the session, for logging.
        :param client_id: The Spotify app the session speaks for.
        :param get_auth: Returns a valid access token of the session.
        :param on_unauthorized: Drops the cached access token of the session.
        :param rate_limit: Number of requests the session may make per period.
        :param period: Length of the period in seconds.
        :param burst: Requests of user actions and playback that may run ahead of the rate
            limit, None for none.
        :param has_fallback: Whether another session serves user actions and playback while
            this one is rate limited.
        :param shared_app: Whether the session speaks for Music Assistant's own Spotify app,
            whose catalog requests the provider proxy may answer.
        """
        # entries of apps this instance spoke for before stay until the instance is removed:
        # a failed reconfiguration rolls the setup back to the previous app, limit included
        throttler = _THROTTLERS.setdefault(
            (self.instance_id, name, client_id),
            ThrottlerManager(
                rate_limit=rate_limit,
                period=period,
                # a request the other session serves meanwhile does not wait out a cooldown
                foreground_waits_out_cooldown=not has_fallback,
                burst=burst,
            ),
        )
        throttler.set_rate_limit(rate_limit=rate_limit, period=period, burst=burst)
        return SpotifySession(
            self.mass,
            self.logger,
            name,
            label,
            throttler,
            get_auth,
            on_unauthorized,
            lambda: self._sp_user.get("country") if self._sp_user else None,
            has_fallback=has_fallback,
            shared_app=shared_app,
        )

    def _stored_account(self) -> dict[str, Any] | None:
        """Return the account details of the last successful login, None when never logged in."""
        if not (account_id := self.get_setup_value(CONF_ACCOUNT_ID)):
            return None
        return {
            "id": account_id,
            "display_name": self.get_setup_value(CONF_ACCOUNT_NAME) or account_id,
            "country": self.get_setup_value(CONF_ACCOUNT_COUNTRY),
        }

    def _set_account(self, userinfo: dict[str, Any]) -> None:
        """
        Take the given Spotify account as the one this instance serves.

        :param userinfo: The account details, as the me endpoint returns them.
        """
        self._sp_user = userinfo
        if country := userinfo.get("country"):
            self.mass.metadata.set_default_preferred_language(country)

    def _clear_auth_info_global(self) -> None:
        """Drop the cached access token of the global session."""
        self._auth_info_global = None

    def _clear_auth_info_dev(self) -> None:
        """Drop the cached access token of the developer session."""
        self._auth_info_dev = None

    def _fix_create_playlist_api_bug(self, playlist_obj: dict[str, Any]) -> None:
        """Fix spotify API bug where incorrect owner id is returned from Create Playlist."""
        if self._sp_user is None:
            raise LoginFailed("User info not available - not logged in")

        if playlist_obj["owner"]["id"] != self._sp_user["id"]:
            playlist_obj["owner"]["id"] = self._sp_user["id"]
            playlist_obj["owner"]["display_name"] = self._sp_user["display_name"]
        else:
            self.logger.warning(
                "FIXME: Spotify have fixed their Create Playlist API, this fix can be removed."
            )

    async def _test_audiobook_support(self) -> bool:
        """Test if audiobooks are supported in user's region."""
        try:
            await self._get_data("me/audiobooks", limit=1)
            supported = True
        except aiohttp.ClientResponseError as e:
            if e.status != 403:
                raise  # Re-raise other HTTP errors
            supported = False  # Not available
        except MediaNotFoundError, ProviderUnavailableError:
            supported = False
        except RetriesExhausted, ResourceTemporarilyUnavailable:
            # Spotify did not answer: go with the answer of an earlier load
            return bool(self.get_setup_value(CONF_AUDIOBOOKS_SUPPORTED, False))
        if self.get_setup_value(CONF_AUDIOBOOKS_SUPPORTED) != supported:
            self._update_setup_data(CONF_AUDIOBOOKS_SUPPORTED, supported, immediate=False)
        return supported

    def _stored_refresh_token(self, key: str) -> str | None:
        """
        Return the currently persisted refresh token, or None if not set.

        Reads through the live setup_data (kept in sync with a just-rotated token) so a
        refresh never uses a stale, revoked token from a lagging in-memory config copy.

        :param key: Setup data key of the refresh token to read.
        """
        token = self.get_setup_value(key)
        return cast("str", token) if token else None

    def _refresh_token_superseded(self, key: str, used_token: str) -> bool:
        """
        Return whether the stored refresh token differs from the one just used.

        :param key: Config key of the refresh token to check.
        :param used_token: The refresh token value that was just used to refresh.
        """
        stored_token = self._stored_refresh_token(key)
        if not stored_token:
            return False
        return stored_token != used_token


def _spotify_uri(streamdetails: StreamDetails) -> str:
    """Return the canonical Spotify URI of a track or podcast episode."""
    media_type = "episode" if streamdetails.media_type == MediaType.PODCAST_EPISODE else "track"
    return f"spotify:{media_type}:{streamdetails.item_id}"


def _has_playable_chapter(chapters_data: list[dict[str, Any]]) -> bool:
    """Return whether the account may play at least one of the given audiobook chapters."""
    return any(chapter.get("is_playable", True) for chapter in chapters_data)


def _count_added_on_top(
    listed_keys: Sequence[str | None], held_keys: Sequence[str | None]
) -> int | None:
    """
    Return how many items a newest-first listing gained on top, judged from its first page.

    :param listed_keys: Keys of the entries on the first page of the listing as it is now.
    :param held_keys: Keys of the entries of the listing as held, from its start.
    :return: The number of new items, or None when the page does not show only new items
        followed by the start of the held listing.
    """
    known_keys = set(held_keys)
    new_count = next(
        (idx for idx, key in enumerate(listed_keys) if key in known_keys),
        None,
    )
    if new_count is None or listed_keys[new_count:] != held_keys[: len(listed_keys) - new_count]:
        return None
    return new_count
