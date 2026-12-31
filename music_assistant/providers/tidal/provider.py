"""Tidal music provider implementation."""

from __future__ import annotations

import json
from datetime import datetime
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Any

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, ExternalID, MediaType, ProviderFeature
from music_assistant_models.errors import LoginFailed, MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    Playlist,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)

from music_assistant.constants import CONF_ENTRY_UNOFFICIAL_PROVIDER
from music_assistant.controllers.cache import forget_cached, use_cache
from music_assistant.controllers.music.constants import CACHE_CATEGORY_SEARCH_RESULTS
from music_assistant.controllers.music.listing_cache import invalidate_all_listings
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin

from .api_client import TidalAPIClient
from .auth_manager import TidalAuthManager
from .constants import (
    CACHE_CATEGORY_COLLECTION_ORIGINAL_ID,
    CACHE_CATEGORY_ISRC_MAP,
    CONF_AUTH_TOKEN,
    CONF_DOLBY_ATMOS,
    CONF_DOLBY_ATMOS_APPLIED,
    CONF_EXPIRY_TIME,
    CONF_QUALITY,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    TRACK_REDIRECT_EXPIRATION,
)
from .library import TidalLibraryManager
from .media import TidalMediaManager
from .play_reporting import TidalPlayReportingManager
from .playlist import TidalPlaylistManager
from .recommendations import TidalRecommendationManager
from .streaming import TidalStreamingManager

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant


SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TRACKS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_ARTISTS_EDIT,
    ProviderFeature.LIBRARY_ALBUMS_EDIT,
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
    ProviderFeature.PLAYLIST_CREATE,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.SIMILAR_ARTISTS,
    ProviderFeature.BROWSE,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.PLAYLIST_TRACKS_MOVE,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.LYRICS,
    ProviderFeature.TRACK_BY_EXTERNAL_ID,
    ProviderFeature.ALBUM_BY_EXTERNAL_ID,
}


class TidalProvider(RecommendationPayloadMixin, MusicProvider):
    """Implementation of a Tidal MusicProvider."""

    # Tidal playlists reject adding a track that is already in the playlist
    playlist_duplicates_supported = False
    # whether the Dolby Atmos editions are listed and played as such; fixed for as long as the
    # provider runs, so all it stores is made with the same setting
    dolby_atmos_enabled: bool = False

    def __init__(self, mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig):
        """Initialize Tidal provider."""
        super().__init__(mass, manifest, config, SUPPORTED_FEATURES)
        self.auth = TidalAuthManager(
            http_session=mass.http_session,
            config_updater=self._update_auth_config,
            logger=self.logger,
        )
        self.api = TidalAPIClient(self)
        self.library = TidalLibraryManager(self)
        self.media = TidalMediaManager(self)
        self.playlists = TidalPlaylistManager(self)
        self.recommendations_manager = TidalRecommendationManager(self)
        self.streaming = TidalStreamingManager(self)
        self.play_reporting = TidalPlayReportingManager(self)

    @property
    def stream_format_supersedes_catalog(self) -> bool:
        """Return True: Tidal's catalog carries a hi-res flag but no sample rate."""
        return True

    @property
    def library_tracks_are_likes(self) -> bool:
        """Return True: the library tracks of a Tidal account are its favorite tracks."""
        return True

    @property
    def account_id(self) -> str | None:
        """Return the Tidal user id of the logged-in account."""
        return str(self.auth.user_id) if self.auth.user_id else None

    @property
    def max_concurrent_streams(self) -> int:
        """Tidal accounts allow a single active playback stream."""
        return 1

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the configuration (options) entries for the Tidal provider.

        Authentication runs in the interactive setup flow (see ``setup_flow.py``); the
        options configured here are the preferred streaming quality and Dolby Atmos.
        """
        return (
            CONF_ENTRY_UNOFFICIAL_PROVIDER,
            ConfigEntry(
                key=CONF_QUALITY,
                type=ConfigEntryType.STRING,
                required=True,
                options=[
                    ConfigValueOption("LOSSLESS"),
                    ConfigValueOption("HI_RES_LOSSLESS"),
                ],
                default_value="HI_RES_LOSSLESS",
            ),
            ConfigEntry(
                key=CONF_DOLBY_ATMOS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        access_token = self.get_setup_value(CONF_AUTH_TOKEN)
        refresh_token = self.get_setup_value(CONF_REFRESH_TOKEN)
        expires_at = self.get_setup_value(CONF_EXPIRY_TIME)
        user_id = self.get_setup_value(CONF_USER_ID)

        if not access_token or not refresh_token:
            raise LoginFailed("Missing authentication data")

        if isinstance(expires_at, str) and "T" in expires_at:
            try:
                dt = datetime.fromisoformat(expires_at)
                expires_at = dt.timestamp()
                self._update_setup_data(CONF_EXPIRY_TIME, expires_at)
            except ValueError:
                expires_at = 0

        auth_data = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "userId": user_id,
        }

        if not await self.auth.initialize(json.dumps(auth_data)):
            raise LoginFailed("Failed to authenticate with Tidal")

        user_info = await self.api.get("sessions")
        logged_in_user = await self.get_user(str(user_info.get("userId")))
        await self.auth.update_user_info(logged_in_user, str(user_info.get("sessionId")))
        await self._apply_dolby_atmos_setting()

    async def get_user(self, prov_user_id: str) -> dict[str, Any]:
        """Get user information."""
        return await self.api.get(f"users/{prov_user_id}")

    @use_cache(3600 * 24 * 14)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Perform search on musicprovider."""
        return await self.media.search(search_query, media_types, limit)

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Get similar tracks for given track id."""
        return await self.media.get_similar_tracks(prov_track_id, limit)

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Get similar artists for given artist id."""
        return await self.media.get_similar_artists(prov_artist_id, limit)

    @use_cache(3600 * 24 * 30)
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get artist details for given artist id."""
        return await self.media.get_artist(prov_artist_id)

    @use_cache(3600 * 24 * 30)
    async def get_album(self, prov_album_id: str) -> Album:
        """Get album details for given album id."""
        return await self.media.get_album(prov_album_id)

    @use_cache(3600 * 24 * 30)
    async def get_track(self, prov_track_id: str) -> Track:
        """Get track details for given track id."""
        return await self.media.get_track(prov_track_id)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """Retrieve track by external ID (ISRC)."""
        return await self.media.get_track_by_external_id(external_id, external_id_type)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """Retrieve album by external ID (barcode/UPC)."""
        return await self.media.get_album_by_external_id(external_id, external_id_type)

    @use_cache(3600 * 24 * 30)
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get playlist details for given playlist id."""
        return await self.media.get_playlist(prov_playlist_id)

    @use_cache(3600 * 24 * 30, allow_expired_cache=True)
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        return await self.media.get_album_tracks(prov_album_id)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of all albums for the given artist."""
        return await self.media.get_artist_albums(prov_artist_id)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_tracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of all tracks for the given artist."""
        return await self.media.get_artist_tracks(prov_artist_id)

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of 10 most popular tracks for the given artist."""
        return await self.media.get_artist_toptracks(prov_artist_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        if prov_playlist_id.startswith("mix_"):
            # Tidal replaces the tracks of a mix on its own schedule: a stale list would show
            # other tracks than the ones that play, so a mix is only read from the cache of
            # its feed, which is never served stale
            return await self.media.get_playlist_tracks(prov_playlist_id, page)
        return await self._get_cached_playlist_tracks(prov_playlist_id, page)

    async def get_stream_details(
        self, item_id: str, media_type: MediaType = MediaType.TRACK
    ) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        return await self.streaming.get_stream_details(item_id)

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
        Report a completed play back to Tidal (best-effort, never blocks playback).

        Only the terminal call matters here, not the periodic progress pings sent
        while is_playing is True.
        """
        if media_type != MediaType.TRACK or is_playing or not isinstance(media_item, Track):
            return
        self.mass.create_task(
            self.play_reporting.report_played(
                prov_item_id, media_item.duration, position, fully_played
            )
        )

    def get_item_mapping(self, media_type: MediaType, key: str, name: str) -> ItemMapping:
        """Create a generic item mapping."""
        return ItemMapping(
            media_type=media_type,
            item_id=key,
            provider=self.instance_id,
            name=name,
        )

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve all library artists from Tidal."""
        async for item in self.library.get_artists():
            yield item

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve all library albums from Tidal."""
        async for item in self.library.get_albums():
            yield item

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from Tidal."""
        async for item in self.library.get_tracks():
            yield item

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve all library playlists from the provider."""
        async for item in self.library.get_playlists():
            yield item

    async def get_library_sync_marker(self, media_type: MediaType) -> str | None:
        """
        Return a marker that changes when the library artists, albums or tracks change.

        :param media_type: The media type of the library listing.
        """
        if media_type == MediaType.PLAYLIST:
            # the tracks of a playlist change while the listing stays the same
            return None
        return await self.library.get_sync_marker(media_type)

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to library."""
        return await self.library.add_item(item)

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from library."""
        return await self.library.remove_item(prov_item_id, media_type)

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """Create a new playlist on provider with given name."""
        return await self.playlists.create(name)

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        await self.playlists.add_tracks(prov_playlist_id, prov_track_ids)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        await self.playlists.remove_tracks(prov_playlist_id, positions_to_remove)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one track of a playlist to another position (both 1-based)."""
        await self.playlists.move_track(prov_playlist_id, from_position, to_position)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """Move tracks of a playlist as one block to another position (all 1-based)."""
        await self.playlists.move_tracks(prov_playlist_id, positions, to_position)

    async def forget_playlist_tracks(self, prov_playlist_id: str) -> None:
        """Drop the cached tracks of a playlist, so the next read fetches them anew."""
        await forget_cached(self._get_cached_playlist_tracks, prov_playlist_id)

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this provider's available recommendation rows, without items."""
        return await self._recommendation_rows_from_payload()

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        return await self._recommendation_items_from_payload(item_id)

    async def redirect_cached_id(self, item_id: str) -> str:
        """
        Redirect a (possibly stale) track id to its cached live id, if any.

        This is a cheap, cache-only lookup with no network calls, intended for
        preemptively redirecting ids when building write batches. Use
        :meth:`resolve_live_track_id` when a reactive, healing lookup is needed.

        :param item_id: The provider track id to look up.
        """
        cached_id = await self.mass.cache.get(
            item_id, provider=self.instance_id, category=CACHE_CATEGORY_ISRC_MAP
        )
        return cached_id or item_id

    async def get_collection_original_id(self, live_id: str) -> str | None:
        """
        Return the original id a replaced track is still stored under in the user collection.

        :param live_id: The live provider track id.
        """
        original_id = await self.mass.cache.get(
            live_id, provider=self.instance_id, category=CACHE_CATEGORY_COLLECTION_ORIGINAL_ID
        )
        return str(original_id) if original_id else None

    def note_replaced_track(self, item: dict[str, Any]) -> None:
        """
        Record a replacement Tidal already resolved for us on a read.

        Reads that pass `replaceMedia` come back with the live id plus the id it
        replaced, which is the same (stale -> live) pair the ISRC resolver works
        to reconstruct. Taking it from the response caches the redirect and heals
        the library mapping without a single extra request. It also remembers the
        original id, which the user collection keeps storing the track under.

        :param item: A resource identifier from a replaceMedia-projected read.
        """
        replacement = (item.get("meta") or {}).get("replacement") or {}
        if replacement.get("status") != "REPLACED":
            return
        stale_id = str((replacement.get("original") or {}).get("id") or "")
        live_id = str(item.get("id") or "")
        if not stale_id or not live_id or stale_id == live_id:
            return
        # The same replaced track resurfaces on every collection walk; the task id
        # dedups the (idempotent) heal so concurrent walks don't schedule copies.
        self.mass.create_task(
            self._apply_replacement(stale_id, live_id),
            task_id=f"tidal_heal_{self.instance_id}_{stale_id}",
        )

    async def resolve_live_track_id(self, item_id: str) -> str | None:
        """
        Resolve a possibly-stale track id to its live id via ISRC, healing the library DB.

        Tidal frequently deletes and re-adds tracks under new ids, so a stored
        track id can go dead. This looks up the track's ISRC and finds the
        current live id on Tidal, caching the redirect and scheduling a
        best-effort DB heal of the library's provider mapping.

        :param item_id: The (possibly stale) provider track id to resolve.
        :return: The live track id if it differs from `item_id`, else `None`.
        """
        if cached_id := await self.mass.cache.get(
            item_id, provider=self.instance_id, category=CACHE_CATEGORY_ISRC_MAP
        ):
            if cached_id == item_id:
                return None
            # Liveness-check the cached redirect via the UNCACHED media manager: the
            # cached get_track would keep serving a redirect target that has itself
            # churned (for up to its full TTL), making every resolve of this id
            # return a dead track. This path only runs on failures, so the extra
            # request is rare; a dead target drops the entry and re-resolves below.
            try:
                await self.media.get_track(cached_id)
            except MediaNotFoundError:
                await self.mass.cache.delete(
                    item_id, provider=self.instance_id, category=CACHE_CATEGORY_ISRC_MAP
                )
            else:
                return str(cached_id)

        lib_track = await self.mass.music.tracks.get_library_item_by_prov_id(
            item_id, self.instance_id
        )
        if not lib_track:
            return None

        isrc = next((x[1] for x in lib_track.external_ids if x[0] == ExternalID.ISRC), None)
        if not isrc:
            return None

        live_id = await self.media.get_track_id_by_isrc(isrc)
        if not live_id or live_id == item_id:
            return None

        await self.mass.cache.set(
            key=item_id,
            data=live_id,
            provider=self.instance_id,
            category=CACHE_CATEGORY_ISRC_MAP,
            persistent=True,
            expiration=TRACK_REDIRECT_EXPIRATION,
        )
        if self._stale_mapping_in_library(lib_track, item_id):
            # the user collection keeps storing the track under the stale id
            await self.mass.cache.set(
                key=live_id,
                data=item_id,
                provider=self.instance_id,
                category=CACHE_CATEGORY_COLLECTION_ORIGINAL_ID,
                persistent=True,
                expiration=TRACK_REDIRECT_EXPIRATION,
            )

        self.mass.create_task(
            self._heal_track_mapping(lib_track.item_id, item_id, live_id),
            task_id=f"tidal_heal_{self.instance_id}_{item_id}",
        )

        return live_id

    async def _apply_replacement(self, stale_id: str, live_id: str) -> None:
        """Cache a Tidal-supplied redirect in both directions and heal the library mapping."""
        await self.mass.cache.set(
            key=stale_id,
            data=live_id,
            provider=self.instance_id,
            category=CACHE_CATEGORY_ISRC_MAP,
            persistent=True,
            expiration=TRACK_REDIRECT_EXPIRATION,
        )
        await self.mass.cache.set(
            key=live_id,
            data=stale_id,
            provider=self.instance_id,
            category=CACHE_CATEGORY_COLLECTION_ORIGINAL_ID,
            persistent=True,
            expiration=TRACK_REDIRECT_EXPIRATION,
        )
        lib_track = await self.mass.music.tracks.get_library_item_by_prov_id(
            stale_id, self.instance_id
        )
        if lib_track:
            await self._heal_track_mapping(lib_track.item_id, stale_id, live_id)

    @use_cache(3600 * 3, allow_expired_cache=True)
    async def _get_cached_playlist_tracks(self, prov_playlist_id: str, page: int) -> list[Track]:
        """Get the tracks of a playlist that is not a mix."""
        return await self.media.get_playlist_tracks(prov_playlist_id, page)

    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch and parse the full recommendations payload (folders WITH items)."""
        return await self.recommendations_manager.get_recommendations()

    async def _apply_dolby_atmos_setting(self) -> None:
        """Take over the Dolby Atmos setting, dropping what was cached or supplied with another."""
        self.dolby_atmos_enabled = bool(self.config.get_value(CONF_DOLBY_ATMOS))
        if self.get_setup_value(CONF_DOLBY_ATMOS_APPLIED, False) == self.dolby_atmos_enabled:
            return
        applied: bool | None = self.dolby_atmos_enabled
        try:
            await self.mass.cache.delete(None, category=0, provider=self.instance_id)
            for provider in (self.instance_id, self.mass.music.domain):
                await self.mass.cache.delete(
                    None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider=provider
                )
            await invalidate_all_listings(self.mass)
            # the gain supplied under an Atmos edition's id can be that of its stereo version
            await self.mass.streams.audio_analysis.delete_supplied_loudness(self.domain)
        except Exception as err:  # noqa: BLE001 - a failed clean-up does not stop the start
            self.logger.warning(
                "Could not drop the cached items and supplied loudness of the previous "
                "Dolby Atmos setting, trying again at the next start: %s",
                err,
            )
            # what is stored now can be made with either setting, so the next start cleans up
            # whatever the setting is by then
            applied = None
        self._update_setup_data(CONF_DOLBY_ATMOS_APPLIED, applied)

    def _update_auth_config(self, auth_info: dict[str, Any]) -> None:
        """Update the persisted auth setup data with new (rotated) auth info."""
        self._update_setup_data(CONF_AUTH_TOKEN, auth_info["access_token"])
        self._update_setup_data(CONF_REFRESH_TOKEN, auth_info["refresh_token"])
        self._update_setup_data(CONF_EXPIRY_TIME, auth_info["expires_at"])
        self._update_setup_data(CONF_USER_ID, auth_info["userId"])

    async def _heal_track_mapping(self, db_item_id: str | int, stale_id: str, live_id: str) -> None:
        """Best-effort heal of a stale Tidal provider mapping on a library track."""
        try:
            live_track = await self.get_track(live_id)
            new_mapping = next(
                (
                    m
                    for m in live_track.provider_mappings
                    if m.provider_instance == self.instance_id
                ),
                None,
            )
            if new_mapping is None:
                return

            await self.mass.music.tracks.add_provider_mappings(db_item_id, [new_mapping])
            # read after the add: a membership a running sync just took away stays away
            lib_track = await self.mass.music.tracks.get_library_item(db_item_id)
            if self._stale_mapping_in_library(lib_track, stale_id):
                await self.mass.music.tracks.update_provider_mapping(
                    db_item_id, self.instance_id, new_mapping.item_id, in_library=True
                )
            await self.mass.music.tracks.remove_provider_mapping(
                db_item_id, self.instance_id, stale_id
            )
            self.logger.debug("Healed stale Tidal track mapping %s -> %s", stale_id, live_id)
        except (MediaNotFoundError, OperationalError, AssertionError) as err:
            self.logger.debug(
                "Failed to heal stale Tidal track mapping %s -> %s: %s",
                stale_id,
                live_id,
                err,
            )

    def _stale_mapping_in_library(self, lib_track: Track, stale_id: str) -> bool:
        """Return whether a library track is in the user's library through a stale Tidal id."""
        return any(
            m.in_library and m.provider_instance == self.instance_id and m.item_id == stale_id
            for m in lib_track.provider_mappings
        )
