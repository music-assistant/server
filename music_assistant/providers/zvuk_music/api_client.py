"""API client wrapper for Zvuk Music."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, ParamSpec, TypeVar, cast

from music_assistant_models.errors import (
    LoginFailed,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from zvuk_music import Artist as ZvukArtist
from zvuk_music import ClientAsync, Collection
from zvuk_music import CollectionItem as ZvukCollectionItem
from zvuk_music import Lyrics as ZvukLyrics
from zvuk_music import Playlist as ZvukPlaylist
from zvuk_music import Release as ZvukRelease
from zvuk_music import Search as ZvukSearch
from zvuk_music import SimplePlaylist as ZvukSimplePlaylist
from zvuk_music import SimpleTrack as ZvukSimpleTrack
from zvuk_music import Stream as ZvukStream
from zvuk_music import Track as ZvukTrack
from zvuk_music.exceptions import (
    BadRequestError,
    BotDetectedError,
    GraphQLError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    TimedOutError,
    UnauthorizedError,
)

from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER, ThrottlerManager

from .constants import DEFAULT_LIMIT

LOGGER = logging.getLogger(__name__)

_P = ParamSpec("_P")
_R = TypeVar("_R")
_NOT_FOUND_SENTINEL: Any = object()
# seconds every request is held back after a rate limit response without a Retry-After
_RATE_LIMIT_COOLDOWN = 60


def _describe_result(value: Any) -> str:
    """Return a short, log-safe description of an API result."""
    if isinstance(value, (list, tuple, set)):
        return f"{len(value)} item(s)"
    if isinstance(value, dict):
        return f"dict with {len(value)} key(s)"
    if value is None:
        return "none"
    return type(value).__name__


def _client_logger(client: Any) -> logging.Logger:
    """Return the logger attached to a client, or the module fallback."""
    logger = getattr(client, "_logger", None)
    return logger if isinstance(logger, logging.Logger) else LOGGER


def handle_zvuk_errors(
    not_found_return: Any = _NOT_FOUND_SENTINEL,
) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """
    Decorate async ZvukMusicClient methods to map Zvuk API exceptions to MA errors.

    :param not_found_return: Value to return on NotFoundError (e.g. None or []).
        If not provided, NotFoundError is not caught.
    """

    def decorator(func: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            method_name = func.__name__
            started = time.monotonic()
            logger = _client_logger(args[0] if args else None)
            try:
                result = await func(*args, **kwargs)
            except UnauthorizedError as err:
                logger.warning("Zvuk API %s: token rejected", method_name)
                raise LoginFailed("Invalid Zvuk Music token") from err
            except NetworkError as err:
                # the decorated functions are client methods, so args[0] is the client
                client = cast("ZvukMusicClient", args[0])
                if (wait := client._cool_down_if_rate_limited(err)) is not None:
                    raise RateLimited("Zvuk Music rate limit", backoff_time=wait) from err
                logger.error("Zvuk API error in %s: %s", method_name, err)
                raise ResourceTemporarilyUnavailable("Zvuk Music request failed") from err
            except TimedOutError as err:
                logger.error("Zvuk API error in %s: %s", method_name, err)
                raise ResourceTemporarilyUnavailable("Zvuk Music request failed") from err
            except (BadRequestError, GraphQLError) as err:
                logger.error("Zvuk API error in %s: %s", method_name, err)
                raise ResourceTemporarilyUnavailable("Zvuk Music request failed") from err
            except BotDetectedError as err:
                logger.debug(
                    "Zvuk API %s: bot protection blocked the request: %s",
                    method_name,
                    err,
                )
                raise ProviderUnavailableError("Bot detected by Zvuk") from err
            except NotFoundError:
                if not_found_return is _NOT_FOUND_SENTINEL:
                    logger.debug("Zvuk API %s: not found", method_name)
                    raise
                logger.debug("Zvuk API %s: not found, using fallback", method_name)
                return cast("_R", not_found_return)
            logger.debug(
                "Zvuk API %s completed in %.0f ms (%s)",
                method_name,
                (time.monotonic() - started) * 1000,
                _describe_result(result),
            )
            return result

        return wrapper

    return decorator


class ZvukMusicClient:
    """Wrapper around zvuk-music ClientAsync."""

    def __init__(self, token: str, logger: logging.Logger | None = None) -> None:
        """
        Initialize the Zvuk Music client.

        :param token: Zvuk Music X-Auth-Token.
        :param logger: Logger for API client messages; defaults to the module logger.
        """
        self._token = token
        self._client: ClientAsync | None = None
        self._user_id: str | None = None
        self._throttler = ThrottlerManager(rate_limit=5, period=1)
        self._logger = logger if logger is not None else LOGGER

    @property
    def user_id(self) -> str | None:
        """Return the user ID, or None when Zvuk does not expose the profile."""
        return self._user_id

    async def connect(self) -> None:
        """
        Initialize the client and verify token validity.

        :raises LoginFailed: If the token is invalid.
        :raises ResourceTemporarilyUnavailable: If there is a network error.
        :raises ProviderUnavailableError: If Zvuk's anti-bot protection blocks requests.
        """
        self._logger.debug("Connecting to Zvuk Music client")
        try:
            self._client = await ClientAsync(token=self._token).init()
            if not await self._client.is_authorized():
                raise LoginFailed("Invalid Zvuk Music token")
            profile = self._client.profile
            if profile is not None:
                self._user_id = str(profile.id)
            else:
                self._logger.warning("Zvuk profile is unavailable, user ID unknown")
            self._logger.debug("Connected to Zvuk Music as user %s", self._user_id)
        except UnauthorizedError as err:
            self._logger.warning("Zvuk Music connect: token rejected")
            raise LoginFailed("Invalid Zvuk Music token") from err
        except (NetworkError, TimedOutError) as err:
            self._logger.error("Zvuk Music connect failed: %s", err)
            msg = "Network error connecting to Zvuk Music"
            raise ResourceTemporarilyUnavailable(msg) from err
        except BotDetectedError as err:
            self._logger.error("Zvuk Music connect blocked by anti-bot protection: %s", err)
            raise ProviderUnavailableError("Bot detected by Zvuk") from err

    async def disconnect(self) -> None:
        """Disconnect the client."""
        self._client = None
        self._user_id = None

    @handle_zvuk_errors(not_found_return=None)
    async def search(
        self,
        query: str,
        limit: int = DEFAULT_LIMIT,
        *,
        search_tracks: bool = True,
        search_artists: bool = True,
        search_releases: bool = True,
        search_playlists: bool = True,
    ) -> ZvukSearch | None:
        """
        Search for tracks, albums, artists, or playlists.

        :param query: Search query string.
        :param limit: Maximum number of results per type.
        :param search_tracks: Whether to search for tracks.
        :param search_artists: Whether to search for artists.
        :param search_releases: Whether to search for releases.
        :param search_playlists: Whether to search for playlists.
        :return: Search results object or None.
        """
        client = await self._get_client()
        return await client.search(
            query,
            limit=limit,
            tracks=search_tracks,
            artists=search_artists,
            releases=search_releases,
            playlists=search_playlists,
            podcasts=False,
            episodes=False,
            profiles=False,
            books=False,
        )

    @handle_zvuk_errors(not_found_return=None)
    async def get_track(self, track_id: str) -> ZvukTrack | None:
        """
        Get a single track by ID.

        :param track_id: Track ID.
        :return: Track object or None if not found.
        """
        client = await self._get_client()
        return await client.get_track(track_id)

    @handle_zvuk_errors(not_found_return=[])
    async def get_tracks(self, track_ids: list[str]) -> list[ZvukTrack]:
        """
        Get multiple tracks by IDs.

        :param track_ids: List of track IDs.
        :return: List of track objects.
        """
        client = await self._get_client()
        return await client.get_tracks(list(track_ids))

    @handle_zvuk_errors(not_found_return=None)
    async def get_release(self, release_id: str) -> ZvukRelease | None:
        """
        Get a single release (album) by ID.

        :param release_id: Release ID.
        :return: Release object or None if not found.
        """
        client = await self._get_client()
        return await client.get_release(release_id)

    @handle_zvuk_errors(not_found_return=[])
    async def get_releases(self, release_ids: list[str]) -> list[ZvukRelease]:
        """
        Get multiple releases by IDs.

        :param release_ids: List of release IDs.
        :return: List of release objects.
        """
        client = await self._get_client()
        return await client.get_releases(list(release_ids))

    @handle_zvuk_errors(not_found_return=None)
    async def get_artist(self, artist_id: str) -> ZvukArtist | None:
        """
        Get a single artist by ID.

        :param artist_id: Artist ID.
        :return: Artist object or None if not found.
        """
        client = await self._get_client()
        return await client.get_artist(artist_id, with_description=True)

    @handle_zvuk_errors(not_found_return=[])
    async def get_artists(self, artist_ids: list[str]) -> list[ZvukArtist]:
        """
        Get multiple artists by IDs.

        :param artist_ids: List of artist IDs.
        :return: List of artist objects.
        """
        client = await self._get_client()
        return await client.get_artists(list(artist_ids))

    @handle_zvuk_errors(not_found_return=[])
    async def get_artist_releases(
        self, artist_id: str, limit: int = DEFAULT_LIMIT
    ) -> list[ZvukArtist]:
        """
        Get artist's releases.

        :param artist_id: Artist ID.
        :param limit: Maximum number of releases.
        :return: List of artist objects with populated releases.
        """
        client = await self._get_client()
        return await client.get_artists([artist_id], with_releases=True, releases_limit=limit)

    @handle_zvuk_errors(not_found_return=[])
    async def get_artist_top_tracks(
        self, artist_id: str, limit: int = DEFAULT_LIMIT
    ) -> list[ZvukArtist]:
        """
        Get artist's top tracks.

        :param artist_id: Artist ID.
        :param limit: Maximum number of tracks.
        :return: List of artist objects with populated popular_tracks.
        """
        client = await self._get_client()
        return await client.get_artists([artist_id], with_popular_tracks=True, tracks_limit=limit)

    @handle_zvuk_errors(not_found_return=None)
    async def get_playlist(self, playlist_id: str) -> ZvukPlaylist | None:
        """
        Get a playlist by ID.

        :param playlist_id: Playlist ID.
        :return: Playlist object or None if not found.
        """
        client = await self._get_client()
        return await client.get_playlist(playlist_id)

    @handle_zvuk_errors(not_found_return=[])
    async def get_playlists(self, playlist_ids: list[str]) -> list[ZvukPlaylist]:
        """
        Get multiple playlists by IDs.

        :param playlist_ids: List of playlist IDs.
        :return: List of playlist objects.
        """
        client = await self._get_client()
        return await client.get_playlists(list(playlist_ids))

    @handle_zvuk_errors(not_found_return=[])
    async def get_playlist_tracks(
        self, playlist_id: str, limit: int = 50, offset: int = 0
    ) -> list[ZvukSimpleTrack]:
        """
        Get playlist tracks.

        :param playlist_id: Playlist ID.
        :param limit: Maximum number of tracks.
        :param offset: Offset for pagination.
        :return: List of SimpleTrack objects.
        """
        client = await self._get_client()
        return await client.get_playlist_tracks(playlist_id, limit=limit, offset=offset)

    @handle_zvuk_errors(not_found_return=[])
    async def get_stream_urls(self, track_id: str) -> list[ZvukStream]:
        """
        Get stream URLs for a track.

        :param track_id: Track ID.
        :return: List of Stream objects.
        """
        client = await self._get_client()
        return await client.get_stream_urls(track_id)

    @handle_zvuk_errors(not_found_return=None)
    async def get_collection(self) -> Collection | None:
        """
        Get user's collection (liked items).

        :return: Collection object or None.
        """
        client = await self._get_client()
        return await client.get_collection()

    @handle_zvuk_errors(not_found_return=[])
    async def get_liked_tracks(self) -> list[ZvukTrack]:
        """
        Get user's liked tracks.

        :return: List of full Track objects.
        """
        client = await self._get_client()
        return await client.get_liked_tracks()

    @handle_zvuk_errors(not_found_return=[])
    async def get_user_playlists(self) -> list[ZvukCollectionItem]:
        """
        Get user's playlists.

        :return: List of CollectionItem objects with playlist IDs.
        """
        client = await self._get_client()
        return await client.get_user_playlists()

    @handle_zvuk_errors(not_found_return=[])
    async def get_short_playlists(
        self, playlist_ids: Sequence[int | str]
    ) -> list[ZvukSimplePlaylist]:
        """
        Get playlist metadata (title, image, description) by IDs without tracks.

        Uses the lightweight getShortPlaylist GraphQL query which returns only metadata.
        Works for both regular playlists and synthesis playlists (IDs 3,4,6,11,12,13,14,15).

        :param playlist_ids: List of playlist IDs.
        :return: List of SimplePlaylist objects.
        """
        client = await self._get_client()
        return await client.get_short_playlist(list(playlist_ids))

    @handle_zvuk_errors(not_found_return=[])
    async def get_editorial_playlist_ids(self) -> list[str]:
        """
        Get editorial (curated) playlist IDs from Zvuk's grid content API.

        Fetches «Подборки» — genre-focused curated playlists shown on the home page.

        :return: List of playlist IDs as strings.
        """
        client = await self._get_client()
        return await client.get_editorial_playlist_ids()

    @handle_zvuk_errors(not_found_return=None)
    async def get_lyrics(self, track_id: str) -> ZvukLyrics | None:
        """
        Get lyrics for a track from Zvuk lyrics API.

        Returns synced LRC text (``is_synced=True``) or plain text.
        Returns ``None`` if the track has no lyrics.

        :param track_id: Track ID.
        :return: Lyrics object or None.
        """
        client = await self._get_client()
        return await client.get_lyrics(track_id)

    async def like_track(self, track_id: str) -> bool:
        """
        Add a track to liked tracks.

        :param track_id: Track ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.like_track(track_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error liking track %s: %s", track_id, err)
            return False
        self._logger.debug("Zvuk API like_track(%s) -> %s", track_id, result)
        return result

    async def unlike_track(self, track_id: str) -> bool:
        """
        Remove a track from liked tracks.

        :param track_id: Track ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.unlike_track(track_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error unliking track %s: %s", track_id, err)
            return False
        self._logger.debug("Zvuk API unlike_track(%s) -> %s", track_id, result)
        return result

    async def like_release(self, release_id: str) -> bool:
        """
        Add a release to liked releases.

        :param release_id: Release ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.like_release(release_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error liking release %s: %s", release_id, err)
            return False
        self._logger.debug("Zvuk API like_release(%s) -> %s", release_id, result)
        return result

    async def unlike_release(self, release_id: str) -> bool:
        """
        Remove a release from liked releases.

        :param release_id: Release ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.unlike_release(release_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error unliking release %s: %s", release_id, err)
            return False
        self._logger.debug("Zvuk API unlike_release(%s) -> %s", release_id, result)
        return result

    async def like_artist(self, artist_id: str) -> bool:
        """
        Add an artist to liked artists.

        :param artist_id: Artist ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.like_artist(artist_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error liking artist %s: %s", artist_id, err)
            return False
        self._logger.debug("Zvuk API like_artist(%s) -> %s", artist_id, result)
        return result

    async def unlike_artist(self, artist_id: str) -> bool:
        """
        Remove an artist from liked artists.

        :param artist_id: Artist ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.unlike_artist(artist_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error unliking artist %s: %s", artist_id, err)
            return False
        self._logger.debug("Zvuk API unlike_artist(%s) -> %s", artist_id, result)
        return result

    async def like_playlist(self, playlist_id: str) -> bool:
        """
        Add a playlist to liked playlists.

        :param playlist_id: Playlist ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.like_playlist(playlist_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error liking playlist %s: %s", playlist_id, err)
            return False
        self._logger.debug("Zvuk API like_playlist(%s) -> %s", playlist_id, result)
        return result

    async def unlike_playlist(self, playlist_id: str) -> bool:
        """
        Remove a playlist from liked playlists.

        :param playlist_id: Playlist ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.unlike_playlist(playlist_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error unliking playlist %s: %s", playlist_id, err)
            return False
        self._logger.debug("Zvuk API unlike_playlist(%s) -> %s", playlist_id, result)
        return result

    @handle_zvuk_errors()
    async def create_playlist(self, name: str, track_ids: list[str] | None = None) -> str:
        """
        Create a new playlist.

        :param name: Playlist name.
        :param track_ids: Optional list of track IDs to add.
        :return: New playlist ID.
        """
        client = await self._get_client()
        return await client.create_playlist(name, track_ids=track_ids)

    async def delete_playlist(self, playlist_id: str) -> bool:
        """
        Delete a playlist.

        :param playlist_id: Playlist ID.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.delete_playlist(playlist_id)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error deleting playlist %s: %s", playlist_id, err)
            return False
        self._logger.debug("Zvuk API delete_playlist(%s) -> %s", playlist_id, result)
        return result

    async def add_tracks_to_playlist(self, playlist_id: str, track_ids: list[str]) -> bool:
        """
        Add tracks to a playlist.

        :param playlist_id: Playlist ID.
        :param track_ids: List of track IDs to add.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.add_tracks_to_playlist(playlist_id, track_ids)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error adding tracks to playlist %s: %s", playlist_id, err)
            return False
        self._logger.debug(
            "Zvuk API add_tracks_to_playlist(%s, %d track(s)) -> %s",
            playlist_id,
            len(track_ids),
            result,
        )
        return result

    async def update_playlist(self, playlist_id: str, track_ids: list[str]) -> bool:
        """
        Update playlist tracks (used for removing tracks by providing remaining ones).

        :param playlist_id: Playlist ID.
        :param track_ids: Complete list of track IDs the playlist should contain.
        :return: True if successful.
        """
        client = await self._get_client()
        try:
            result = await client.update_playlist(playlist_id, track_ids)
        except (BadRequestError, NetworkError, GraphQLError) as err:
            self._cool_down_if_rate_limited(err)
            self._logger.error("Error updating playlist %s: %s", playlist_id, err)
            return False
        self._logger.debug(
            "Zvuk API update_playlist(%s, %d track(s)) -> %s",
            playlist_id,
            len(track_ids),
            result,
        )
        return result

    def _ensure_connected(self) -> ClientAsync:
        """Ensure the client is connected and return it."""
        if self._client is None:
            raise ProviderUnavailableError("Client not connected, call connect() first")
        return self._client

    async def _get_client(self) -> ClientAsync:
        """Acquire a throttle slot then return the connected client."""
        async with self._throttler.acquire():
            return self._ensure_connected()

    def _cool_down_if_rate_limited(self, err: Exception) -> int | None:
        """
        Hold back every further request when a request failed on a Zvuk rate limit.

        :param err: The error the request failed with.
        :return: Seconds the requests are held back, None when err is no rate limit.
        """
        if not isinstance(err, RateLimitError):
            return None
        wait = min(err.retry_after or _RATE_LIMIT_COOLDOWN, MAX_RETRY_AFTER)
        self._throttler.set_cooldown(wait)
        self._logger.warning(
            "Zvuk API rate limited; cooling down for %s s (retry_after=%s)",
            wait,
            err.retry_after,
        )
        return wait
