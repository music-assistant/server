"""
Helper module for parsing the Youtube Music API.

This helpers file is an async wrapper around the excellent ytmusicapi package.
While the ytmusicapi package does an excellent job at parsing the Youtube Music results,
it is unfortunately not async, which is required for Music Assistant to run smoothly.
This also nicely separates the parsing logic from the Youtube Music provider logic.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError, Future
from contextvars import ContextVar
from functools import cache
from http.cookies import SimpleCookie
from time import time
from typing import Any, Literal

import requests
import ytmusicapi
from music_assistant_models.errors import LoginFailed, MediaNotFoundError, RateLimited
from ytmusicapi import LikeStatus
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError
from ytmusicapi.models.content.enums import PlaylistSortOrder

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.helpers.throttle_retry import ThrottlerManager, throttle_with_retries
from music_assistant.models.music_provider import ARTIST_ALBUMS_LIMIT
from music_assistant.providers.ytmusic.constants import (
    UPLOAD_ALBUM_ID_PREFIX,
    UPLOAD_ARTIST_ID_PREFIX,
    YTMRecommendationIcons,
)

# subset of ytmusicapi's accepted search filters that we use
YTMSearchFilter = Literal["artists", "albums", "songs", "videos", "playlists", "podcasts"]


async def get_artist(
    prov_artist_id: str, headers: dict[str, str], language: str = "en", user: str | None = None
) -> dict[str, Any]:
    """Async wrapper around the ytmusicapi get_artist function, also resolving upload artists."""

    def _get_artist() -> dict[str, Any]:
        if prov_artist_id.startswith(UPLOAD_ARTIST_ID_PREFIX):
            return _get_upload_artist(prov_artist_id, headers, language, user)
        ytm = _client(auth=headers, language=language)
        try:
            artist = ytm.get_artist(channelId=prov_artist_id)
            # ChannelId can sometimes be different and original ID is not part of the response
            artist["channelId"] = prov_artist_id
        except KeyError as err:
            _raise_if_signed_out(err)
            try:
                channel_user = ytm.get_user(channelId=prov_artist_id)
                artist = {"channelId": prov_artist_id, "name": channel_user["name"]}
            except KeyError as err:
                _raise_if_signed_out(err)
                artist = {"channelId": prov_artist_id, "name": "Unknown"}
        return artist

    return await _run_ytmusic(_get_artist)


async def get_artist_albums(
    channel_id: str,
    params: str,
    headers: dict[str, str],
    language: str = "en",
    user: str | None = None,
) -> list[dict[str, Any]]:
    """
    Async wrapper around the ytmusicapi get_artist_albums function.

    :param channel_id: The browseId of an artist section (albums/singles/shows).
    :param params: The params value from that same section, paired with channel_id.
    :param headers: Auth headers for the YTMusic client.
    :param language: Response language.
    :param user: Optional YTMusic brand-account user id.
    """

    def _get_artist_albums() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        return ytm.get_artist_albums(channelId=channel_id, params=params, limit=ARTIST_ALBUMS_LIMIT)

    return await _run_ytmusic(_get_artist_albums)


async def get_album(
    headers: dict[str, str], prov_album_id: str, language: str = "en", user: str | None = None
) -> dict[str, Any]:
    """Async wrapper around the ytmusicapi get_album function."""

    def _get_album() -> dict[str, Any]:
        if prov_album_id.startswith(UPLOAD_ALBUM_ID_PREFIX):
            ytm = _client(auth=headers, language=language, user=user)
            album = ytm.get_library_upload_album(browseId=prov_album_id)

            # sigma67/ytmusicapi#1022 - uploaded album audioPlaylistId currently not resolvable
            album.pop("audioPlaylistId", None)
        else:
            ytm = _client(auth=headers, language=language, user=user)
            album = ytm.get_album(browseId=prov_album_id)

        playlist_id = album.get("audioPlaylistId")
        if playlist_id:
            # Track id's from album tracks do not match with actual album tracks. E.g. a track
            # points to the videoId of the original version, while we want the album version
            try:
                album_playlist = ytm.get_playlist(playlistId=playlist_id, limit=None)
            except YTMusicError:
                return album

            # Do some basic checks
            if len(album_playlist.get("tracks", [])) != len(album.get("tracks", [])):
                return album
            # Move the correct track info to the album tracks
            playlist_tracks_by_title = {t.get("title"): t for t in album_playlist.get("tracks", [])}
            for album_track in album.get("tracks", []):
                if playlist_track := playlist_tracks_by_title.get(album_track.get("title")):
                    album_track["videoId"] = playlist_track["videoId"]
                    album_track["isAvailable"] = playlist_track.get("isAvailable", True)
                    album_track["likeStatus"] = playlist_track.get("likeStatus", "INDIFFERENT")
        return album

    return await _run_ytmusic(_get_album)


async def get_playlist(
    prov_playlist_id: str,
    headers: dict[str, str],
    language: str = "en",
    user: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Async wrapper around the ytmusicapi get_playlist function."""

    def _get_playlist() -> dict[str, Any]:
        ytm = _client(auth=headers, language=language, user=user)
        playlist = ytm.get_playlist(playlistId=prov_playlist_id, limit=limit)
        playlist["checksum"] = get_playlist_checksum(playlist)
        # Fix missing playlist id in some edge cases
        playlist["id"] = prov_playlist_id if not playlist.get("id") else playlist["id"]
        return playlist

    return await _run_ytmusic(_get_playlist)


async def get_track(
    prov_track_id: str, headers: dict[str, str], language: str = "en", user: str | None = None
) -> dict[str, Any] | None:
    """Async wrapper around the ytmusicapi get_playlist function."""

    def _get_song() -> dict[str, Any] | None:
        ytm = _client(auth=headers, language=language, user=user)
        track_obj = ytm.get_song(videoId=prov_track_id)
        track: dict[str, Any] = {}
        if "videoDetails" not in track_obj:
            # video that no longer exists
            return None
        track["videoId"] = track_obj["videoDetails"]["videoId"]
        track["title"] = track_obj["videoDetails"]["title"]
        track["artists"] = [
            {
                "channelId": track_obj["videoDetails"]["channelId"],
                "name": track_obj["videoDetails"]["author"],
            }
        ]
        track["duration"] = track_obj["videoDetails"]["lengthSeconds"]
        track["thumbnails"] = track_obj["microformat"]["microformatDataRenderer"]["thumbnail"][
            "thumbnails"
        ]
        if track_thumbs := track_obj["videoDetails"].get("thumbnail", {}).get("thumbnails"):
            track["thumbnails"] = track.get("thumbnails", []) + track_thumbs
        track["isAvailable"] = track_obj["playabilityStatus"]["status"] == "OK"
        return track

    return await _run_ytmusic(_get_song)


async def get_podcast(
    prov_podcast_id: str, headers: dict[str, str], language: str = "en"
) -> dict[str, Any]:
    """Async wrapper around the get_podcast function."""

    def _get_podcast() -> dict[str, Any]:
        ytm = _client(auth=headers, language=language)
        try:
            podcast_obj = ytm.get_podcast(playlistId=prov_podcast_id)
        except YTMusicServerError as err:
            _raise_if_rejected_id(err, f"Podcast {prov_podcast_id} not found on YouTube Music")
            raise
        if "podcastId" not in podcast_obj:
            podcast_obj["podcastId"] = prov_podcast_id
        return podcast_obj

    return await _run_ytmusic(_get_podcast)


async def get_podcast_episode(
    prov_episode_id: str, headers: dict[str, str], language: str = "en", user: str | None = None
) -> dict[str, Any]:
    """Async wrapper around the podcast episode function."""

    def _get_podcast_episode() -> dict[str, Any]:
        ytm = _client(auth=headers, language=language, user=user)
        episode = ytm.get_episode(videoId=prov_episode_id)
        if "videoId" not in episode:
            episode["videoId"] = prov_episode_id
        return episode

    return await _run_ytmusic(_get_podcast_episode)


async def get_playback_tracking(
    video_id: str, headers: dict[str, str], language: str = "en", user: str | None = None
) -> dict[str, Any] | None:
    """Async wrapper around the ytmusicapi get_song function, returning its playback tracking."""

    def _get_playback_tracking() -> dict[str, Any] | None:
        ytm = _client(auth=headers, language=language, user=user)
        tracking: dict[str, Any] | None = ytm.get_song(videoId=video_id).get("playbackTracking")
        return tracking

    return await _run_ytmusic(_get_playback_tracking)


async def get_episode_start_seconds(
    video_id: str, headers: dict[str, str], language: str = "en", user: str | None = None
) -> int:
    """Return the second YouTube resumes the given episode from, 0 if it has no resume point."""

    def _get_episode_start_seconds() -> int:
        ytm = _client(auth=headers, language=language, user=user)
        # get_song drops this part of the player response, so the request is made directly
        response = ytm._send_request(
            "player",
            {
                "video_id": video_id,
                "playbackContext": {
                    "contentPlaybackContext": {"signatureTimestamp": int(time() // 86400) - 1}
                },
            },
        )
        start_config = response.get("playerConfig", {}).get("playbackStartConfig", {})
        return int(start_config.get("startSeconds") or 0)

    return await _run_ytmusic(_get_episode_start_seconds)


async def get_library_artists(
    headers: dict[str, str], language: str = "en", user: str | None = None
) -> list[dict[str, Any]]:
    """Return the user's subscribed artists and the artists of their uploads."""

    def _get_library_artists() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        artists = ytm.get_library_subscriptions(limit=9999)
        artists += ytm.get_library_upload_artists(limit=None)
        # Sync properties with uniformal artist object
        for artist in artists:
            artist["id"] = artist["browseId"]
            artist["name"] = artist["artist"]
            del artist["browseId"]
            del artist["artist"]
        return artists

    return await _run_ytmusic(_get_library_artists)


async def get_library_albums(
    headers: dict[str, str], language: str = "en", user: str | None = None
) -> list[dict[str, Any]]:
    """Return the user's library albums and their upload albums."""

    def _get_library_albums() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        albums = ytm.get_library_albums(limit=9999)
        return albums + ytm.get_library_upload_albums(limit=None)

    return await _run_ytmusic(_get_library_albums)


async def get_library_playlists(
    headers: dict[str, str], language: str = "en", user: str | None = None
) -> list[dict[str, Any]]:
    """Async wrapper around the ytmusicapi get_library_playlists function."""

    def _get_library_playlists() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        playlists = ytm.get_library_playlists(limit=9999)
        # Sync properties with uniformal playlist object
        for playlist in playlists:
            playlist["id"] = playlist["playlistId"]
            del playlist["playlistId"]
            playlist["checksum"] = get_playlist_checksum(playlist)
        return playlists

    return await _run_ytmusic(_get_library_playlists)


async def get_library_tracks(
    headers: dict[str, str], language: str = "en", user: str | None = None
) -> list[dict[str, Any]]:
    """Return the user's library songs and their uploaded songs."""

    def _get_library_tracks() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        tracks = ytm.get_library_songs(limit=9999)
        return tracks + ytm.get_library_upload_songs(limit=None)

    return await _run_ytmusic(_get_library_tracks)


async def get_library_podcasts(
    headers: dict[str, str], language: str = "en", user: str | None = None
) -> list[dict[str, Any]]:
    """Async wrapper around the ytmusic api get_library_podcasts function."""

    def _get_library_podcasts() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        return ytm.get_library_podcasts(limit=9999)

    return await _run_ytmusic(_get_library_podcasts)


async def library_add_remove_artist(
    headers: dict[str, str], prov_artist_id: str, add: bool = True, user: str | None = None
) -> bool:
    """Add or remove an artist to the user's library."""

    def _library_add_remove_artist() -> bool:
        ytm = _client(auth=headers, user=user)
        if add:
            return "actions" in ytm.subscribe_artists(channelIds=[prov_artist_id])
        return "actions" in ytm.unsubscribe_artists(channelIds=[prov_artist_id])

    return await _run_ytmusic(_library_add_remove_artist)


async def library_add_remove_album(
    headers: dict[str, str], prov_item_id: str, add: bool = True, user: str | None = None
) -> dict[str, Any]:
    """Add or remove an album or playlist to the user's library."""
    album = await get_album(headers=headers, prov_album_id=prov_item_id, user=user)

    def _library_add_remove_album() -> dict[str, Any]:
        ytm = _client(auth=headers, user=user)
        playlist_id = album["audioPlaylistId"]
        if add:
            return ytm.rate_playlist(playlist_id, LikeStatus.LIKE)
        return ytm.rate_playlist(playlist_id, LikeStatus.INDIFFERENT)

    return await _run_ytmusic(_library_add_remove_album)


async def library_add_remove_playlist(
    headers: dict[str, str], prov_item_id: str, add: bool = True, user: str | None = None
) -> bool:
    """Add or remove an album or playlist to the user's library."""

    def _library_add_remove_playlist() -> bool:
        ytm = _client(auth=headers, user=user)
        if add:
            return "actions" in ytm.rate_playlist(prov_item_id, LikeStatus.LIKE)
        return "actions" in ytm.rate_playlist(prov_item_id, LikeStatus.INDIFFERENT)

    return await _run_ytmusic(_library_add_remove_playlist)


async def add_remove_playlist_tracks(
    headers: dict[str, str],
    prov_playlist_id: str,
    prov_track_ids: list[Any],
    add: bool,
    user: str | None = None,
) -> str | dict[str, Any]:
    """Async wrapper around adding/removing tracks to a playlist."""

    def _add_playlist_tracks() -> str | dict[str, Any]:
        ytm = _client(auth=headers, user=user)
        if add:
            # duplicates=True: YT Music silently drops repeated video IDs otherwise,
            # which would desync migrated/added playlists from their source order
            return ytm.add_playlist_items(
                playlistId=prov_playlist_id,
                videoIds=prov_track_ids,
                duplicates=True,
            )
        return ytm.remove_playlist_items(playlistId=prov_playlist_id, videos=prov_track_ids)

    return await _run_ytmusic(_add_playlist_tracks)


async def move_playlist_entries(
    headers: dict[str, str],
    prov_playlist_id: str,
    set_video_ids: list[str],
    successor: str | None,
    user: str | None = None,
) -> None:
    """
    Async wrapper around moving entries of a playlist.

    :param set_video_ids: The setVideoIds of the entries to move, in the order they end up in.
    :param successor: The setVideoId of the entry they are placed in front of, None for the end.
    """

    def _move_playlist_entries() -> None:
        ytm = _client(auth=headers, user=user)
        # YouTube drops moves on a playlist sorted by date, and only honours the manual
        # order when it is set in a call of its own
        ytm.edit_playlist(prov_playlist_id, sortOrder=PlaylistSortOrder.MANUAL)
        move = {"action": "ACTION_MOVE_VIDEO_BEFORE"}
        if successor is not None:
            move["movedSetVideoIdSuccessor"] = successor
        # edit_playlist takes one move per call, so the request is made directly to send all
        ytm._send_request(
            "browse/edit_playlist",
            {
                "playlistId": prov_playlist_id,
                "actions": [{**move, "setVideoId": set_video_id} for set_video_id in set_video_ids],
            },
        )

    await _run_ytmusic(_move_playlist_entries)


async def rate_track(
    headers: dict[str, str], prov_track_id: str, rating: LikeStatus, user: str | None = None
) -> None:
    """Async wrapper around the ytmusicapi rate_song function."""

    def _rate_track() -> None:
        ytm = _client(auth=headers, user=user)
        ytm.rate_song(videoId=prov_track_id, rating=rating)

    await _run_ytmusic(_rate_track)


async def get_song_radio_tracks(
    headers: dict[str, str], prov_item_id: str, limit: int = 25, user: str | None = None
) -> dict[str, Any]:
    """Async wrapper around the ytmusicapi radio function."""

    def _get_song_radio_tracks() -> dict[str, Any]:
        ytm = _client(auth=headers, user=user)
        playlist_id = f"RDAMVM{prov_item_id}"
        result = ytm.get_watch_playlist(
            videoId=prov_item_id, playlistId=playlist_id, limit=limit, radio=True
        )
        # Replace inconsistensies for easier parsing
        tracks = result.get("tracks")
        if isinstance(tracks, list):
            for track in tracks:
                if track.get("thumbnail"):
                    track["thumbnails"] = track["thumbnail"]
                    del track["thumbnail"]
                if track.get("length"):
                    track["duration"] = get_sec(track["length"])
        return result

    return await _run_ytmusic(_get_song_radio_tracks)


async def search(
    query: str,
    ytm_filter: YTMSearchFilter | None = None,
    limit: int = 20,
    headers: dict[str, str] | None = None,
    user: str | None = None,
    scope: Literal["uploads"] | None = None,
) -> list[dict[str, Any]]:
    """
    Async wrapper around the ytmusicapi search function.

    :param query: Search query.
    :param ytm_filter: Restrict the search to one result type.
    :param limit: Maximum number of results.
    :param headers: Account headers to search with, None to search signed out.
    :param user: Brand account id to search as.
    :param scope: "uploads" to search the account's own uploads, needs headers and no filter.
    """

    def _search() -> list[dict[str, Any]]:
        # Always search in English: ytmusicapi (1.12.3) matches the result shelf title,
        # which YouTube returns translated, against the English filter name, so a filtered
        # search silently returns nothing in most other languages. Revisit once ytmusicapi
        # compares against the translated title.
        # Unauthenticated by default: an account search lands in the user's YouTube search history.
        ytm = _client(auth=headers, language="en", user=user) if headers else _search_client()
        results = ytm.search(query=query, filter=ytm_filter, scope=scope, limit=limit)
        # Sync result properties with uniformal objects
        for result in results:
            if result["resultType"] == "artist":
                if "artists" in result and len(result["artists"]) > 0:
                    result["id"] = result["artists"][0]["id"]
                    result["name"] = result["artists"][0]["name"]
                    del result["artists"]
                else:
                    result["id"] = result.pop("browseId")
                    # an upload artist carries its name as the title
                    result["name"] = result.pop("artist", None) or result["title"]
            elif result["resultType"] == "playlist":
                if "playlistId" in result:
                    result["id"] = result["playlistId"]
                    del result["playlistId"]
                elif "browseId" in result:
                    result["id"] = result["browseId"]
                    del result["browseId"]
        return results[:limit]

    return await _run_ytmusic(_search)


async def get_visitor_id() -> str:
    """Fetch a visitor id to send as the X-Goog-Visitor-Id header, empty if YouTube has none."""

    def _get_visitor_id() -> str:
        return str(_client().base_headers.get("X-Goog-Visitor-Id") or "")

    return await _run_ytmusic(_get_visitor_id)


def get_playlist_checksum(playlist_obj: dict[str, Any]) -> str:
    """Try to calculate a checksum so we can detect changes in a playlist."""
    for key in ("duration_seconds", "trackCount", "count"):
        if key in playlist_obj:
            return str(playlist_obj[key])
    return str(int(time()))


def is_brand_account(username: str) -> bool:
    """Check if the provided username is a brand-account."""
    return len(username) == 21 and username.isdigit()


def get_sec(time_str: str) -> int:
    """Get seconds from time."""
    parts = time_str.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    return 0


def convert_to_netscape(raw_cookie_str: str, domain: str) -> str:
    """Convert a raw cookie into Netscape format, so yt-dl can use it."""
    domain = domain.replace("https://", "")
    cookie = SimpleCookie()
    cookie.load(rawdata=raw_cookie_str)
    netscape_cookie = "# Netscape HTTP Cookie File\n"
    for morsel in cookie.values():
        netscape_cookie += f"{domain}\tTRUE\t/\tTRUE\t0\t{morsel.key}\t{morsel.value}\n"
    return netscape_cookie


async def get_home(
    headers: dict[str, str], language: str = "en", user: str | None = None, limit: int = 3
) -> list[dict[str, Any]]:
    """Get the recommendations from the home page."""

    def _get_home() -> list[dict[str, Any]]:
        ytm = _client(auth=headers, language=language, user=user)
        return ytm.get_home(limit=limit)

    return await _run_ytmusic(_get_home)


def determine_recommendation_icon(name: str) -> str:
    """Determine the icon for a recommendation based on its name."""
    query = name.lower()

    if "listen again" in query:
        return YTMRecommendationIcons.LISTEN_AGAIN
    if "continue" in query:
        return YTMRecommendationIcons.CONTINUE_WATCHING
    if "your mix" in query:
        return YTMRecommendationIcons.YOUR_MIX
    if "new" in query:
        return YTMRecommendationIcons.NEW_RELEASES
    if "recommended" in query:
        return YTMRecommendationIcons.RECOMMENDED
    return YTMRecommendationIcons.DEFAULT


class _YTMusicGate:
    """Throttle shared by the ytmusicapi calls of all provider instances."""

    logger = logging.getLogger(f"{MASS_LOGGER_NAME}.ytmusic")
    # all instances share the server's IP, and YouTube is quick to flag bursts as a bot;
    # a cold Endless Mix start resolves 100+ similar tracks, so it needs this headroom
    throttler = ThrottlerManager(rate_limit=10, period=1, retry_attempts=3)

    @throttle_with_retries
    async def run_ytmusicapi(self, func: Callable[[], Any]) -> Any:
        """Run a blocking ytmusicapi call in a thread, each of its requests taking a slot."""
        pacer = _RequestPacer(self, asyncio.get_running_loop())
        # the worker thread runs in a copy of this context, so its requests find the pacer
        token = _REQUEST_PACER.set(pacer)
        try:
            return await asyncio.to_thread(func)
        except YTMusicServerError as err:
            # ytmusicapi only exposes the HTTP status through the error message
            if str(err).startswith("Server returned HTTP 429"):
                raise RateLimited("YouTube Music is rate limiting requests") from err
            raise
        except (KeyError, IndexError) as err:
            _raise_if_signed_out(err)
            raise
        finally:
            pacer.end()
            _REQUEST_PACER.reset(token)

    async def take_slot(self) -> None:
        """Wait until the throttler grants a request a slot."""
        async with self.throttler.acquire():
            pass


class _RequestPacer:
    """Holds each request of one ytmusicapi call until the gate grants it a slot."""

    def __init__(self, gate: _YTMusicGate, loop: asyncio.AbstractEventLoop) -> None:
        """
        Initialize the pacer of a call.

        :param gate: The gate that runs the call.
        :param loop: The event loop the gate's throttler runs on.
        """
        self._gate = gate
        self._loop = loop
        self._lock = threading.Lock()
        # the gate took a slot for the call itself, which covers its first request
        self._has_slot = True
        self._ended = False
        self._pending_slot: Future[None] | None = None

    def wait_for_slot(self) -> None:
        """
        Block the calling worker thread until its next request may be sent.

        :raises CancelledError: When the call has ended, which stops the rest of its requests.
        """
        with self._lock:
            if self._ended:
                raise CancelledError
            if self._has_slot:
                self._has_slot = False
                return
            slot = asyncio.run_coroutine_threadsafe(self._gate.take_slot(), self._loop)
            self._pending_slot = slot
        slot.result()

    def end(self) -> None:
        """End the call: a request still waiting for a slot and every later request fail."""
        with self._lock:
            self._ended = True
            if self._pending_slot is not None:
                self._pending_slot.cancel()


class _PacedSession(requests.Session):
    """Session of a ytmusicapi client, sends a request once the pacer of its call allows it."""

    def request(  # type: ignore[override]
        self, method: str, url: str, *args: Any, **kwargs: Any
    ) -> requests.Response:
        """Send a request once the pacer of the running ytmusicapi call allows it."""
        _REQUEST_PACER.get().wait_for_slot()
        # the timeout ytmusicapi gives the sessions it creates itself
        kwargs.setdefault("timeout", 30)
        return super().request(method, url, *args, **kwargs)


# the pacer of the ytmusicapi call running in the current context
_REQUEST_PACER: ContextVar[_RequestPacer] = ContextVar("_REQUEST_PACER")

_GATE = _YTMusicGate()


async def _run_ytmusic[T](func: Callable[[], T]) -> T:
    """Run a blocking ytmusicapi call in a thread, throttled and translating a signed-out session."""
    result: T = await _GATE.run_ytmusicapi(func)
    return result


def _client(
    auth: dict[str, str] | None = None, language: str = "en", user: str | None = None
) -> ytmusicapi.YTMusic:
    """
    Return a ytmusicapi client whose requests take a slot of the gate's throttler.

    Only use it within a call run by _run_ytmusic.

    :param auth: Account headers, None for a signed-out client.
    :param language: Response language.
    :param user: Optional YTMusic brand-account user id.
    """
    return ytmusicapi.YTMusic(
        auth=auth, language=language, user=user, requests_session=_PacedSession()
    )


@cache
def _search_client() -> ytmusicapi.YTMusic:
    """Return the anonymous client shared by all searches, so it fetches a visitor id only once."""
    return _client(language="en")


def _raise_if_signed_out(err: Exception) -> None:
    """Raise LoginFailed if the error carries YouTube's signed-out page."""
    # An invalid cookie makes YouTube answer with its signed-out page instead of an auth
    # error, so nav() fails on the unexpected payload and embeds it in the message.
    if "signInEndpoint" not in str(err):
        return
    raise LoginFailed(
        "Your YouTube Music session is no longer valid. "
        "Please reconfigure this provider with a fresh cookie."
    ) from err


def _raise_if_rejected_id(err: YTMusicServerError, message: str) -> None:
    """Raise MediaNotFoundError if YouTube rejected the requested id."""
    # ytmusicapi only exposes the HTTP status through the error message
    if str(err).startswith(("Server returned HTTP 400", "Server returned HTTP 404")):
        raise MediaNotFoundError(message) from err


def _get_upload_artist(
    prov_artist_id: str, headers: dict[str, str], language: str, user: str | None
) -> dict[str, Any]:
    """Return an upload artist by its upload browse id."""
    ytm = _client(auth=headers, language=language, user=user)
    # the first page of songs is enough to find the credit
    songs = ytm.get_library_upload_artist(browseId=prov_artist_id, limit=1)
    name = next(
        (
            artist["name"]
            for song in songs
            for artist in song.get("artists") or []
            if artist.get("id") == prov_artist_id
        ),
        "Unknown",
    )
    return {"channelId": prov_artist_id, "name": name}
