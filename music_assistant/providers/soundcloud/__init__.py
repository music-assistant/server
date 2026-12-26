"""Soundcloud support for MusicAssistant."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, quote, urlparse

from aiohttp import ClientError, ClientResponseError
from music_assistant_models.enums import (
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Artist,
    AudioFormat,
    BrowseFolder,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails
from soundcloudpy import SoundcloudAsyncAPI

from music_assistant.constants import CONF_ENTRY_UNOFFICIAL_PROVIDER
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)
from music_assistant.helpers.util import collect_cooperatively, parse_title_and_version
from music_assistant.models.music_provider import MusicProvider, describe_sync_error
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin

CONF_CLIENT_ID = "client_id"
CONF_AUTHORIZATION = "authorization"
CONF_REFRESH_TOKEN = "refresh_token"  # noqa: S105 - config key

# Since the new Soundcloud login flow the web player's access token is a short-lived JWT, which
# the web player renews with the oauth_refresh_token cookie against this endpoint.
TOKEN_URL = "https://secure.soundcloud.com/oauth/token"  # noqa: S105 - endpoint url
# renew the access token this many seconds before it expires
TOKEN_REFRESH_BUFFER = 300
TOKEN_REFRESH_RETRY_DELAY = 60
TOKEN_REFRESH_MAX_RETRY_DELAY = 900

# Soundcloud documents no rate limit for its web api, so stay at a conservative pace
API_RATE_LIMIT = 4
API_RATE_PERIOD = 1
# the tracks endpoint rejects a request for more ids than this
TRACK_IDS_BATCH_SIZE = 50

# browse folder that lists the playlists and albums of the users the account follows
BROWSE_FOLLOWING = "following"
# the number of followed users fetched per request; the whole list is paged through
FOLLOWING_PAGE_SIZE = 200
# the number of a user's playlists, and of its albums, a browse listing fetches
USER_SETS_LIMIT = 100

SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.ARTIST_PLAYLISTS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.RECOMMENDATIONS,
}

# When searching, the duration is compared with the full duration to check if it's a preview track etc.
# Sometimes, for non preview tracks, the duration is off by a bit compared to the full duration so any differences below
# this tolerance are acceptable
SEARCH_DURATION_COMPARISON_TOLERANCE = 1000

# Soundcloud serves DRM protected (encrypted HLS) audio for part of its catalog, mostly major
# label releases. Playing those requires a Widevine/FairPlay CDM, which we do not have.
# Such a track does still advertise plain mp3 transcodings, but requesting one of those returns
# a 404, so the presence of an encrypted protocol is what tells us the track is unplayable.
DRM_PROTOCOL_MARKER = "encrypted"
# 30 second previews (policy SNIP) are served from their own CDN, even for a progressive mp3
PREVIEW_CDN_HOST = "cf-preview-media.sndcdn.com"


class _SoundcloudAPI(SoundcloudAsyncAPI):  # type: ignore[misc]
    """Soundcloud api client that throttles every request and awaits a hook before it."""

    def __init__(
        self,
        auth_token: str,
        client_id: str,
        http_session: ClientSession,
        before_request: Callable[[], Awaitable[None]],
        logger: logging.Logger,
    ) -> None:
        """
        Initialize the api client.

        :param auth_token: The authorization header value.
        :param client_id: The Soundcloud client id.
        :param http_session: The aiohttp session to send the requests with.
        :param before_request: Coroutine function awaited before each request.
        :param logger: Logger for the throttling and retry messages.
        """
        super().__init__(auth_token, client_id, http_session)
        self._before_request = before_request
        self.logger = logger
        self.throttler = ThrottlerManager(rate_limit=API_RATE_LIMIT, period=API_RATE_PERIOD)

    @throttle_with_retries
    async def get(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Run the hook, then send the request within the rate limit.

        :param url: The url to request.
        :param headers: The headers to send along.
        :param params: The query parameters to add to the url.
        :raises RetriesExhausted: When Soundcloud keeps rate limiting the request or stays
            unavailable.
        """
        await self._before_request()
        async with self.http_session.get(url=url, params=params, headers=headers) as response:
            if response.status == 429:
                msg = "Soundcloud rate limit reached"
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                raise RateLimited(msg, backoff_time=retry_after)
            if response.status in (502, 503):
                raise ResourceTemporarilyUnavailable(backoff_time=30)
            return cast("dict[str, Any]", await response.json())


class DrmProtectedTrackError(MediaNotFoundError):
    """Error raised when a Soundcloud track can only be played in Soundcloud's own apps."""

    def __init__(self, item_id: str | int | None) -> None:
        """Initialize with the id of the track that can not be streamed."""
        super().__init__(
            f"Soundcloud track {item_id} is DRM protected, "
            "which Soundcloud only allows to be played in its own apps"
        )


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from aiohttp import ClientSession
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.media_items import ItemMapping, MediaItemType
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return SoundcloudMusicProvider(mass, manifest, config, SUPPORTED_FEATURES)


class SoundcloudMusicProvider(RecommendationPayloadMixin, MusicProvider):
    """Provider for Soundcloud."""

    # keep the pre-refactor 3h refresh interval for the mixed-selections payload
    recommendation_payload_ttl = 3600 * 3

    _user_id: str = ""
    _soundcloud: SoundcloudAsyncAPI = None
    _me: dict[str, Any]
    _token_expires_at: int | None = None
    _token_lock: asyncio.Lock
    _token_refresh_failures: int = 0
    _token_retry_at: float = 0

    @property
    def account_id(self) -> str | None:
        """Return the SoundCloud user id of the logged-in account."""
        return self._user_id or None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (CONF_ENTRY_UNOFFICIAL_PROVIDER,)

    async def handle_async_init(self) -> None:
        """Set up the Soundcloud provider."""
        client_id = self.get_setup_value(CONF_CLIENT_ID)
        auth_token = self.get_setup_value(CONF_AUTHORIZATION)
        if not client_id or not auth_token:
            msg = "Invalid login credentials"
            raise LoginFailed(msg)
        # the cookie value is often pasted without the prefix the Authorization header needs
        auth_token = f"OAuth {str(auth_token).strip().removeprefix('OAuth ')}"
        self._token_expires_at = _token_claims(auth_token).get("exp")
        self._token_lock = asyncio.Lock()
        self._soundcloud = _SoundcloudAPI(
            auth_token,
            str(client_id),
            self.mass.http_session,
            self._ensure_valid_token,
            self.logger,
        )
        await self._soundcloud.login()
        self._me = await self._soundcloud.get_account_details()
        # the API returns the id as a number, while it is only ever used to build request urls
        self._user_id = str(self._me["id"])
        self._schedule_token_refresh()

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        :param is_removed: Set to True when the provider is removed from the configuration.
        """
        self.mass.cancel_timer(self._token_refresh_task_id)
        await super().unload(is_removed)

    @use_cache(3600 * 48)  # Cache for 48 hours
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 10
    ) -> SearchResults:
        """
        Perform search on musicprovider.

        :param search_query: Search query.
        :param media_types: A list of media_types to include.
        :param limit: Number of items to return in the search (per type).
        """
        result = SearchResults()

        media_types = [
            x for x in media_types if x in (MediaType.ARTIST, MediaType.TRACK, MediaType.PLAYLIST)
        ]
        if not media_types:
            return result

        searchresult = await self._soundcloud.search(quote(search_query), limit)

        drm_protected = 0
        for item in searchresult["collection"]:
            try:
                media_type = item["kind"]
                if media_type == "user" and MediaType.ARTIST in media_types:
                    result.artists = [*result.artists, await self._parse_artist(item)]
                elif media_type == "track" and MediaType.TRACK in media_types:
                    duration = item.get("duration", 0)
                    full_duration = item.get("full_duration", 0)
                    if abs(duration - full_duration) < SEARCH_DURATION_COMPARISON_TOLERANCE:
                        # skip preview/snippet tracks (e.g. in case of free accounts)
                        # where duration is significantly shorter than full_duration
                        result.tracks = [*result.tracks, await self._parse_track(item)]
                elif media_type == "playlist" and MediaType.PLAYLIST in media_types:
                    result.playlists = [*result.playlists, await self._parse_playlist(item)]
            except DrmProtectedTrackError:
                drm_protected += 1
                continue
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                # a single unusable result must not discard the rest of the search results
                self.logger.debug(
                    "Skipping search result %s: %s", _item_id(item), describe_sync_error(error)
                )
                continue

        if drm_protected:
            self.logger.debug(
                "Skipped %s DRM protected track(s) in Soundcloud search results", drm_protected
            )
        return result

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve all library artists from Soundcloud."""
        time_start = time.time()

        following = await self._soundcloud.get_following(self._user_id)
        self.logger.debug(
            "Processing Soundcloud library artists took %s seconds",
            round(time.time() - time_start, 2),
        )
        for artist in following["collection"]:
            try:
                yield await self._parse_artist(artist)
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self._report_skipped_item(MediaType.ARTIST, artist, error)
                continue

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve all library playlists from Soundcloud."""
        time_start = time.time()
        async for item in self._soundcloud.get_account_playlists():
            try:
                raw_playlist = item["playlist"]
            except KeyError as error:
                # the entry holds no playlist payload at all, so there is no id to name
                self.report_skipped_sync_item(MediaType.PLAYLIST, None, error)
                continue

            try:
                playlist = await self._get_playlist_object(
                    prov_playlist_id=raw_playlist["id"],
                )

                yield await self._parse_playlist(playlist)
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self._report_skipped_item(MediaType.PLAYLIST, raw_playlist, error)
                continue

        self.logger.debug(
            "Processing Soundcloud library playlists took %s seconds",
            round(time.time() - time_start, 2),
        )

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from Soundcloud."""
        time_start = time.time()
        drm_protected = 0
        async for track in self._soundcloud.get_track_details_liked(self._user_id):
            try:
                if _is_drm_protected(track):
                    # a permanent restriction on the track rather than a failure to read it, so
                    # it is counted and logged once below instead of reported as a sync failure
                    drm_protected += 1
                # DRM tracks are yielded unavailable: the sync skips new ones and marks the
                # ones already in the library as unavailable
                yield await self._parse_track(track, allow_drm=True)
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                # somehow certain track id's don't exist (anymore)
                self._report_skipped_item(MediaType.TRACK, track, error)
                continue

        if drm_protected:
            self.logger.info(
                "Skipped %s DRM protected track(s) while syncing the library: "
                "Soundcloud only allows those to be played in its own apps",
                drm_protected,
            )

        self.logger.debug(
            "Processing Soundcloud library tracks took %s seconds",
            round(time.time() - time_start, 2),
        )

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this provider's available recommendation rows, without items."""
        rows = await self._recommendation_rows_from_payload()
        rows.append(
            RecommendationFolder(
                name="SoundCloud Feed",
                translation_key="soundcloud_feed",
                item_id=f"{self.instance_id}_sc_subscribed_feed",
                provider=self.instance_id,
                icon="mdi-rss",
                enabled_by_default=True,
            )
        )
        return rows

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if item_id == f"{self.instance_id}_sc_subscribed_feed":
            return UniqueList(await self._get_subscribed_feed_tracks())
        return await self._recommendation_items_from_payload(item_id)

    @use_cache(900)
    async def get_artist_playlists(self, prov_artist_id: str) -> list[Playlist]:
        """Return up to 100 public playlists created by this SoundCloud user."""
        if not prov_artist_id.isascii() or not prov_artist_id.isdecimal():
            raise InvalidDataError("Invalid SoundCloud user ID")
        response = await self._soundcloud.get_playlists_from_user(prov_artist_id, USER_SETS_LIMIT)
        items = _browse_collection(response, f"playlists of user {prov_artist_id}")
        playlists = []
        seen: set[str] = set()
        for item in items[:USER_SETS_LIMIT]:
            if (
                not isinstance(item, dict)
                or item.get("kind") != "playlist"
                or item.get("sharing") != "public"
                or item.get("is_album")
                or not item.get("id")
                or not item.get("title")
                or not isinstance(item.get("user"), dict)
                or str(item["user"].get("id")) != prov_artist_id
            ):
                continue
            if str(item["id"]) in seen:
                continue
            seen.add(str(item["id"]))
            playlists.append(await self._parse_playlist(item))
        return playlists

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. provider_id://following/muloka).
        """
        base = f"{self.instance_id}://"
        path_parts = [part for part in path.removeprefix(base).split("/") if part]
        if len(path_parts) == 1 and path_parts[0] in ("artists", "tracks", "playlists"):
            return await self._browse_library_folder(path_parts[0])
        if not path_parts or path_parts[0] != BROWSE_FOLLOWING:
            result = list(await super().browse(path))
            if not path_parts:
                result.append(
                    BrowseFolder(
                        item_id=BROWSE_FOLLOWING,
                        provider=self.instance_id,
                        path=f"{base}{BROWSE_FOLLOWING}",
                        name="Following",
                        translation_key=BROWSE_FOLLOWING,
                    )
                )
            return result

        if len(path_parts) == 1:
            return [
                self._user_folder(artist, f"{base}{BROWSE_FOLLOWING}")
                for artist in await self._get_followed_users()
            ]
        if len(path_parts) == 2:
            user_id = await self._resolve_user_segment(path_parts[1])
            return await self._get_user_sets(user_id)
        msg = f"Invalid browse path: {path}"
        raise InvalidDataError(msg)

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        artist_obj = await self._soundcloud.get_user_details(prov_artist_id)
        msg = f"Soundcloud artist {prov_artist_id} is not available"
        if not artist_obj:
            raise MediaNotFoundError(msg)
        try:
            return await self._parse_artist(artist_obj)
        except (KeyError, TypeError, InvalidDataError, IndexError) as error:
            self.logger.debug("Skipping artist %s: %s", prov_artist_id, describe_sync_error(error))
            raise MediaNotFoundError(msg) from error

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        track_obj = await self._soundcloud.get_track_details(prov_track_id)
        try:
            return await self._parse_track(track_obj[0])
        except (KeyError, TypeError, InvalidDataError, IndexError) as error:
            self.logger.debug("Skipping track %s: %s", prov_track_id, describe_sync_error(error))
            msg = f"Soundcloud track {prov_track_id} is not available"
            raise MediaNotFoundError(msg) from error

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        playlist_obj = await self._get_playlist_object(prov_playlist_id)
        try:
            return await self._parse_playlist(playlist_obj)
        except (KeyError, TypeError, InvalidDataError, IndexError) as error:
            self.logger.debug(
                "Skipping playlist %s: %s", prov_playlist_id, describe_sync_error(error)
            )
            msg = f"Soundcloud playlist {prov_playlist_id} is not available"
            raise MediaNotFoundError(msg) from error

    @use_cache(3600 * 3, allow_expired_cache=True)  # Cache for 3 hours
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        result: list[Track] = []
        if page > 0:
            # TODO: soundcloud doesn't seem to support paging for playlist tracks ?!
            return result
        playlist_obj = await self._get_playlist_object(prov_playlist_id)
        if "tracks" not in playlist_obj:
            return result
        drm_protected = 0
        tracks = await self._with_full_track_objects(playlist_obj["tracks"])
        for index, item in enumerate(tracks, 1):
            try:
                result.append(await self._parse_track(item, index))
            except DrmProtectedTrackError:
                drm_protected += 1
                continue
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self.logger.debug(
                    "Skipping track %s in playlist %s: %s",
                    _item_id(item),
                    prov_playlist_id,
                    describe_sync_error(error),
                )
                continue
        if drm_protected:
            self.logger.debug(
                "Skipped %s DRM protected track(s) in Soundcloud playlist %s",
                drm_protected,
                prov_playlist_id,
            )
        return result

    @use_cache(3600 * 24 * 14, allow_expired_cache=True)  # Cache for 14 days
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of (max 100, API doesn't allow a higher limit) tracks for the given artist."""
        tracks_obj = await self._soundcloud.get_tracks_from_user(prov_artist_id, 100)

        tracks: list[Track] = []

        # Try multiple fallback mechanisms to get tracks collection
        collection = self._extract_collection(tracks_obj)

        # If still no collection, try getting popular tracks
        if not collection:
            try:
                popular_tracks_obj = await self._soundcloud.get_popular_tracks_user(
                    prov_artist_id, 100
                )
                collection = self._extract_collection(popular_tracks_obj)
            except ClientError as error:
                self.logger.debug("Failed to get popular tracks: %s", error)

        # If no collection found, log warning and return empty list
        if not collection:
            self.logger.warning(
                "No tracks found for artist %s (tried collection, items, and popular tracks)",
                prov_artist_id,
            )
            return tracks

        drm_protected = 0
        for item in collection:
            try:
                track = await self._parse_track(item)
                tracks.append(track)
            except DrmProtectedTrackError:
                drm_protected += 1
                continue
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self.logger.debug(
                    "Skipping track %s: %s", _item_id(item), describe_sync_error(error)
                )
                continue
        if drm_protected:
            self.logger.debug(
                "Skipped %s DRM protected track(s) in the top tracks of Soundcloud artist %s",
                drm_protected,
                prov_artist_id,
            )
        return tracks

    @use_cache(3600 * 24 * 14, allow_expired_cache=True)  # Cache for 14 days
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Retrieve a dynamic list of tracks based on the provided item."""
        tracks_obj = await self._soundcloud.get_recommended(prov_track_id, limit)
        tracks: list[Track] = []

        # Check if we have a valid response with tracks collection
        collection = self._extract_collection(tracks_obj)

        if not collection:
            self.logger.warning("No similar tracks found for track %s", prov_track_id)
            return tracks

        drm_protected = 0
        for item in collection:
            try:
                track = await self._parse_track(item)
                tracks.append(track)
            except DrmProtectedTrackError:
                drm_protected += 1
                continue
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self.logger.debug(
                    "Skipping track %s: %s", _item_id(item), describe_sync_error(error)
                )
                continue

        if drm_protected:
            self.logger.debug(
                "Skipped %s DRM protected track(s) in tracks similar to Soundcloud track %s",
                drm_protected,
                prov_track_id,
            )
        return tracks

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        full_json = await self._soundcloud.get_track_details(item_id)
        track_info = full_json[0] if full_json and isinstance(full_json, list) else None
        if track_info and _is_drm_protected(track_info):
            # this track should never have been imported, but it may predate that check
            raise DrmProtectedTrackError(item_id)
        url = await self._get_stream_url(track_info) if track_info else None
        if not url:
            msg = f"No stream URL available for Soundcloud track {item_id}"
            raise MediaNotFoundError(msg)
        # Parse CDN URL expiry to avoid seeking with an expired URL.
        # SoundCloud CDN URLs are short-lived; seeking starts a new FFmpeg process
        # that makes a fresh HTTP request to the stored URL, which may have expired.
        expiration = 30  # conservative default if expiry cannot be determined
        if parsed_qs := parse_qs(urlparse(url).query):
            for param in ("Expires", "expires", "expire"):
                if expire_ts := parsed_qs.get(param, [None])[0]:
                    expiration = max(30, int(expire_ts) - int(time.time()) - 10)
                    break
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            # let ffmpeg work out the details itself as
            # soundcloud uses a mix of different content types and streaming methods
            audio_format=AudioFormat(
                content_type=ContentType.UNKNOWN,
            ),
            stream_type=StreamType.HLS
            if (
                url.startswith("https://cf-hls-media.sndcdn.com")
                or urlparse(url).path.endswith(".m3u8")
            )
            else StreamType.HTTP,
            path=url,
            can_seek=True,
            allow_seek=True,
            expiration=expiration,
        )

    async def _browse_library_folder(
        self, folder: str
    ) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return every library item of a standard library folder.

        :param folder: The folder: artists, tracks or playlists.
        """
        # overriding browse turns off the server's paged reading of these folders, and the
        # default browse stops at 500 items, so the whole folder is read for the server to page
        if folder == "artists":
            if artists := await self.mass.music.artists.library_items(
                provider=self.instance_id, summary=False, limit=0
            ):
                return artists
            return await collect_cooperatively(self.get_library_artists())
        if folder == "tracks":
            if tracks := await self.mass.music.tracks.library_items(
                provider=self.instance_id, summary=False, limit=0
            ):
                return tracks
            return await collect_cooperatively(self.get_library_tracks())
        if playlists := await self.mass.music.playlists.library_items(
            provider=self.instance_id, summary=False, limit=0
        ):
            return playlists
        return await collect_cooperatively(self.get_library_playlists())

    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch and parse the mixed-selection collections as folders with items."""
        folders: list[RecommendationFolder] = []
        recommendations = await self._soundcloud.get_mixed_selection(40)
        for collection in recommendations.get("collection", []):
            folder = RecommendationFolder(
                name=collection["title"],
                item_id=f"{self.instance_id}_{collection['id']}",
                provider=self.instance_id,
                icon="mdi-playlist-music",
                # only the leading collection is shown by default
                enabled_by_default=not folders,
            )
            for playlist in (collection.get("items") or {}).get("collection", []):
                # Each items can be a track, playlist, album or artist but seems playlists only
                if playlist.get("kind") == "system-playlist":
                    folder.items.append(await self._parse_playlist(playlist))
                else:
                    self.logger.debug(
                        "Unknown item type in collection for SoundCloud: %s", playlist.get("kind")
                    )
                    continue
            folders.append(folder)
        return folders

    @use_cache(3600 * 3)  # Cache for 3 hours
    async def _get_subscribed_feed_tracks(self) -> list[Track]:
        """Fetch and parse the tracks of the subscribed feed."""
        tracks: list[Track] = []
        feed = await self._soundcloud.get_subscribe_feed(40)
        if not feed or "collection" not in feed:
            return tracks
        drm_protected = 0
        for item in feed["collection"]:
            if item.get("type") == "track" or item.get("type") == "track-repost":
                try:
                    tracks.append(await self._parse_track(item.get("track")))
                except DrmProtectedTrackError:
                    drm_protected += 1
                    continue
                except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                    # a single unusable track must not empty the feed
                    self.logger.debug(
                        "Skipping feed track %s: %s",
                        _item_id(item.get("track")),
                        describe_sync_error(error),
                    )
                    continue
            else:
                self.logger.debug(
                    "Unknown type in subscribed feed for SoundCloud: %s", item.get("type")
                )
                continue
        if drm_protected:
            self.logger.debug(
                "Skipped %s DRM protected track(s) in the Soundcloud subscribed feed",
                drm_protected,
            )
        return tracks

    async def _get_playlist_object(self, prov_playlist_id: str) -> dict[str, Any]:
        """Get playlist object from Soundcloud API based on playlist ID type."""
        # Handle playlist id's which are actually numbers
        prov_playlist_id = str(prov_playlist_id)
        if prov_playlist_id.startswith("soundcloud:system-playlists"):
            # Handle system playlists
            result = await self._soundcloud.get_system_playlist_details(prov_playlist_id)
            return cast("dict[str, Any]", result)
        # Handle regular playlists
        result = await self._soundcloud.get_playlist_details(prov_playlist_id)
        return cast("dict[str, Any]", result)

    def _extract_collection(
        self, api_response: dict[str, Any] | None
    ) -> list[dict[str, Any]] | None:
        """Extract collection or items from SoundCloud API response."""
        if not api_response:
            return None
        return api_response.get("collection") or api_response.get("items")

    async def _get_stream_url(self, track_info: dict[str, Any]) -> str | None:
        """
        Get stream URL, preferring progressive (HTTP) over HLS.

        SoundCloud HLS playlists can have limited content windows (~10 min) which
        cause seeking failures mid-track. Progressive HTTP URLs support full
        range-based seeking across the entire track duration.

        :param track_info: Raw track object as returned by the Soundcloud API.
        """
        track_auth = track_info.get("track_authorization")
        if not track_auth:
            return None
        transcodings = track_info.get("media", {}).get("transcodings", [])
        # a 30 second preview is only used when the track has no full stream at all
        preview_url: str | None = None
        # prefer progressive mp3, then any other mp3 or aac (which may be HLS)
        for transcoding in sorted(
            transcodings,
            key=lambda item: item.get("format", {}).get("protocol") != "progressive",
        ):
            if not transcoding.get("preset", "").startswith(("mp3", "aac")):
                continue
            if preview_url and transcoding.get("snipped"):
                continue
            stream_url = (
                f"{transcoding['url']}?client_id={self._soundcloud.client_id}"
                f"&track_authorization={track_auth}"
            )
            req = await self._soundcloud.get(stream_url, headers=self._soundcloud.headers)
            if not isinstance(req, dict) or "url" not in req:
                continue
            url = str(req["url"])
            if transcoding.get("snipped") or urlparse(url).hostname == PREVIEW_CDN_HOST:
                preview_url = preview_url or url
                continue
            return url
        return preview_url

    async def _parse_artist(self, artist_obj: dict[str, Any]) -> Artist:
        """Parse a Soundcloud user response to Artist model object."""
        artist_id = None
        permalink = artist_obj["permalink"]
        if artist_obj.get("id"):
            artist_id = artist_obj["id"]
        if not artist_id:
            msg = "Artist does not have a valid ID"
            raise InvalidDataError(msg)
        artist_id = str(artist_id)
        artist = Artist(
            item_id=artist_id,
            name=artist_obj["username"],
            provider=self.domain,
            provider_mappings={
                ProviderMapping(
                    item_id=str(artist_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"https://soundcloud.com/{permalink}",
                )
            },
        )
        if artist_obj.get("description"):
            artist.metadata.description = artist_obj["description"]
        # skip default_avatar placeholder; it has no high-res variant and 404s after transform
        if (avatar_url := artist_obj.get("avatar_url")) and "default_avatar" not in avatar_url:
            img_url = self._transform_artwork_url(avatar_url)
            artist.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=img_url,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return artist

    async def _parse_playlist(self, playlist_obj: dict[str, Any]) -> Playlist:
        """Parse a Soundcloud Playlist response to a Playlist object."""
        playlist_id = str(playlist_obj["id"])
        # Remove the "Related tracks" prefix from the playlist name
        playlist_obj["title"] = playlist_obj["title"].removeprefix("Related tracks: ")

        playlist = Playlist(
            item_id=playlist_id,
            provider=self.domain,
            name=playlist_obj["title"],
            owner=(playlist_obj.get("user") or {}).get("username", ""),
            provider_mappings={
                ProviderMapping(
                    item_id=playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=playlist_obj.get("permalink_url"),
                )
            },
        )
        playlist.is_editable = False
        if playlist_obj.get("description"):
            playlist.metadata.description = playlist_obj["description"]
        artwork_url = playlist_obj.get("artwork_url") or playlist_obj.get("calculated_artwork_url")
        if artwork_url:
            playlist.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=self._transform_artwork_url(artwork_url),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        if not artwork_url:
            # fall back to the artwork of the first track that has one
            for track_obj in playlist_obj.get("tracks", []):
                if track_obj.get("artwork_url"):
                    artwork_url = track_obj["artwork_url"]
                    break
        if playlist_obj.get("genre"):
            playlist.metadata.genres = {playlist_obj["genre"]}
        if playlist_obj.get("tag_list"):
            playlist.metadata.style = playlist_obj["tag_list"]
        return playlist

    async def _parse_track(
        self, track_obj: dict[str, Any], playlist_position: int = 0, allow_drm: bool = False
    ) -> Track:
        """
        Parse a Soundcloud Track response to a Track model object.

        :param track_obj: The Soundcloud track.
        :param playlist_position: Position of the track in its playlist.
        :param allow_drm: Return a DRM protected track with its mapping unavailable,
            instead of raising DrmProtectedTrackError.
        """
        drm_protected = _is_drm_protected(track_obj)
        if drm_protected and not allow_drm:
            raise DrmProtectedTrackError(track_obj.get("id"))
        name, version = parse_title_and_version(track_obj["title"])
        track_id = str(track_obj["id"])
        track = Track(
            item_id=track_id,
            provider=self.domain,
            name=name,
            version=version,
            duration=int(track_obj["duration"] / 1000),
            provider_mappings={
                ProviderMapping(
                    item_id=track_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.MP3,
                    ),
                    url=track_obj["permalink_url"],
                    available=not drm_protected,
                )
            },
            position=playlist_position,
        )
        track.artists.append(await self._parse_artist(track_obj["user"]))

        if track_obj.get("artwork_url"):
            track.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=self._transform_artwork_url(track_obj["artwork_url"]),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )

        if track_obj.get("description"):
            track.metadata.description = track_obj["description"]
        if track_obj.get("genre"):
            track.metadata.genres = {track_obj["genre"]}
        if track_obj.get("tag_list"):
            track.metadata.style = track_obj["tag_list"]
        return track

    def _transform_artwork_url(self, artwork_url: str) -> str:
        """Patch artwork URL to a high quality thumbnail."""
        # This is undocumented in their API docs, but was previously
        return artwork_url.replace("large", "t500x500")

    async def _with_full_track_objects(
        self, track_objs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """
        Return the given track objects, with each stub replaced by the full track object.

        A stub of a track that Soundcloud no longer returns is kept as is.

        :param track_objs: Raw track objects, of which some may hold little more than an id.
        """
        # Soundcloud sends the later tracks of a playlist as stubs like this one:
        # {'id': 123, 'kind': 'track', 'monetization_model': 'NOT_APPLICABLE'}  # noqa: ERA001
        stub_ids = [str(item["id"]) for item in track_objs if "title" not in item and "id" in item]
        full_objs: dict[str, dict[str, Any]] = {}
        for start in range(0, len(stub_ids), TRACK_IDS_BATCH_SIZE):
            batch = stub_ids[start : start + TRACK_IDS_BATCH_SIZE]
            details = await self._soundcloud.get_track_details(",".join(batch))
            if isinstance(details, list):
                full_objs.update((str(obj.get("id")), obj) for obj in details)
        return [full_objs.get(str(item.get("id")), item) for item in track_objs]

    @use_cache(3600, allow_expired_cache=True)  # Cache for 1 hour
    async def _get_followed_users(self) -> list[Artist]:
        """Return the users the account follows that have public playlists or albums."""
        artists: list[Artist] = []
        response = await self._soundcloud.get_following(self._user_id, FOLLOWING_PAGE_SIZE)
        user_objs = _browse_collection(response, "followed users")
        while next_href := response.get("next_href"):
            response = await self._soundcloud.get(next_href, headers=self._soundcloud.headers)
            user_objs.extend(_browse_collection(response, "followed users"))
        for user_obj in user_objs:
            # a user without sets would only lead to an empty folder; the count also holds
            # sets that are not public, so a user that passes can still show an empty folder
            if user_obj.get("playlist_count", 1) == 0:
                continue
            try:
                artists.append(await self._parse_artist(user_obj))
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self.logger.debug(
                    "Skipping followed user %s: %s", _item_id(user_obj), describe_sync_error(error)
                )
        return artists

    @use_cache(3600 * 3, allow_expired_cache=True)  # Cache for 3 hours
    async def _get_user_sets(self, user_id: str) -> list[Playlist]:
        """
        Return the public playlists and albums of a Soundcloud user, newest first.

        :param user_id: The Soundcloud user id.
        """
        playlists_obj = await self._soundcloud.get_playlists_from_user(user_id, USER_SETS_LIMIT)
        albums_obj = await self._soundcloud.get_album_from_user(user_id, USER_SETS_LIMIT)
        set_objs = [
            *_browse_collection(playlists_obj, f"playlists of user {user_id}"),
            *_browse_collection(albums_obj, f"albums of user {user_id}"),
        ]
        set_objs.sort(key=lambda obj: str(obj.get("created_at") or ""), reverse=True)
        playlists: list[Playlist] = []
        for playlist_obj in set_objs:
            try:
                playlists.append(await self._parse_playlist(playlist_obj))
            except (KeyError, TypeError, InvalidDataError, IndexError) as error:
                self.logger.debug(
                    "Skipping playlist %s of user %s: %s",
                    _item_id(playlist_obj),
                    user_id,
                    describe_sync_error(error),
                )
        return playlists

    def _user_folder(self, artist: Artist, base_path: str) -> BrowseFolder:
        """
        Return the browse folder of a Soundcloud user.

        :param artist: The user, as parsed by _parse_artist.
        :param base_path: The browse path the folder sits in.
        """
        # the permalink makes the breadcrumb readable, where the numeric id would not be
        folder = BrowseFolder(
            item_id=artist.item_id,
            provider=self.instance_id,
            path=f"{base_path}/{_user_permalink(artist) or artist.item_id}",
            name=artist.name,
        )
        if artist.metadata.images:
            folder.image = artist.metadata.images[0]
        return folder

    async def _resolve_user_segment(self, segment: str) -> str:
        """
        Return the user id that a user segment of a browse path stands for.

        :param segment: The permalink of a followed user, or a numeric user id.
        :raises MediaNotFoundError: When the segment matches no followed user and is no id.
        """
        for artist in await self._get_followed_users():
            if _user_permalink(artist) == segment:
                return artist.item_id
        if segment.isdigit():
            return segment
        msg = f"Soundcloud user {segment} is not available"
        raise MediaNotFoundError(msg)

    def _report_skipped_item(
        self, media_type: MediaType, item_obj: dict[str, Any], err: Exception
    ) -> None:
        """
        Report a library item that was dropped while listing the library.

        :param media_type: Media type of the skipped item.
        :param item_obj: Raw api object of the skipped item, whose id is its item id.
        :param err: The error that made the item unusable.
        """
        item_id = item_obj.get("id")
        self.report_skipped_sync_item(media_type, str(item_id) if item_id else None, err)

    @property
    def _token_refresh_task_id(self) -> str:
        """Return the timer id of the scheduled access token refresh."""
        return f"soundcloud_token_refresh_{self.instance_id}"

    def _schedule_token_refresh(self) -> None:
        """Schedule renewing the access token shortly before it expires."""
        expires_at = self._token_expires_at
        if not expires_at:
            # a token from the old login flow does not expire
            return
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            self.logger.warning(
                "The Soundcloud access token expires at %s and no refresh token is configured, "
                "add the oauth_refresh_token cookie to the provider settings to stay signed in",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(expires_at)),
            )
            return
        delay = max(expires_at - time.time() - TOKEN_REFRESH_BUFFER, 0)
        self.mass.call_later(
            delay, self._scheduled_token_refresh, task_id=self._token_refresh_task_id
        )

    async def _scheduled_token_refresh(self) -> None:
        """Renew the access token from the timer."""
        try:
            async with self._token_lock:
                # a request may have failed to renew it while this waited for the lock
                if time.time() >= self._token_retry_at:
                    await self._refresh_access_token()
                    return
        except LoginFailed as err:
            self.unload_with_error(err)
            return
        except (ClientError, TimeoutError) as err:
            self.logger.warning("Refreshing the Soundcloud access token failed, retrying: %s", err)
        self.mass.call_later(
            max(self._token_retry_at - time.time(), 0),
            self._scheduled_token_refresh,
            task_id=self._token_refresh_task_id,
        )

    async def _ensure_valid_token(self) -> None:
        """Renew the access token first when it is about to expire."""
        # the timer alone is not enough: it does not run while the host is asleep
        if not self._token_expiring() or time.time() < self._token_retry_at:
            return
        async with self._token_lock:
            # a concurrent request may have renewed it while this one waited for the lock
            if not self._token_expiring() or time.time() < self._token_retry_at:
                return
            try:
                await self._refresh_access_token()
            except (ClientError, TimeoutError) as err:
                self.logger.warning("Refreshing the Soundcloud access token failed: %s", err)

    def _token_expiring(self) -> bool:
        """Return True when the access token expires within the refresh buffer."""
        expires_at = self._token_expires_at
        return expires_at is not None and expires_at - time.time() < TOKEN_REFRESH_BUFFER

    async def _refresh_access_token(self) -> None:
        """Exchange the refresh token for a new access token, and plan its renewal."""
        refresh_token = self.get_setup_value(CONF_REFRESH_TOKEN)
        if not refresh_token:
            msg = (
                "The Soundcloud access token expired, sign in again "
                "or add the oauth_refresh_token cookie to stay signed in"
            )
            raise LoginFailed(msg)
        # the web player refreshes with the client the token was issued to
        client_id = _token_claims(self._soundcloud.o_auth).get("client_id")
        try:
            async with self.mass.http_session.post(
                TOKEN_URL,
                data={
                    "client_id": client_id or self._soundcloud.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
            ) as response:
                if response.status in (400, 401, 403):
                    msg = f"Soundcloud did not accept the refresh token (status {response.status})"
                    raise LoginFailed(msg)
                response.raise_for_status()
                token_data = await response.json()
        except (ClientError, TimeoutError) as err:
            self._record_token_refresh_failure(err)
            raise
        self._token_refresh_failures = 0
        self._token_retry_at = 0
        # the refresh token is single use, so store the rotated one before anything else
        if new_refresh_token := token_data.get("refresh_token"):
            self._update_setup_data(CONF_REFRESH_TOKEN, new_refresh_token)
        auth_token = f"OAuth {token_data['access_token']}"
        self._soundcloud.o_auth = auth_token
        self._soundcloud.headers["Authorization"] = auth_token
        self._update_setup_data(CONF_AUTHORIZATION, auth_token)
        self._token_expires_at = _token_claims(auth_token).get("exp")
        self.logger.debug("Refreshed the Soundcloud access token")
        self._schedule_token_refresh()

    def _record_token_refresh_failure(self, err: ClientError | TimeoutError) -> None:
        """Back off exponentially before the next refresh, at least as long as Retry-After asks."""
        delay = min(
            TOKEN_REFRESH_RETRY_DELAY * 2**self._token_refresh_failures,
            TOKEN_REFRESH_MAX_RETRY_DELAY,
        )
        self._token_refresh_failures += 1
        if isinstance(err, ClientResponseError) and err.headers:
            delay = max(delay, parse_retry_after(err.headers.get("Retry-After")))
        self._token_retry_at = time.time() + delay


def _item_id(item_obj: Any) -> Any:
    """Return the id of a raw api object, or None if it does not have a readable one."""
    # called from the handlers that log an unusable object, so it must never raise itself
    return item_obj.get("id") if isinstance(item_obj, dict) else None


def _browse_collection(response: Any, what: str) -> list[dict[str, Any]]:
    """
    Return the items of a browse response, which must not be cached when this raises.

    :param response: The api response.
    :param what: What was requested, for the error message.
    :raises MediaNotFoundError: When Soundcloud does not know the requested user.
    :raises InvalidDataError: When Soundcloud answered with any other error.
    """
    if isinstance(response, dict) and isinstance(collection := response.get("collection"), list):
        return collection
    # Soundcloud answers an error with an object such as
    # {'errors': [{'error_message': '404 - Not Found'}]}  # noqa: ERA001
    errors = response.get("errors") if isinstance(response, dict) else None
    if errors and "404" in str(errors):
        msg = f"Soundcloud has no {what}"
        raise MediaNotFoundError(msg)
    msg = f"Soundcloud answered the request for the {what} with an error: {errors or response}"
    raise InvalidDataError(msg)


def _user_permalink(artist: Artist) -> str | None:
    """Return the permalink of a Soundcloud user, taken from its profile url."""
    for mapping in artist.provider_mappings:
        if mapping.url:
            return mapping.url.rstrip("/").rsplit("/", 1)[-1] or None
    return None


def _token_claims(auth_token: str) -> dict[str, Any]:
    """
    Return the claims of a JWT access token, or an empty dict for an opaque token.

    :param auth_token: The authorization value, with or without the "OAuth " prefix.
    """
    parts = auth_token.removeprefix("OAuth ").split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
    except binascii.Error, ValueError:
        return {}
    return claims if isinstance(claims, dict) else {}


def _is_drm_protected(track_obj: dict[str, Any]) -> bool:
    """
    Return if the given Soundcloud track object is DRM protected.

    :param track_obj: Raw track object as returned by the Soundcloud API. A partial object
        without media details is not considered DRM protected.
    """
    transcodings = track_obj.get("media", {}).get("transcodings", [])
    return any(
        DRM_PROTOCOL_MARKER in transcoding.get("format", {}).get("protocol", "")
        for transcoding in transcodings
    )
