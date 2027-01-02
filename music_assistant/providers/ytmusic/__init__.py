"""Youtube Music support for MusicAssistant."""

from __future__ import annotations

import asyncio
import gettext
import importlib
import logging
import secrets
import sys
import time
from collections import Counter
from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from io import StringIO
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import ytmusicapi
from aiohttp import ClientError
from duration_parser import parse as parse_str_duration
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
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
    RetriesExhausted,
    SetupFailedError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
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
from music_assistant_models.streamdetails import StreamDetails
from requests.exceptions import RequestException
from ytmusicapi import LikeStatus
from ytmusicapi.constants import SUPPORTED_LANGUAGES
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError
from ytmusicapi.helpers import get_authorization, sapisid_from_cookie
from ytmusicapi.parsers.podcasts import Description

from music_assistant.constants import (
    CONF_ENTRY_UNOFFICIAL_PROVIDER,
    CONF_USERNAME,
    DEFAULT_AUDIOBOOK_PODCAST_GENRE,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.music.constants import CACHE_CATEGORY_SEARCH_RESULTS
from music_assistant.helpers.playlists import validate_playlist_block_move
from music_assistant.helpers.util import (
    get_package_version,
    import_module_in_thread,
    infer_album_type,
    install_package,
    parse_title_and_version,
)
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin
from music_assistant.models.troubleshoot import TroubleshootProblem

from .constants import UPLOAD_ALBUM_ID_PREFIX, UPLOAD_ARTIST_ID_PREFIX
from .helpers import (
    YTMSearchFilter,
    add_remove_playlist_tracks,
    convert_to_netscape,
    determine_recommendation_icon,
    get_album,
    get_artist,
    get_artist_albums,
    get_episode_start_seconds,
    get_home,
    get_library_albums,
    get_library_artists,
    get_library_playlists,
    get_library_podcasts,
    get_library_tracks,
    get_playback_tracking,
    get_playlist,
    get_podcast,
    get_podcast_episode,
    get_song_radio_tracks,
    get_track,
    get_visitor_id,
    is_brand_account,
    library_add_remove_album,
    library_add_remove_artist,
    library_add_remove_playlist,
    move_playlist_entries,
    rate_track,
    search,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType


CONF_INCLUDE_VIDEOS = "include_videos_in_search"
CONF_AUTHENTICATED_SEARCH = "authenticated_search"
CONF_COOKIE = "cookie"
CONF_PO_TOKEN_SERVER_URL = "po_token_server_url"  # noqa: S105 - URL
CONF_STREAM_PROFILE = "stream_profile"
STREAM_PROFILE_STABLE = "stable"
STREAM_PROFILE_FAST = "fast"
DEFAULT_PO_TOKEN_SERVER_URL = "http://127.0.0.1:4416"  # noqa: S105 - URL
UPLOAD_MEDIA_TYPES = {MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK}

YTM_DOMAIN = "https://music.youtube.com"
YTM_COOKIE_DOMAIN = ".youtube.com"
YTM_BASE_URL = f"{YTM_DOMAIN}/youtubei/v1/"
VARIOUS_ARTISTS_YTM_ID = "UCUTXlgdcKU5vfzFqHOWIvkA"
# Playlist ID's are not unique across instances for lists like 'Liked videos', 'SuperMix' etc.
# So we need to add a delimiter to make them unique
YT_PLAYLIST_ID_DELIMITER = "🎵"
PODCAST_EPISODE_SPLITTER = "|"
YT_LIKED_SONGS_PLAYLIST_ID = "LM"
YT_PERSONAL_PODCAST_PLAYLISTS = (
    "SE",  # Episodes for later
    "RDPN",  # New episodes
)
# while an episode plays its position is reported at most this often (in seconds)
PROGRESS_REPORT_INTERVAL = 300
# characters of the client playback nonce (cpn), YouTube's id for one playback
CPN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
YT_PERSONAL_PLAYLISTS = (
    YT_LIKED_SONGS_PLAYLIST_ID,  # Liked songs
    "RDTMAK5uy_kset8DisdE7LSD4TNjEVvrKRTmG7a56sY",  # SuperMix
    "RDTMAK5uy_nGQKSMIkpr4o9VI_2i56pkGliD6FQRo50",  # My Mix 1
    "RDTMAK5uy_lz2owBgwWf1mjzyn_NbxzMViQzIg8IAIg",  # My Mix 2
    "RDTMAK5uy_k5UUl0lmrrfrjMpsT0CoMpdcBz1ruAO1k",  # My Mix 3
    "RDTMAK5uy_nTsa0Irmcu2li2-qHBoZxtrpG9HuC3k_Q",  # My Mix 4
    "RDTMAK5uy_lfZhS7zmIcmUhsKtkWylKzc0EN0LW90-s",  # My Mix 5
    "RDTMAK5uy_k78ni6Y4fyyl0r2eiKkBEICh9Q5wJdfXk",  # My Mix 6
    "RDTMAK5uy_lfhhWWw9v71CPrR7MRMHgZzbH6Vku9iJc",  # My Mix 7
    "RDTMAK5uy_n_5IN6hzAOwdCnM8D8rzrs3vDl12UcZpA",  # Discover Mix
    "RDTMAK5uy_lr0LWzGrq6FU9GIxWvFHTRPQD2LHMqlFA",  # New Release Mix
    "RDTMAK5uy_nilrsVWxrKskY0ZUpVZ3zpB0u4LwWTVJ4",  # Replay Mix
    "RDTMAK5uy_mZtXeU08kxXJOUhL0ETdAuZTh1z7aAFAo",  # Archive Mix
)
DYNAMIC_PLAYLIST_TRACK_LIMIT = 300
YTM_PREMIUM_CHECK_TRACK_ID = "dQw4w9WgXcQ"
PACKAGES_TO_INSTALL = ("yt-dlp[default]", "bgutil-ytdlp-pot-provider")
DEFAULT_STREAM_URL_EXPIRATION = 3600  # 1 hour

SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SIMILAR_ARTISTS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.ALBUM_VERSIONS,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.PLAYLIST_TRACKS_MOVE,
}


# TODO: fix disabled tests
# ruff: noqa: PLW2901


def _artist_is_resolvable(artist_obj: dict[str, Any]) -> bool:
    """Check if a YTM artist object can be mapped to an artist item."""
    return bool(
        artist_obj.get("id")
        or artist_obj.get("channelId")
        or artist_obj.get("name") == "Various Artists"
    )


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return YoutubeMusicProvider(mass, manifest, config, SUPPORTED_FEATURES)


@dataclass
class EpisodePlayback:
    """A playback of a podcast episode as reported to YouTube."""

    cpn: str
    position: int
    reported_at: float = float("-inf")
    announced: bool = False
    watchtime_url: str | None = None


class YoutubeMusicProvider(RecommendationPayloadMixin, MusicProvider):
    """Provider for Youtube Music."""

    # marking an episode sends no request
    play_report_limit = None

    _headers: dict[str, str]
    _context: dict[str, Any]
    _cookies: dict[str, str]
    _cipher = None
    _yt_user: str | None
    _cookie: str
    _visitor_id: str = ""
    _yt_dlp_module = None
    _episode_playbacks: dict[str, EpisodePlayback]

    @property
    def max_concurrent_streams(self) -> int:
        """Allow a few parallel fetches and leave YouTube to enforce its account allowance."""
        return 3

    @property
    def account_id(self) -> str | None:
        """Return the username (or brand account id) the library is read from, lower-cased."""
        return str(self.get_setup_value(CONF_USERNAME) or "").strip().lower() or None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            CONF_ENTRY_UNOFFICIAL_PROVIDER,
            ConfigEntry(
                key=CONF_INCLUDE_VIDEOS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
            ),
            ConfigEntry(
                key=CONF_STREAM_PROFILE,
                type=ConfigEntryType.STRING,
                options=[
                    ConfigValueOption(STREAM_PROFILE_STABLE),
                    ConfigValueOption(STREAM_PROFILE_FAST),
                ],
                default_value=STREAM_PROFILE_STABLE,
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_AUTHENTICATED_SEARCH,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                advanced=True,
            ),
        )

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the problems the troubleshooter of this provider offers right now."""
        # the fast profile is experimental; a brand account always resolves streams the stable way
        if self.config.get_value(CONF_STREAM_PROFILE) != STREAM_PROFILE_FAST or self._yt_user:
            return []
        return [
            TroubleshootProblem(
                "tracks_do_not_start", settings={CONF_STREAM_PROFILE: STREAM_PROFILE_STABLE}
            )
        ]

    async def handle_async_init(self) -> None:
        """Set up the YTMusic provider."""
        logging.getLogger("yt_dlp").setLevel(self.logger.level + 10)
        await self._install_packages()
        self._cookie = str(self.get_setup_value(CONF_COOKIE))
        self._po_token_server_url = (
            self.get_setup_value(CONF_PO_TOKEN_SERVER_URL) or DEFAULT_PO_TOKEN_SERVER_URL
        )
        if not await self._verify_po_token_url():
            # Unreachable server isn't a credentials problem, so raise a retryable setup failure.
            raise SetupFailedError(
                "PO Token server URL is not reachable. "
                "Make sure you have installed the YT Music PO Token Generator "
                "and that it is running.",
                translation_key="po_token_server_unreachable",
                translation_owner=self.translation_owner,
            )
        yt_username = str(self.get_setup_value(CONF_USERNAME))
        self._yt_user = yt_username if is_brand_account(yt_username) else None
        # yt-dlp needs a netscape formatted cookie
        self._netscape_cookie = convert_to_netscape(self._cookie, YTM_COOKIE_DOMAIN)
        try:
            # every ytmusicapi client fetches a visitor id of its own, unless the headers carry one
            self._visitor_id = await get_visitor_id()
        except RequestException as err:
            # YouTube being unreachable (e.g. right after a host reboot) is worth a retry
            raise SetupFailedError(f"YouTube Music is not reachable: {err}") from err
        self._initialize_headers()
        self._initialize_context()
        self._cookies = {"CONSENT": "YES+1"}
        self._episode_playbacks = {}
        # get default language (that is supported by YTM)
        mass_locale = self.mass.metadata.locale
        for lang_code in SUPPORTED_LANGUAGES:
            if lang_code in (mass_locale, mass_locale.split("_")[0]):
                self.language = lang_code
                break
        else:
            self.language = "en"
        if not await self._user_has_ytm_premium():
            raise LoginFailed("User does not have Youtube Music Premium")

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Handle a config update."""
        await super().update_config(config, changed_keys)
        if changed_keys & {f"values/{CONF_INCLUDE_VIDEOS}", f"values/{CONF_AUTHENTICATED_SEARCH}"}:
            # cached search results do not record the search settings they were made with
            for provider in (self.instance_id, self.mass.music.domain):
                await self.mass.cache.delete(
                    None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider=provider
                )

    # the checksum invalidates entries cached before the search was pinned to English
    @use_cache(
        3600 * 24 * 7, category=CACHE_CATEGORY_SEARCH_RESULTS, cache_checksum="english_search_v1"
    )  # Cache for 7 days
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Perform search on musicprovider.

        :param search_query: Search query.
        :param media_types: A list of media_types to include. All types if None.
        :param limit: Number of items to return in the search (per type).
        """
        parsed_results = SearchResults()
        ytm_filter: YTMSearchFilter | None = None
        if len(media_types) == 1:
            # YTM does not support multiple searchtypes, falls back to all if no type given
            if media_types[0] == MediaType.ARTIST:
                ytm_filter = "artists"
            if media_types[0] == MediaType.ALBUM:
                ytm_filter = "albums"
            if media_types[0] == MediaType.TRACK:
                ytm_filter = "songs"
            if media_types[0] == MediaType.PLAYLIST:
                ytm_filter = "playlists"
            if media_types[0] == MediaType.PODCAST:
                ytm_filter = "podcasts"
            if media_types[0] == MediaType.RADIO:
                # bit of an edge case but still good to handle
                return parsed_results
        authenticated = bool(self.config.get_value(CONF_AUTHENTICATED_SEARCH))
        account: dict[str, Any] = (
            {"headers": self._headers, "user": self._yt_user} if authenticated else {}
        )
        include_videos = ytm_filter == "songs" and bool(self.config.get_value(CONF_INCLUDE_VIDEOS))
        results, videos, uploads = await asyncio.gather(
            search(query=search_query, ytm_filter=ytm_filter, limit=limit, **account),
            search(query=search_query, ytm_filter="videos", limit=limit, **account)
            if include_videos
            else _no_results(),
            # uploads only come back from their own scope, which needs the account
            search(query=search_query, scope="uploads", limit=limit, **account)
            if authenticated and UPLOAD_MEDIA_TYPES & set(media_types)
            else _no_results(),
        )
        if include_videos:
            # some tracks only exist as a video; interleave so videos survive the limit cut
            results = [item for pair in zip_longest(results, videos) for item in pair if item]
            results = results[:limit]
        upload_items = await asyncio.gather(
            *(self._parse_upload_search_result(result, media_types) for result in uploads)
        )
        items: list[MediaItemType] = [item for item in upload_items if item]
        for result in results:
            with suppress(InvalidDataError):
                if item := self._parse_search_result(result, media_types):
                    items.append(item)
        artists: list[Artist] = []
        albums: list[Album] = []
        playlists: list[Playlist] = []
        tracks: list[Track] = []
        podcasts: list[Podcast] = []
        for item in items:
            match item:
                case Artist():
                    artists.append(item)
                case Album():
                    albums.append(item)
                case Playlist():
                    playlists.append(item)
                case Track():
                    tracks.append(item)
                case Podcast():
                    podcasts.append(item)
        # uploads come first, so the user's own items survive the limit cut
        parsed_results.artists = artists[:limit]
        parsed_results.albums = albums[:limit]
        parsed_results.playlists = playlists[:limit]
        parsed_results.tracks = tracks[:limit]
        parsed_results.podcasts = podcasts[:limit]
        return parsed_results

    async def sync_library(self, media_type: MediaType) -> None:
        """Run library sync for this provider."""
        try:
            await super().sync_library(media_type)
        except LoginFailed as err:
            # Every following sync fails the same way until the cookie is replaced,
            # so hand the provider back to the user for re-authentication.
            if self.available:
                self.unload_with_error(err)
            raise

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve all library artists from Youtube Music."""
        artists_obj = await get_library_artists(
            headers=self._headers, language=self.language, user=self._yt_user
        )
        for artist in artists_obj:
            yield self._parse_artist(artist)

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve all library albums from Youtube Music."""
        albums_obj = await get_library_albums(
            headers=self._headers, language=self.language, user=self._yt_user
        )
        for album in albums_obj:
            yield self._parse_album(album, album["browseId"])

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve all library playlists from the provider."""
        playlists_obj = await get_library_playlists(
            headers=self._headers, language=self.language, user=self._yt_user
        )
        for playlist in playlists_obj:
            playlist_id = playlist["id"]
            if playlist_id in YT_PERSONAL_PODCAST_PLAYLISTS:
                continue
            yield self._parse_playlist(playlist)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from Youtube Music."""
        tracks_obj = await get_library_tracks(
            headers=self._headers, language=self.language, user=self._yt_user
        )
        for track in tracks_obj:
            # Library tracks sometimes do not have a valid artist id
            # In that case, call the API for track details based on track id
            try:
                yield self._parse_track(track)
            except InvalidDataError:
                try:
                    full_track = await self.get_track(track["videoId"])
                except (MediaNotFoundError, YTMusicServerError) as err:
                    self.report_skipped_sync_item(MediaType.TRACK, track["videoId"], err)
                    continue
                if "entityId" in track:
                    for mapping in full_track.provider_mappings:
                        mapping.is_unique = True
                yield full_track

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve the library podcasts from Youtube Music."""
        podcasts_obj = await get_library_podcasts(
            headers=self._headers, language=self.language, user=self._yt_user
        )
        for podcast in podcasts_obj:
            podcast_id = podcast.get("podcastId")
            if podcast_id in YT_PERSONAL_PODCAST_PLAYLISTS:
                continue
            yield self._parse_podcast(podcast)

    @use_cache(3600 * 24 * 30)  # Cache for 30 days
    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        if album_obj := await self._get_album_obj(prov_album_id):
            return self._parse_album(album_obj=album_obj, album_id=prov_album_id)
        msg = f"Item {prov_album_id} not found"
        raise MediaNotFoundError(msg)

    @use_cache(3600 * 24 * 30, allow_expired_cache=True)  # Cache for 30 days
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        album_obj = await self._get_album_obj(prov_album_id)
        if not album_obj.get("tracks"):
            return []
        album_artists = [
            artist for artist in album_obj.get("artists") or [] if _artist_is_resolvable(artist)
        ]
        tracks = []
        for track_number, track_obj in enumerate(album_obj["tracks"], 1):
            # YTM omits the artist id on some album tracks, which drops them below.
            # Credit those to the album artist, like YTM's own UI does.
            if album_artists and not any(
                _artist_is_resolvable(artist) for artist in track_obj.get("artists") or []
            ):
                track_obj = {**track_obj, "artists": album_artists}
            try:
                track = self._parse_track(track_obj=track_obj, track_number=track_number)
            except InvalidDataError:
                continue
            tracks.append(track)
        return tracks

    @use_cache(3600 * 24 * 7)  # Cache for 7 days
    async def get_album_versions(self, prov_album_id: str) -> list[Album]:
        """
        Get albums that YTM has indicated as alternate versions to the given album.

        YTM won't surface these variants via search, so we must explicitly grab
        them out of the other_versions field.
        """
        if album_obj := await self._get_album_obj(prov_album_id):
            return [
                self._parse_album(album_obj=ov, album_id=ov["browseId"])
                for ov in album_obj.get("other_versions", [])
            ]
        msg = f"Item {prov_album_id} not found"
        raise MediaNotFoundError(msg)

    @use_cache(3600 * 24 * 30)  # Cache for 30 days
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        if artist_obj := await self._get_artist_obj(prov_artist_id, self.language):
            return self._parse_artist(artist_obj=artist_obj)
        msg = f"Item {prov_artist_id} not found"
        raise MediaNotFoundError(msg)

    @use_cache(3600 * 24 * 30)  # Cache for 30 days
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        if track_obj := await get_track(
            prov_track_id=prov_track_id,
            headers=self._headers,
            language=self.language,
            user=self._yt_user,
        ):
            return self._parse_track(track_obj)
        msg = f"Item {prov_track_id} not found"
        raise MediaNotFoundError(msg)

    @use_cache(3600 * 24 * 7)  # Cache for 7 days
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        # Grab the full playlist by default
        limit = None
        # Grab the playlist id from the full url in case of personal playlists
        if YT_PLAYLIST_ID_DELIMITER in prov_playlist_id:
            prov_playlist_id = prov_playlist_id.split(YT_PLAYLIST_ID_DELIMITER, maxsplit=1)[0]
        if (
            prov_playlist_id in YT_PERSONAL_PLAYLISTS
            and prov_playlist_id != YT_LIKED_SONGS_PLAYLIST_ID
        ):
            # Personal playlists are dynamic and can result in endless tracks
            # limit to avoid memory issues
            limit = DYNAMIC_PLAYLIST_TRACK_LIMIT
        if playlist_obj := await get_playlist(
            prov_playlist_id=prov_playlist_id,
            headers=self._headers,
            language=self.language,
            user=self._yt_user,
            limit=limit,
        ):
            return self._parse_playlist(playlist_obj)
        msg = f"Item {prov_playlist_id} not found"
        raise MediaNotFoundError(msg)

    @use_cache(3600 * 3, allow_expired_cache=True)  # Cache for 3 hours
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return playlist tracks for the given provider playlist id."""
        if page > 0:
            # paging not supported, we always return the whole list at once
            return []
        # Grab the full playlist by default
        limit = None
        # Grab the playlist id from the full url in case of personal playlists
        if YT_PLAYLIST_ID_DELIMITER in prov_playlist_id:
            prov_playlist_id = prov_playlist_id.split(YT_PLAYLIST_ID_DELIMITER, maxsplit=1)[0]
        if (
            prov_playlist_id in YT_PERSONAL_PLAYLISTS
            and prov_playlist_id != YT_LIKED_SONGS_PLAYLIST_ID
        ):
            # Personal playlists are dynamic and can result in endless tracks
            # limit to avoid memory issues
            limit = DYNAMIC_PLAYLIST_TRACK_LIMIT
        # Add a try to prevent MA from stopping syncing whenever we fail a single playlist
        try:
            playlist_obj = await get_playlist(
                prov_playlist_id=prov_playlist_id,
                headers=self._headers,
                user=self._yt_user,
                limit=limit,
            )
        except KeyError as ke:
            self.logger.warning("Could not load playlist: %s: %s", prov_playlist_id, ke)
            return []
        if "tracks" not in playlist_obj:
            return []
        result = []
        # TODO: figure out how to handle paging in YTM
        for index, track_obj in enumerate(playlist_obj["tracks"], 1):
            if track_obj["isAvailable"]:
                # Playlist tracks sometimes do not have a valid artist id
                # In that case, call the API for track details based on track id
                try:
                    if track := self._parse_track(track_obj):
                        track.position = index
                        result.append(track)
                except InvalidDataError:
                    if track := await self.get_track(track_obj["videoId"]):
                        track.position = index
                        result.append(track)
        # YTM doesn't seem to support paging so we ignore offset and limit
        return result

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)  # Cache for 7 days
    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Retrieve a list of artists similar to the provided artist."""
        artist_obj = await self._get_artist_obj(prov_artist_id, "en")
        artists = []

        for similar_artist in artist_obj.get("related", {}).get("results", []):
            # ytmusicapi returns related artists as if they were tracks,
            # reshape into something _parse_artist() will understand.
            fake_artist = {
                "channelId": similar_artist["browseId"],
                "name": similar_artist["title"],
                "thumbnails": similar_artist["thumbnails"],
            }
            artists.append(self._parse_artist(fake_artist))

        return artists[:limit]

    @use_cache(3600 * 24 * 7, cache_checksum="v1", allow_expired_cache=True)  # Cache for 7 days
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of albums for the given artist."""
        artist_obj = await self._get_artist_obj(prov_artist_id, "en")

        # get_artist() only embeds ~10 item previews, so fetch each section separately.
        # "singles" covers singles and EPs, "shows" covers radio shows and audio dramas.
        sections = [
            (key, section)
            for key in ("albums", "singles", "shows")
            if (section := artist_obj.get(key))
        ]
        to_hydrate = [
            (key, section)
            for key, section in sections
            if section.get("browseId") and section.get("params")
        ]
        hydrated_sections = await asyncio.gather(
            *(
                get_artist_albums(
                    channel_id=section["browseId"],
                    params=section["params"],
                    headers=self._headers,
                    language=self.language,
                    user=self._yt_user,
                )
                for _key, section in to_hydrate
            ),
            return_exceptions=True,
        )
        sections_by_key = dict(
            zip((key for key, _section in to_hydrate), hydrated_sections, strict=True)
        )

        seen: set[str] = set()
        albums: list[Album] = []
        for key, section in sections:
            result = sections_by_key.get(key)
            if isinstance(result, BaseException):
                if isinstance(result, (KeyError, IndexError, TypeError)):
                    # ytmusicapi fails to parse some empty sections; keep the preview instead.
                    self.logger.warning(
                        "Failed to hydrate YouTube Music artist %s section %r, "
                        "using the inline preview instead",
                        artist_obj.get("name", prov_artist_id),
                        key,
                        exc_info=result,
                    )
                    items = section.get("results", [])
                else:
                    # Network/auth errors should not be cached as a complete discography.
                    raise result
            else:
                items = result if result is not None else section.get("results", [])

            for album_obj in items:
                browse_id = album_obj.get("browseId")
                if not browse_id or browse_id in seen:
                    continue
                seen.add(browse_id)
                if not album_obj.get("artists"):
                    album_obj["artists"] = [
                        {"id": artist_obj["channelId"], "name": artist_obj["name"]}
                    ]
                albums.append(self._parse_album(album_obj, browse_id))

        return albums

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)  # Cache for 7 days
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of 25 most popular tracks for the given artist."""
        artist_obj = await self._get_artist_obj(prov_artist_id, "en")
        if artist_obj.get("songs") and artist_obj["songs"].get("browseId"):
            prov_playlist_id = artist_obj["songs"]["browseId"]
            playlist_tracks = await self.get_playlist_tracks(prov_playlist_id)
            return playlist_tracks[:25]
        return []

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get the full details of a Podcast."""
        podcast_obj = await self._get_podcast_obj(prov_podcast_id)
        return self._parse_podcast(podcast_obj)

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all episodes from a podcast."""
        podcast_obj = await self._get_podcast_obj(prov_podcast_id)
        podcast_obj["podcastId"] = prov_podcast_id
        podcast = self._parse_podcast(podcast_obj)
        episodes = podcast_obj.get("episodes", [])
        total = len(episodes)
        # API lists newest-first; number down so bigger position = newer
        for idx, episode_obj in enumerate(episodes):
            episode = self._parse_podcast_episode(episode_obj, podcast)
            episode.position = total - idx
            yield episode

    @use_cache(3600 * 3)  # Cache for 3 hours
    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get a single Podcast Episode."""
        podcast_id, episode_id = prov_episode_id.split(PODCAST_EPISODE_SPLITTER)
        podcast = await self.get_podcast(podcast_id)
        episode_obj = await get_podcast_episode(episode_id, headers=self._headers)
        episode = self._parse_podcast_episode(episode_obj, podcast)
        episode.position = 0
        return episode

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """
        Get the resume point YouTube holds for a podcast episode.

        :param item_id: The podcast episode id.
        :param media_type: The media type of the item.
        """
        if media_type != MediaType.PODCAST_EPISODE:
            raise NotImplementedError
        video_id = item_id.split(PODCAST_EPISODE_SPLITTER)[1]
        try:
            episode_obj = await get_podcast_episode(
                video_id, headers=self._headers, user=self._yt_user
            )
            # the percentage only tells whether the episode was finished, as YouTube updates it
            # less often than the resume point
            if int(episode_obj.get("progressPercentage") or 0) >= 100:
                # the episode page only shows a rounded duration, the (cached) video details the exact one
                duration = (await self.get_track(video_id)).duration
                return True, round(duration * 1000), None
            start_seconds = await get_episode_start_seconds(
                video_id, headers=self._headers, user=self._yt_user
            )
        except (
            YTMusicError,
            RequestException,
            KeyError,
            MediaNotFoundError,
            RetriesExhausted,
        ) as err:
            # without YouTube's progress the episode resumes from Music Assistant's own
            self.logger.debug("Unable to get the progress of episode %s: %s", video_id, err)
            raise NotImplementedError from err
        return False, start_seconds * 1000, None

    async def on_stream_started(self, streamdetails: StreamDetails) -> None:
        """Announce a started podcast episode to YouTube, so even a short listen is reported."""
        if streamdetails.media_type != MediaType.PODCAST_EPISODE:
            return
        await self._start_episode_playback(streamdetails.item_id, int(streamdetails.seek_position))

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
        Report the position of a podcast episode to YouTube, so its apps resume from there.

        :param media_type: The media type of the played item.
        :param prov_item_id: The provider item id.
        :param fully_played: Whether the item was played to the end.
        :param position: The last known position in seconds.
        :param media_item: The played item.
        :param is_playing: Whether the item is still playing.
        """
        if media_type != MediaType.PODCAST_EPISODE:
            return
        video_id = prov_item_id.split(PODCAST_EPISODE_SPLITTER)[1]
        playback = self._episode_playbacks.get(video_id)
        if playback is None:
            # marking an episode (un)played is no playback, so YouTube gets no report of it
            if not is_playing:
                return
            # the stream of a resumed pause is the same, so no start was announced for it
            playback = await self._start_episode_playback(video_id, position)
        if is_playing and time.monotonic() - playback.reported_at < PROGRESS_REPORT_INTERVAL:
            return
        # stamped before any request, so a failed or slow report is not retried every tick
        playback.reported_at = time.monotonic()
        if not is_playing:
            # a pause, stop or finish ends this playback
            self._episode_playbacks.pop(video_id, None)
        # a failed announcement is tried again with the next report
        if not playback.announced:
            playback.watchtime_url = await self._announce_episode_playback(
                video_id, playback.cpn, playback.position
            )
            playback.announced = True
        if playback.watchtime_url:
            await self._report_episode_position(playback, position)

    async def library_add(self, item: MediaItemType) -> bool:
        """Add an item to the library."""
        result = False
        if item.media_type == MediaType.ARTIST:
            result = await library_add_remove_artist(
                headers=self._headers, prov_artist_id=item.item_id, add=True, user=self._yt_user
            )
        elif item.media_type == MediaType.ALBUM:
            result = bool(
                await library_add_remove_album(
                    headers=self._headers, prov_item_id=item.item_id, add=True, user=self._yt_user
                )
            )
        elif item.media_type == MediaType.PLAYLIST:
            result = await library_add_remove_playlist(
                headers=self._headers, prov_item_id=item.item_id, add=True, user=self._yt_user
            )
        elif item.media_type == MediaType.TRACK:
            raise NotImplementedError
        return result

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove an item from the library."""
        result = False
        try:
            if media_type == MediaType.ARTIST:
                result = await library_add_remove_artist(
                    headers=self._headers,
                    prov_artist_id=prov_item_id,
                    add=False,
                    user=self._yt_user,
                )
            elif media_type == MediaType.ALBUM:
                result = bool(
                    await library_add_remove_album(
                        headers=self._headers,
                        prov_item_id=prov_item_id,
                        add=False,
                        user=self._yt_user,
                    )
                )
            elif media_type == MediaType.PLAYLIST:
                result = await library_add_remove_playlist(
                    headers=self._headers, prov_item_id=prov_item_id, add=False, user=self._yt_user
                )
            elif media_type == MediaType.TRACK:
                raise NotImplementedError
        except YTMusicServerError as err:
            # YTM raises if trying to remove an item that is not in the library
            raise NotImplementedError(err) from err
        return result

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """
        Like, dislike or clear the rating of a track on YouTube Music.

        :param prov_item_id: The YouTube Music video id of the track.
        :param media_type: Media type of the item, only tracks can be rated.
        :param favorite: True to like, False to dislike, None to clear the rating.
        """
        if media_type != MediaType.TRACK:
            return
        if favorite is None:
            rating = LikeStatus.INDIFFERENT
        else:
            rating = LikeStatus.LIKE if favorite else LikeStatus.DISLIKE
        await rate_track(
            headers=self._headers, prov_track_id=prov_item_id, rating=rating, user=self._yt_user
        )

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        # Grab the playlist id from the full url in case of personal playlists
        if YT_PLAYLIST_ID_DELIMITER in prov_playlist_id:
            prov_playlist_id = prov_playlist_id.split(YT_PLAYLIST_ID_DELIMITER, maxsplit=1)[0]
        await add_remove_playlist_tracks(
            headers=self._headers,
            prov_playlist_id=prov_playlist_id,
            prov_track_ids=prov_track_ids,
            add=True,
            user=self._yt_user,
        )

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        # Grab the playlist id from the full url in case of personal playlists
        if YT_PLAYLIST_ID_DELIMITER in prov_playlist_id:
            prov_playlist_id = prov_playlist_id.split(YT_PLAYLIST_ID_DELIMITER, maxsplit=1)[0]
        entries = await self._get_playlist_entries(prov_playlist_id)
        tracks_to_delete = []
        for position, track in enumerate(entries, 1):
            if position in positions_to_remove:
                # YT needs both the videoId and the setVideoId in order to remove
                # the track. Thus, we need to obtain the playlist details and
                # grab the info from there.
                tracks_to_delete.append(
                    {"videoId": track["videoId"], "setVideoId": track["setVideoId"]}
                )
        if not tracks_to_delete:
            return

        await add_remove_playlist_tracks(
            headers=self._headers,
            prov_playlist_id=prov_playlist_id,
            prov_track_ids=tracks_to_delete,
            add=False,
            user=self._yt_user,
        )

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
        await self.move_playlist_tracks(prov_playlist_id, [from_position], to_position)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """
        Move tracks of a playlist as one block to another position.

        :param prov_playlist_id: The playlist id on the provider.
        :param positions: The current positions of the tracks, 1-based.
        :param to_position: The position the block's first track ends up at, 1-based. None
            moves the tracks to the end of the playlist.
        :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
        """
        # Grab the playlist id from the full url in case of personal playlists
        if YT_PLAYLIST_ID_DELIMITER in prov_playlist_id:
            prov_playlist_id = prov_playlist_id.split(YT_PLAYLIST_ID_DELIMITER, maxsplit=1)[0]
        entries = await self._get_playlist_entries(prov_playlist_id)
        if to_position is None:
            to_position = len(entries) - len(positions) + 1
        selected = validate_playlist_block_move(len(entries), positions, to_position)
        if selected == list(range(to_position, to_position + len(selected))):
            return
        moved = [entries[pos - 1]["setVideoId"] for pos in selected]
        rest = [entry for pos, entry in enumerate(entries, 1) if pos not in selected]
        successor = rest[to_position - 1]["setVideoId"] if to_position <= len(rest) else None
        await move_playlist_entries(
            headers=self._headers,
            prov_playlist_id=prov_playlist_id,
            set_video_ids=moved,
            successor=successor,
            user=self._yt_user,
        )

    @use_cache(3600 * 24, allow_expired_cache=True)  # Cache for 1 day
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Retrieve a dynamic list of tracks based on the provided item."""
        result = await get_song_radio_tracks(
            headers=self._headers, prov_item_id=prov_track_id, limit=limit, user=self._yt_user
        )
        if "tracks" in result:
            tracks = []
            for track in result["tracks"]:
                # Playlist tracks sometimes do not have a valid artist id
                # In that case, call the API for track details based on track id
                try:
                    track = self._parse_track(track)
                    if track:
                        tracks.append(track)
                except InvalidDataError:
                    if track := await self.get_track(track["videoId"]):
                        tracks.append(track)
            return tracks
        return []

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        if media_type == MediaType.PODCAST_EPISODE:
            item_id = item_id.split(PODCAST_EPISODE_SPLITTER)[1]
        stream_format = await self._get_stream_format(item_id=item_id)
        self.logger.debug("Found stream_format: %s for song %s", stream_format["format"], item_id)
        url = stream_format["url"]
        expiration = DEFAULT_STREAM_URL_EXPIRATION
        if parsed := parse_qs(urlparse(url).query):
            if expire_ts := parsed.get("expire", [None])[0]:
                expiration = int(expire_ts) - int(time.time())
        stream_details = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            media_type=media_type,
            audio_format=AudioFormat(
                content_type=ContentType.try_parse(stream_format["audio_ext"]),
            ),
            stream_type=StreamType.HTTP,
            path=url,
            can_seek=True,
            allow_seek=True,
            expiration=expiration,
            # YouTube throttles delivery to ~playback rate, so treat it as a live-paced source.
            is_realtime=True,
        )
        if (audio_channels := stream_format.get("audio_channels")) and str(
            audio_channels
        ).isdigit():
            stream_details.audio_format.channels = int(audio_channels)
        if asr := stream_format.get("asr"):
            stream_details.audio_format.sample_rate = int(asr)
        return stream_details

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this provider's available recommendation rows, without items."""
        rows = await self._recommendation_rows_from_payload()
        rows.append(
            RecommendationFolder(
                name="Mixed for you",
                translation_key="mixed_for_you",
                item_id=f"{self.instance_id}_mixed_for_you",
                provider=self.instance_id,
                icon="mdi:shuffle-variant",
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
        if item_id == f"{self.instance_id}_mixed_for_you":
            return (await self._get_mixed_for_you_folder()).items
        return await self._recommendation_items_from_payload(item_id)

    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch the home feed and parse its sections into recommendation folders with items."""
        recommendations = await get_home(self._headers, self.language, user=self._yt_user)

        def _parse_sections() -> list[RecommendationFolder]:
            # building model objects from the raw payload is CPU-bound; run off the event loop
            folders: list[RecommendationFolder] = []
            for section in recommendations:
                if not section.get("title"):
                    # an untitled home section has no name or id to show it under
                    self.logger.debug("Skipping untitled home section: %s", section)
                    continue
                folder = RecommendationFolder(
                    name=section["title"],
                    item_id=f"{self.instance_id}_{section['title']}",
                    provider=self.instance_id,
                    icon=determine_recommendation_icon(section["title"]),
                    enabled_by_default=False,
                )
                for recommended_item in section.get("contents", []):
                    if not recommended_item:
                        continue  # yeah this seems to happen sometimes ?!
                    if recommended_item.get("videoId"):
                        # Probably a track
                        try:
                            track = self._parse_track(recommended_item)
                            folder.items.append(track)
                        except InvalidDataError:
                            self.logger.debug(
                                "Invalid track in recommendations: %s", recommended_item
                            )
                            continue
                    elif recommended_item.get("playlistId"):
                        # Probably a playlist
                        recommended_item["id"] = recommended_item["playlistId"]
                        del recommended_item["playlistId"]
                        folder.items.append(self._parse_playlist(recommended_item))
                    elif recommended_item.get("subscribers"):
                        # Probably artist, but it's in that same weird album-like format
                        # that you see for the get_similar_artists payload
                        fake_artist = {
                            "channelId": recommended_item["browseId"],
                            "name": recommended_item["title"],
                            "thumbnails": recommended_item["thumbnails"],
                        }
                        folder.items.append(self._parse_artist(fake_artist))
                    elif recommended_item.get("browseId"):
                        if podcast := self._parse_browse_podcast(recommended_item):
                            folder.items.append(podcast)
                        else:
                            # Probably an album
                            folder.items.append(self._parse_album(recommended_item))
                    elif recommended_item.get("videoType") == "MUSIC_VIDEO_TYPE_PODCAST_EPISODE":
                        # Podcast episodes show up here without a videoId/browseId,
                        # so there is no playable item to build from them
                        self.logger.debug(
                            "Skipping podcast episode in recommendation folder: %s",
                            recommended_item.get("title"),
                        )
                        continue
                    else:
                        self.logger.warning(
                            "Unknown item type in recommendation folder: %s",
                            recommended_item,
                        )
                        continue
                folders.append(folder)
            return folders

        return await asyncio.to_thread(_parse_sections)

    @use_cache(3600 * 24, allow_expired_cache=True)  # Cache for 24 hours
    async def _get_mixed_for_you_folder(self) -> RecommendationFolder:
        """
        Build the "Mixed for you" recommendation folder from the user's personal mixes.

        :return: The folder, which has no items when no personal mixes are available.
        """
        mixed_for_you_folder = RecommendationFolder(
            name="Mixed for you",
            translation_key="mixed_for_you",
            item_id=f"{self.instance_id}_mixed_for_you",
            provider=self.instance_id,
            icon="mdi:shuffle-variant",
        )

        async def _get_personal_playlist_preview(playlist_id: str) -> Playlist | None:
            if playlist_id == YT_LIKED_SONGS_PLAYLIST_ID:
                return None
            try:
                playlist_obj = await get_playlist(
                    prov_playlist_id=playlist_id,
                    headers=self._headers,
                    language=self.language,
                    user=self._yt_user,
                    limit=5,  # limit fetched tracks here to reduce payload size
                )
                return self._parse_playlist(playlist_obj)
            except MediaNotFoundError:
                # personal playlist might not be available for all users, ignore if not found
                return None
            except Exception as err:  # noqa: BLE001 - one mix must not fail the others
                self.logger.debug("Failed to fetch personal mix %s: %s", playlist_id, err)
                return None

        playlist_previews = await asyncio.gather(
            *(_get_personal_playlist_preview(playlist_id) for playlist_id in YT_PERSONAL_PLAYLISTS)
        )
        mixed_for_you_folder.items.extend(
            preview for preview in playlist_previews if preview is not None
        )
        return mixed_for_you_folder

    async def _post_data(self, endpoint: str, data: dict[str, str], **kwargs: Any) -> Any:
        """Post data to the given endpoint."""
        url = f"{YTM_BASE_URL}{endpoint}"
        data.update(self._context)
        async with self.mass.http_session.post(
            url,
            headers=self._headers,
            json=data,
            ssl=False,
            cookies=self._cookies,
        ) as response:
            return await response.json()

    async def _get_data(self, url: str, params: dict[str, Any] | None = None) -> str:
        """Get data from the given URL."""
        async with self.mass.http_session.get(
            url, headers=self._headers, params=params, cookies=self._cookies
        ) as response:
            return await response.text()

    def _initialize_headers(self) -> None:
        """Initialize the headers to include in the requests."""
        headers = {
            # mimics a browser on the YouTube Music website, which has no public API
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:72.0) Gecko/20100101 Firefox/72.0",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.5",
            "Content-Type": "application/json",
            "X-Goog-AuthUser": "0",
            "x-origin": YTM_DOMAIN,
            "Cookie": self._cookie,
        }
        if "__Secure-3PAPISID" not in self._cookie:
            raise LoginFailed(
                "Invalid Cookie detected. Cookie is missing the __Secure-3PAPISID field. "
                "Please ensure you are passing the correct cookie. "
                "You can verify this by checking if the string "
                "'__Secure-3PAPISID' is present in the cookie string."
            )
        sapisid = sapisid_from_cookie(self._cookie)
        headers["Authorization"] = get_authorization(sapisid + " " + YTM_DOMAIN)
        if self._visitor_id:
            headers["X-Goog-Visitor-Id"] = self._visitor_id
        self._headers = headers

    def _initialize_context(self) -> None:
        """Initialize the context to use in requests."""
        self._context = {
            "context": {
                "client": {"clientName": "WEB_REMIX", "clientVersion": "0.1"},
                "user": {},
            }
        }

    def _parse_search_result(
        self, result: dict[str, Any], media_types: list[MediaType]
    ) -> MediaItemType | None:
        """Parse a search result, None when its media type was not asked for."""
        result_type = result["resultType"]
        if result_type == "artist" and MediaType.ARTIST in media_types:
            return self._parse_artist(result)
        if result_type == "album" and MediaType.ALBUM in media_types:
            return self._parse_album(result)
        if result_type == "playlist" and MediaType.PLAYLIST in media_types:
            return self._parse_playlist(result)
        if result_type == "podcast" and MediaType.PODCAST in media_types:
            return self._parse_browse_podcast(result)
        if result_type in ("song", "video") and MediaType.TRACK in media_types:
            return self._parse_track(result)
        return None

    async def _parse_upload_search_result(
        self, result: dict[str, Any], media_types: list[MediaType]
    ) -> MediaItemType | None:
        """Parse an uploads search result, None when it is invalid or not asked for."""
        try:
            item = self._parse_search_result(result, media_types)
        except InvalidDataError:
            # an untagged upload has no artist credit, same as in the library sync
            if result["resultType"] != "song" or not result.get("videoId"):
                return None
            try:
                item = await self.get_track(result["videoId"])
            except MediaNotFoundError, YTMusicServerError:
                return None
        if item:
            # upload search results carry no entityId, so mark them here
            for mapping in item.provider_mappings:
                mapping.is_unique = True
        return item

    def _parse_album(self, album_obj: dict[str, Any], album_id: str | None = None) -> Album:
        """Parse a YT Album response to an Album model object."""
        album_id = album_id or album_obj.get("id") or album_obj.get("browseId")

        if not album_id:
            raise InvalidDataError("Album ID is required but not found")

        if "title" in album_obj:
            name, version = parse_title_and_version(album_obj["title"])
        elif "name" in album_obj:
            name, version = parse_title_and_version(album_obj["name"])
        else:
            name, version = "", ""
        album = Album(
            item_id=album_id,
            name=name,
            version=version,
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(album_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=(
                        f"{YTM_DOMAIN}/playlist?list={playlist_id}"
                        if (playlist_id := album_obj.get("audioPlaylistId"))
                        else f"{YTM_DOMAIN}/browse/{album_id}"
                    ),
                    is_unique=str(album_id).startswith(UPLOAD_ALBUM_ID_PREFIX) or None,
                )
            },
            favorite=_favorite_from_like_status(album_obj),
        )
        if album_obj.get("year") and album_obj["year"].isdigit():
            album.year = int(album_obj["year"])
        if "thumbnails" in album_obj:
            album.metadata.images = UniqueList(self._parse_thumbnails(album_obj["thumbnails"]))
        if description := album_obj.get("description"):
            album.metadata.description = unquote(description)
        if "isExplicit" in album_obj:
            # the page of an explicit album flags only its tracks
            album.metadata.explicit = album_obj["isExplicit"] or any(
                track.get("isExplicit") for track in album_obj.get("tracks") or ()
            )
        if album_artists := album_obj.get("artists"):
            album.artists = UniqueList(
                [
                    self._get_artist_item_mapping(artist)
                    for artist in album_artists
                    if _artist_is_resolvable(artist)
                ]
            )
        if "type" in album_obj:
            album.album_type = _album_type_labels(self.language).get(
                album_obj["type"].casefold(), AlbumType.UNKNOWN
            )

        # Try inference - override if it finds something more specific
        inferred_type = infer_album_type(name, version)
        if inferred_type in (AlbumType.SOUNDTRACK, AlbumType.LIVE):
            album.album_type = inferred_type

        return album

    def _parse_artist(self, artist_obj: dict[str, Any]) -> Artist:
        """Parse a YT Artist response to Artist model object."""
        artist_id = None
        if "channelId" in artist_obj:
            artist_id = artist_obj["channelId"]
        elif artist_obj.get("id"):
            artist_id = artist_obj["id"]
        elif artist_obj["name"] == "Various Artists":
            artist_id = VARIOUS_ARTISTS_YTM_ID
        if not artist_id:
            msg = "Artist does not have a valid ID"
            raise InvalidDataError(msg)
        is_upload = str(artist_id).startswith(UPLOAD_ARTIST_ID_PREFIX)
        artist = Artist(
            item_id=artist_id,
            name=artist_obj["name"],
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(artist_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/browse/{artist_id}"
                    if is_upload
                    else f"{YTM_DOMAIN}/channel/{artist_id}",
                    is_unique=is_upload or None,
                )
            },
            favorite=_favorite_from_like_status(artist_obj),
        )
        if "description" in artist_obj:
            artist.metadata.description = artist_obj["description"]
        if artist_obj.get("thumbnails"):
            artist.metadata.images = self._parse_thumbnails(artist_obj["thumbnails"])
        return artist

    def _parse_playlist(self, playlist_obj: dict[str, Any]) -> Playlist:
        """Parse a YT Playlist response to a Playlist object."""
        raw_playlist_id = playlist_obj["id"]
        playlist_id = raw_playlist_id
        playlist_name = playlist_obj["title"]
        is_editable = playlist_obj.get("owned", playlist_obj.get("privacy", "") == "PRIVATE")
        # Playlist ID's are not unique across instances for lists like 'Likes', 'Supermix', etc.
        # So suffix with the instance id to make them unique
        if playlist_id in YT_PERSONAL_PLAYLISTS:
            playlist_id = f"{playlist_id}{YT_PLAYLIST_ID_DELIMITER}{self.instance_id}"
            playlist_name = f"{playlist_name} ({self.name})"
        playlist = Playlist(
            item_id=playlist_id,
            provider=self.instance_id,
            name=playlist_name,
            provider_mappings={
                ProviderMapping(
                    item_id=playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={raw_playlist_id}",
                    is_unique=is_editable,  # user-owned playlists are unique
                )
            },
            is_editable=is_editable,
            favorite=_favorite_from_like_status(playlist_obj),
        )
        if "description" in playlist_obj:
            playlist.metadata.description = playlist_obj["description"]
        if playlist_obj.get("thumbnails"):
            playlist.metadata.images = self._parse_thumbnails(playlist_obj["thumbnails"])

        if authors := playlist_obj.get("author"):
            if isinstance(authors, str):
                playlist.owner = authors
            elif isinstance(authors, list):
                playlist.owner = authors[0]["name"]
            else:
                playlist.owner = authors["name"]
        else:
            playlist.owner = self.name
        return playlist

    def _parse_track(self, track_obj: dict[str, Any], track_number: int = 0) -> Track:
        """Parse a YT Track response to a Track model object."""
        if not track_obj.get("videoId"):
            msg = "Track is missing videoId"
            raise InvalidDataError(msg)
        track_id = str(track_obj["videoId"])
        name, version = parse_title_and_version(track_obj["title"])
        track = Track(
            item_id=track_id,
            provider=self.instance_id,
            name=name,
            version=version,
            provider_mappings={
                ProviderMapping(
                    item_id=track_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=track_obj.get("isAvailable", True),
                    url=f"{YTM_DOMAIN}/watch?v={track_id}",
                    audio_format=AudioFormat(
                        content_type=ContentType.M4A,
                    ),
                    # only uploads carry an entityId; they exist on this account only
                    is_unique="entityId" in track_obj or None,
                )
            },
            favorite=_favorite_from_like_status(track_obj),
            # Disc info is not available in YTM, assume a single disc
            disc_number=1,
            # Track number is "sometimes" available in the track object, otherwise approach
            # by counting album tracks when fetching full album details
            track_number=track_obj.get("trackNumber") or track_number or 0,
        )

        if track_obj.get("artists"):
            track.artists = UniqueList(
                self._get_artist_item_mapping(artist)
                for artist in track_obj["artists"]
                if _artist_is_resolvable(artist)
            )
        # guard that track has valid artists
        if not track.artists:
            msg = "Track is missing artists"
            raise InvalidDataError(msg)
        if track_obj.get("thumbnails"):
            track.metadata.images = self._parse_thumbnails(track_obj["thumbnails"])
        if (
            track_obj.get("album")
            and isinstance(track_obj.get("album"), dict)
            and track_obj["album"].get("id")
        ):
            album = track_obj["album"]
            track.album = self._get_item_mapping(MediaType.ALBUM, album["id"], album["name"])
        if "isExplicit" in track_obj:
            track.metadata.explicit = track_obj["isExplicit"]
        if "duration" in track_obj and str(track_obj["duration"]).isdigit():
            track.duration = int(track_obj["duration"])
        elif "duration_seconds" in track_obj and str(track_obj["duration_seconds"]).isdigit():
            track.duration = int(track_obj["duration_seconds"])
        return track

    def _parse_podcast(self, podcast_obj: dict[str, Any]) -> Podcast:
        """Parse a YTM Podcast into a MA Podcast."""
        podcast = Podcast(
            item_id=podcast_obj["podcastId"],
            name=podcast_obj["title"],
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=podcast_obj["podcastId"],
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )
        if description := podcast_obj.get("description"):
            podcast.metadata.description = description
        if author := podcast_obj.get("author") or podcast_obj.get("channel"):
            podcast.publisher = author["name"]
        if thumbnails := podcast_obj.get("thumbnails"):
            podcast.metadata.images = self._parse_thumbnails(thumbnails)
        podcast.metadata.genres = {DEFAULT_AUDIOBOOK_PODCAST_GENRE}
        return podcast

    def _parse_browse_podcast(self, item_obj: dict[str, Any]) -> Podcast | None:
        """Parse a podcast from a browse or search item."""
        browse_id: str = item_obj.get("browseId") or ""
        if not browse_id.startswith("MPSP"):
            return None
        podcast_obj = dict(item_obj)
        # Match the unprefixed IDs used by library podcasts.
        podcast_obj["podcastId"] = item_obj.get("podcastId") or browse_id.removeprefix("MPSP")
        return self._parse_podcast(podcast_obj)

    def _parse_podcast_episode(
        self, episode_obj: dict[str, Any], podcast: Podcast
    ) -> PodcastEpisode:
        """Parse a raw episode into a PodcastEpisode."""
        episode_id = episode_obj.get("videoId")
        if not episode_id:
            msg = "Podcast episode is missing videoId"
            raise InvalidDataError(msg)
        item_id = f"{podcast.item_id}{PODCAST_EPISODE_SPLITTER}{episode_id}"
        episode = PodcastEpisode(
            item_id=item_id,
            provider=self.instance_id,
            name=episode_obj.get("title", ""),
            position=0,
            podcast=podcast,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.M4A,
                    ),
                    url=f"{YTM_DOMAIN}/watch?v={episode_id}",
                )
            },
        )
        if duration := episode_obj.get("duration"):
            duration_sec = parse_str_duration(duration)
            episode.duration = int(duration_sec)
        if description := episode_obj.get("description"):
            # the single episode endpoint returns a Description object instead of a string
            episode.metadata.description = (
                description.text if isinstance(description, Description) else description
            )
        if thumbnails := episode_obj.get("thumbnails"):
            episode.metadata.images = self._parse_thumbnails(thumbnails)
        if release_date := episode_obj.get("date"):
            with suppress(ValueError):
                episode.metadata.release_date = datetime.fromisoformat(release_date)
        return episode

    async def _get_stream_format(
        self, item_id: str, *, require_login: bool = False
    ) -> dict[str, Any]:
        """Figure out the stream URL to use and return the highest quality."""
        youtube_args: dict[str, list[str]] = {
            "skip": ["translated_subs", "dash"],
            "player_client": ["web_music"],
        }
        # Login checks and brand accounts need the webpage that fast skips.
        # Fast keeps the client config, without it yt-dlp gets web_music formats without a URL.
        # Premium web_music formats stream without a GVS PO token; missing_pot keeps them.
        if (
            self.config.get_value(CONF_STREAM_PROFILE) == STREAM_PROFILE_FAST
            and not require_login
            and self._yt_user is None
        ):
            youtube_args |= {
                "player_skip": ["webpage", "initial_data"],
                "fetch_pot": ["never"],
                "formats": ["missing_pot"],
            }

        def _extract_best_stream_url_format() -> tuple[dict[str, Any], dict[str, str]]:
            if self._yt_dlp_module is None:
                self._yt_dlp_module = importlib.import_module("yt_dlp")
            yt_dlp = self._yt_dlp_module
            url = f"{YTM_DOMAIN}/watch?v={item_id}"
            ydl_opts = {
                "quiet": self.logger.level > logging.DEBUG,
                "verbose": self.logger.level == VERBOSE_LOG_LEVEL,
                "cookiefile": StringIO(self._netscape_cookie),
                # This enforces a player client and skips unnecessary scraping to increase speed
                "extractor_args": {
                    "youtubepot-bgutilhttp": {
                        "base_url": [self._po_token_server_url],
                    },
                    "youtube": youtube_args,
                },
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                had_login = _has_login_cookie(ydl.cookiejar)
                sent = {cookie.name: cookie.value for cookie in ydl.cookiejar}
                try:
                    info = ydl.extract_info(url, download=False)
                except yt_dlp.utils.DownloadError as err:
                    raise UnplayableMediaError(err) from err
                # YouTube clears LOGIN_INFO when it invalidates the session, which is how
                # yt-dlp detects rotated cookies
                if require_login and had_login and not _has_login_cookie(ydl.cookiejar):
                    raise LoginFailed(
                        "Your YouTube Music cookies have expired. "
                        "Please reconfigure this provider with fresh cookies, "
                        "and close the browser window you exported them from right away.",
                        translation_key="cookies_expired",
                        translation_owner=self.translation_owner,
                    )
                format_selector = ydl.build_format_selector("m4a/bestaudio")
                stream_format: dict[str, Any] | None = next(
                    format_selector({"formats": info["formats"]}), None
                )
                if not stream_format:
                    raise UnplayableMediaError("No stream formats found")
                changed: dict[str, str] = {}
                if _has_login_cookie(ydl.cookiejar):
                    # only what YouTube changed, so cookies another stream stored aren't undone
                    changed = {
                        cookie.name: cookie.value
                        for cookie in ydl.cookiejar
                        if cookie.domain.endswith("youtube.com")
                        and sent.get(cookie.name) != cookie.value
                    }
                return stream_format, changed

        stream_format, changed = await asyncio.to_thread(_extract_best_stream_url_format)
        self._store_cookies(changed)
        return stream_format

    async def _start_episode_playback(self, video_id: str, position: int) -> EpisodePlayback:
        """Start tracking a playback of a podcast episode and announce it to YouTube."""
        cpn = "".join(secrets.choice(CPN_ALPHABET) for _ in range(16))
        playback = EpisodePlayback(cpn=cpn, position=position)
        self._episode_playbacks[video_id] = playback
        playback.watchtime_url = await self._announce_episode_playback(video_id, cpn, position)
        playback.announced = True
        return playback

    async def _announce_episode_playback(
        self, video_id: str, cpn: str, position: int
    ) -> str | None:
        """Announce a new playback of a podcast episode to YouTube and return its report address."""
        tracking = await get_playback_tracking(video_id, headers=self._headers, user=self._yt_user)
        playback_url = (tracking or {}).get("videostatsPlaybackUrl", {}).get("baseUrl")
        watchtime_url = (tracking or {}).get("videostatsWatchtimeUrl", {}).get("baseUrl")
        if not playback_url or not watchtime_url:
            self.logger.debug("YouTube offers no playback reporting for episode %s", video_id)
            return None
        await self._send_playback_report(
            playback_url, {"cpn": cpn, "docid": video_id, "cmt": str(position)}
        )
        return str(watchtime_url)

    async def _report_episode_position(self, playback: EpisodePlayback, position: int) -> None:
        """Report the segment played since the last report of an episode playback to YouTube."""
        # a backward seek leaves nothing played since the last report
        start = min(playback.position, position)
        playback.position = position
        await self._send_playback_report(
            str(playback.watchtime_url),
            {"cpn": playback.cpn, "cmt": str(position), "st": str(start), "et": str(position)},
        )

    async def _send_playback_report(self, url: str, params: dict[str, str]) -> None:
        """Send a playback report to one of the tracking addresses YouTube handed out."""
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        # YouTube checks the values it put in the address, so only missing ones are added
        for key, value in {"ver": "2", **params}.items():
            query.setdefault(key, [value])
        try:
            async with self.mass.http_session.get(
                parsed._replace(query=urlencode(query, doseq=True)).geturl(),
                headers=self._headers,
                cookies=self._cookies,
            ) as response:
                response.raise_for_status()
        except ClientError as err:
            self.logger.debug("YouTube did not take a playback report: %s", err)

    def _get_item_mapping(self, media_type: MediaType, key: str, name: str) -> ItemMapping:
        return ItemMapping(
            media_type=media_type,
            item_id=key,
            provider=self.instance_id,
            name=name,
        )

    def _get_artist_item_mapping(self, artist_obj: dict[str, Any]) -> ItemMapping:
        artist_id = artist_obj.get("id") or artist_obj.get("channelId")
        if not artist_id and artist_obj["name"] == "Various Artists":
            artist_id = VARIOUS_ARTISTS_YTM_ID
        # callers only pass artists with a valid id
        return self._get_item_mapping(
            MediaType.ARTIST, cast("str", artist_id), artist_obj.get("name", "")
        )

    async def _verify_po_token_url(self) -> bool:
        """Ping the PO Token server and verify the response."""
        url = f"{self._po_token_server_url}/ping"
        try:
            async with self.mass.http_session.get(url) as response:
                response.raise_for_status()
                self.logger.debug("PO Token server responded with %s", response.status)
                return response.status == 200
        except (ClientError, TimeoutError) as err:
            self.logger.debug("PO Token server ping failed: %s", err)
            return False

    def _store_cookies(self, updates: dict[str, str]) -> None:
        """
        Merge cookies YouTube changed during playback into the stored cookie.

        :param updates: Cookie names and values YouTube returned.
        """
        if not updates or self.unloading:
            return
        if self.get_setup_value(CONF_COOKIE) != self._cookie:
            # the user saved a new cookie while this (old) instance was still streaming
            return
        current = dict(
            part.strip().partition("=")[::2] for part in self._cookie.split(";") if "=" in part
        )
        merged = current | updates
        if merged == current:
            return
        self._cookie = "; ".join(f"{name}={value}" for name, value in merged.items())
        self._netscape_cookie = convert_to_netscape(self._cookie, YTM_COOKIE_DOMAIN)
        self._initialize_headers()
        self._update_setup_data(CONF_COOKIE, self._cookie)

    async def _user_has_ytm_premium(self) -> bool:
        """Check if the user has Youtube Music Premium."""
        stream_format = await self._get_stream_format(
            YTM_PREMIUM_CHECK_TRACK_ID, require_login=True
        )
        # Only premium users can stream the HQ stream of this song
        format_id: str = stream_format["format_id"]
        return format_id == "141"

    def _parse_thumbnails(self, thumbnails_obj: list[dict[str, Any]]) -> UniqueList[MediaItemImage]:
        """Parse and YTM thumbnails to MediaItemImage."""
        result: UniqueList[MediaItemImage] = UniqueList()
        processed_images = set()
        for img in sorted(thumbnails_obj, key=lambda w: w.get("width", 0), reverse=True):
            url: str = img["url"]
            url_base = url.split("=w", maxsplit=1)[0]
            width: int = img.get("width") or 0
            height: int = img.get("height") or 0
            if not width or not height:
                continue
            image_ratio: float = width / height
            image_type = (
                ImageType.LANDSCAPE
                if "maxresdefault" in url or image_ratio > 2.0
                else ImageType.THUMB
            )
            if "=w" not in url and width < 400:
                continue
            # if the size is in the url, we can actually request a higher thumb
            if "=w" in url and width < 600:
                url = f"{url_base}=w600-h600-p"
                image_type = ImageType.THUMB
            if (url_base, image_type) in processed_images:
                continue
            processed_images.add((url_base, image_type))
            result.append(
                MediaItemImage(
                    type=image_type,
                    path=url,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            )
        return result

    async def _install_packages(self) -> None:
        """Install frequently changing packages dynamically."""
        # NOTE: Google breaks things quite often which requires us to update
        # some packages very frequently. Installing them dynamically prevents
        # us from having to update MA to ensure this provider works.
        for package_name in PACKAGES_TO_INSTALL:
            try:
                await install_package(package_name, upgrade=True)
            except RuntimeError as err:
                # e.g. PyPI unreachable, an already installed version is still usable
                if await get_package_version(package_name.split("[", 1)[0]) is None:
                    raise
                self.logger.warning(
                    "Failed to upgrade %s, using the installed version: %s", package_name, err
                )
        # verify if the yt_dlp package is usable
        try:
            await import_module_in_thread("yt_dlp")
        except ImportError:
            raise SetupFailedError("Package yt_dlp failed to install")
        await self._warn_if_ytdlp_outdated_in_process()

    async def _warn_if_ytdlp_outdated_in_process(self) -> None:
        """Warn when the yt_dlp loaded in this process is older than the installed package."""
        loaded = sys.modules.get("yt_dlp.version")
        installed = await get_package_version("yt-dlp")
        if loaded is None or installed is None:
            return
        # yt_dlp reports zero padded dates (2026.06.09), package metadata doesn't (2026.6.9)
        if _version_parts(loaded.__version__) != _version_parts(installed):
            self.logger.warning(
                "yt-dlp was updated from %s to %s, restart the server to use the new version",
                loaded.__version__,
                installed,
            )

    @use_cache(3600)  # Cache for 1 hour
    async def _get_artist_obj(self, prov_artist_id: str, language: str) -> dict[str, Any]:
        """
        Return the raw artist, cached so the calls of one artist page share a single fetch.

        :param prov_artist_id: The provider id of the artist.
        :param language: Language of the response, "en" to read the albums, singles or related
            artists sections, which ytmusicapi finds by their translated title.
        """
        return await get_artist(
            prov_artist_id=prov_artist_id,
            headers=self._headers,
            language=language,
            user=self._yt_user,
        )

    @use_cache(3600)  # Cache for 1 hour
    async def _get_album_obj(self, prov_album_id: str) -> dict[str, Any]:
        """
        Return the raw album, cached so the calls of one album page share a single fetch.

        :param prov_album_id: The provider id of the album.
        """
        return await get_album(
            headers=self._headers,
            prov_album_id=prov_album_id,
            language=self.language,
            user=self._yt_user,
        )

    # kept short, so a new episode still shows up as soon as the episode listing refreshes
    @use_cache(60)
    async def _get_podcast_obj(self, prov_podcast_id: str) -> dict[str, Any]:
        """
        Return the raw podcast, cached so the calls of one podcast page share a single fetch.

        :param prov_podcast_id: The provider id of the podcast.
        """
        return await get_podcast(prov_podcast_id, headers=self._headers)

    async def _get_playlist_entries(self, prov_playlist_id: str) -> list[dict[str, Any]]:
        """Return the raw entries of a playlist in listing order."""
        # Grab the full playlist by default
        limit = None
        if (
            prov_playlist_id in YT_PERSONAL_PLAYLISTS
            and prov_playlist_id != YT_LIKED_SONGS_PLAYLIST_ID
        ):
            # Personal playlists are dynamic and can result in endless tracks
            # limit to avoid memory issues
            limit = DYNAMIC_PLAYLIST_TRACK_LIMIT
        playlist_obj = await get_playlist(
            prov_playlist_id=prov_playlist_id,
            headers=self._headers,
            limit=limit,
            user=self._yt_user,
        )
        entries: list[dict[str, Any]] = playlist_obj.get("tracks", [])
        return entries


def _favorite_from_like_status(item: dict[str, Any]) -> bool | None:
    """Translate the like status YouTube Music reports on an item to a favorite state."""
    match item.get("likeStatus"):
        case "LIKE":
            return True
        case "DISLIKE":
            return False
    return None


def _has_login_cookie(cookiejar: Iterable[Any]) -> bool:
    """Return whether the cookie jar holds the YouTube LOGIN_INFO session cookie."""
    return any(cookie.name == "LOGIN_INFO" for cookie in cookiejar)


@lru_cache
def _album_type_labels(language: str) -> dict[str, AlbumType]:
    """
    Return the (casefolded) album type labels YouTube Music uses for the given language.

    :param language: The YouTube Music language code.
    """
    translation = gettext.translation(
        "base",
        localedir=Path(ytmusicapi.__file__).parent / "locales",
        languages=[language],
        fallback=True,
    )
    labels = {"album": AlbumType.ALBUM, "ep": AlbumType.EP, "single": AlbumType.SINGLE}
    translated = {label: translation.gettext(label).casefold() for label in labels}
    # a label shared by several types (e.g. Spanish) can't tell them apart, so it stays unknown
    counts = Counter(translated.values())
    return labels | {text: labels[label] for label, text in translated.items() if counts[text] == 1}


async def _no_results() -> list[dict[str, Any]]:
    """Stand in for a search that is not needed."""
    return []


def _version_parts(version: str) -> list[int]:
    """Return the numeric parts of a yt-dlp version."""
    return [int(part) for part in version.split(".")]
