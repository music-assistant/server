"""Helper for parsing and using audible api."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from os import PathLike
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qs, urlparse

import audible
import audible.exceptions
import audible.register
from audible import AsyncClient
from audible.client import raise_for_status

if TYPE_CHECKING:
    from aiohttp import ClientSession

    from music_assistant.models.music_provider import MusicProvider
from music_assistant_models.enums import (
    ArtistType,
    ContentType,
    ImageType,
    MediaType,
    StreamType,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    AudioFormat,
    ItemMapping,
    MediaItemChapter,
    MediaItemCollection,
    MediaItemImage,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import DEFAULT_AUDIOBOOK_PODCAST_GENRE
from music_assistant.helpers.datetime import (
    from_iso_string,
    from_utc_timestamp,
    utc,
    utc_timestamp,
)
from music_assistant.helpers.podcast_parsers import rank_episodes_by_date
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
    with_request_priority,
)
from music_assistant.mass import MusicAssistant

CACHE_DOMAIN = "audible"
CACHE_CATEGORY_API = 0
CACHE_CATEGORY_AUDIOBOOK = 1
CACHE_CATEGORY_CHAPTERS = 2
CACHE_CATEGORY_PODCAST = 3
CACHE_CATEGORY_PODCAST_EPISODES = 4
CACHE_CATEGORY_PROGRESS_RESET = 5
CACHE_CATEGORY_FINISHED = 6

# Content delivery types
AUDIOBOOK_CONTENT_TYPES = ("SinglePartBook", "MultiPartBook")
# Podcasts are normally reported as "PodcastParent", but (older) Audible Original
# series are still reported with the legacy "Periodical" delivery type.
PODCAST_CONTENT_TYPES = ("PodcastParent", "Periodical")
# legacy series report their episodes as show issues rather than podcast episodes
SHOW_CONTENT_TYPE = "Show"

# translators and others are listed as authors, like "Jane Doe - translator"
CONTRIBUTOR_ROLE_SEPARATOR = re.compile(r"\s[-\u2013\u2014]\s")

# Audible publishes no rate limit for its API, so stay at a modest 4 requests per second
API_RATE_LIMIT = 4
API_RATE_PERIOD = 1

# Audible is reported to refuse a position request for more books
LAST_POSITIONS_BATCH_SIZE = 25
# kept for good: Music Assistant cannot clear the finished state of a book on Audible
PROGRESS_STATE_EXPIRATION = 10 * 365 * 24 * 60 * 60
# the running time of a book is only known in minutes
END_MARGIN_SECONDS = 60
# only a later position before this share of the running time is a second listen
FINISHED_MIN_SHARE = 0.95

_AUTH_CACHE: dict[str, audible.Authenticator] = {}


class LastPosition(NamedTuple):
    """Last heard position of an audiobook on Audible."""

    position_ms: int
    timestamp: datetime | None


async def refresh_access_token_compat(
    refresh_token: str, domain: str, http_session: ClientSession, with_username: bool = False
) -> dict[str, Any]:
    """
    Refresh tokens with compatibility for new Audible API format.

    The Audible API changed from returning 'access_token' to 'actor_access_token'.
    This function handles both formats for backward compatibility.

    :param refresh_token: The refresh token obtained after device registration.
    :param domain: The top level domain (e.g., com, de).
    :param http_session: The HTTP client session to use for requests.
    :param with_username: If True, use audible domain instead of amazon.
    :return: Dict with access_token and expires timestamp.
    """
    logger = logging.getLogger("audible_helper")

    body = {
        "app_name": "Audible",
        "app_version": "3.56.2",
        "source_token": refresh_token,
        "requested_token_type": "access_token",
        "source_token_type": "refresh_token",
    }

    target_domain = "audible" if with_username else "amazon"
    url = f"https://api.{target_domain}.{domain}/auth/token"

    async with http_session.post(url, data=body) as resp:
        resp.raise_for_status()
        resp_dict = await resp.json()

    expires_in_sec = int(resp_dict.get("expires_in", 3600))
    expires = (utc() + timedelta(seconds=expires_in_sec)).timestamp()

    # Handle new format (actor_access_token) or fall back to legacy (access_token)
    access_token = resp_dict.get("actor_access_token") or resp_dict.get("access_token")

    if not access_token:
        logger.error("Token refresh response missing both actor_access_token and access_token")
        raise LoginFailed("Token refresh failed: no access token in response")

    logger.debug(
        "Token refreshed successfully using %s format",
        "new (actor)" if "actor_access_token" in resp_dict else "legacy",
    )

    return {"access_token": access_token, "expires": expires}


async def cached_authenticator_from_file(
    path: str, locale: str | None = None
) -> audible.Authenticator:
    """
    Get an authenticator from file with caching and signing auth validation.

    :param path: Path to the authenticator JSON file.
    :param locale: The configured marketplace locale; when the stored file disagrees,
        the configured locale wins and the file is corrected.
    :return: The cached or loaded Authenticator instance.
    """
    logger = logging.getLogger("audible_helper")
    auth = _AUTH_CACHE.get(path)
    if auth is None:
        logger.debug("Loading authenticator from file %s and caching it", path)
        auth = await asyncio.to_thread(audible.Authenticator.from_file, path)

        # Verify signing auth is available (not affected by API changes)
        if auth.adp_token and auth.device_private_key:
            logger.debug("Signing auth available - using stable RSA-signed requests")
        else:
            logger.warning(
                "Signing auth not available - only bearer auth will work. "
                "Consider re-authenticating for more stable auth."
            )

        _AUTH_CACHE[path] = auth

    # auth files written by older versions can hold the marketplace from before a
    # locale change; the configured locale is authoritative, so correct the file
    if locale and (auth.locale is None or auth.locale.country_code != locale):
        logger.warning(
            "Marketplace in auth file (%s) does not match the configured locale (%s), correcting",
            auth.locale.country_code if auth.locale else None,
            locale,
        )
        auth.locale = audible.localization.Locale(locale)
        await asyncio.to_thread(auth.to_file, path)

    return auth


def evict_cached_authenticator(path: str) -> None:
    """
    Drop the cached authenticator for the given file path, if any.

    :param path: Path to the authenticator JSON file.
    """
    _AUTH_CACHE.pop(path, None)


async def deregister_auth_file(path: str) -> None:
    """
    Deregister the virtual device registration stored in the given auth file.

    :param path: Path to the authenticator JSON file.
    """
    auth = _AUTH_CACHE.pop(path, None)
    if auth is None:
        auth = await asyncio.to_thread(audible.Authenticator.from_file, path)
    await asyncio.to_thread(auth.deregister_device)


class AudibleHelper:
    """Helper for parsing and using audible api."""

    def __init__(
        self,
        mass: MusicAssistant,
        client: AsyncClient,
        provider_domain: str,
        provider_instance: str,
        provider: MusicProvider,
        logger: logging.Logger | None = None,
    ):
        """
        Initialize the Audible Helper.

        :param mass: The MusicAssistant instance.
        :param client: An authenticated Audible API client.
        :param provider_domain: Domain of the owning provider.
        :param provider_instance: Instance id of the owning provider.
        :param provider: The owning provider, used to report library items it had to skip.
        :param logger: Logger to use, defaults to a module level logger.
        """
        self.mass = mass
        self.client = client
        self.provider_domain = provider_domain
        self.provider_instance = provider_instance
        self.provider = provider
        self.logger = logger or logging.getLogger("audible_helper")
        self._acr_cache: dict[tuple[str, MediaType], str] = {}
        self.throttler = ThrottlerManager(rate_limit=API_RATE_LIMIT, period=API_RATE_PERIOD)

    async def get_library(self) -> AsyncGenerator[Audiobook]:
        """Fetch the user's library with pagination."""
        response_groups = [
            "contributors",
            "media",
            "product_attrs",
            "product_desc",
            "product_details",
            "product_extended_attrs",
            "series",
            "is_finished",
            "percent_complete",
        ]
        resets = await self._get_progress_resets()
        finish_times = await self.mass.cache.get_all(
            provider=self.provider_instance, category=CACHE_CATEGORY_FINISHED
        )
        # a book Music Assistant holds progress for may have been reset in the Audible app
        known_asins = {
            item_id
            for media_type, item_id in await self.mass.music.get_playlog_provider_item_ids(
                self.provider_instance
            )
            if media_type == MediaType.AUDIOBOOK
        }
        heard_books: list[Audiobook] = []
        finished_asins: set[str] = set()
        async for item in self._fetch_library_items(
            ",".join(response_groups), AUDIOBOOK_CONTENT_TYPES
        ):
            if not (book := await self._process_audiobook_item(item)):
                continue
            if item.get("is_finished"):
                finished_asins.add(book.item_id)
            else:
                if book.item_id in finish_times:
                    await self.mass.cache.delete(
                        book.item_id, CACHE_CATEGORY_FINISHED, self.provider_instance
                    )
                if not item.get("percent_complete") and book.item_id not in known_asins:
                    yield book
                    continue
            heard_books.append(book)

        positions = await self._fetch_last_positions([book.item_id for book in heard_books], resets)
        for book in heard_books:
            await asyncio.sleep(0)
            last_position = positions.get(book.item_id)
            finished = book.item_id in finished_asins
            finish_time = finish_times.get(book.item_id)
            if finished and finish_time is None:
                heard_at = last_position.timestamp if last_position else None
                await self.remember_finished(
                    book.item_id, heard_at.timestamp() if heard_at else utc_timestamp()
                )
            if last_position:
                self._set_progress(book, last_position, finished=finished, finish_time=finish_time)
            yield book

    async def get_audiobook(self, asin: str, use_cache: bool = True) -> Audiobook:
        """
        Fetch the full audiobook by asin with all details including chapters.

        This method fetches complete audiobook details including chapters and resume position.
        Use this when the user requests full details for a specific audiobook.
        """
        if use_cache:
            cached_book = await self.mass.cache.get(
                key=asin,
                provider=self.provider_instance,
                category=CACHE_CATEGORY_AUDIOBOOK,
                default=None,
            )
            if cached_book is not None:
                book = self._parse_audiobook(cached_book)
                # Enrich with chapters and resume position
                await self._enrich_audiobook(book, asin)
                return book
        response = await self._call_api(
            f"library/{asin}",
            response_groups="""
                contributors, media, price, product_attrs, product_desc, product_details,
                product_extended_attrs,is_finished,series
                """,
        )

        if response is None:
            raise MediaNotFoundError(f"Audiobook with ASIN {asin} not found")

        item_data = response.get("item")
        if item_data is None:
            raise MediaNotFoundError(f"Audiobook data for ASIN {asin} is empty")

        await self.mass.cache.set(
            key=asin,
            provider=self.provider_instance,
            category=CACHE_CATEGORY_AUDIOBOOK,
            data=item_data,
        )
        book = self._parse_audiobook(item_data)
        # Enrich with chapters and resume position
        await self._enrich_audiobook(book, asin)
        return book

    async def get_stream(
        self, asin: str, media_type: MediaType = MediaType.AUDIOBOOK
    ) -> StreamDetails:
        """
        Get stream details for an audiobook or podcast episode.

        :param asin: The ASIN of the content.
        :param media_type: The type of media (audiobook or podcast episode).
        """
        if not asin:
            self.logger.error("Invalid ASIN provided to get_stream")
            raise ValueError("Invalid ASIN provided to get_stream")

        duration = 0
        # For audiobooks, try to get duration from chapters
        if media_type == MediaType.AUDIOBOOK:
            chapters = await self._fetch_chapters(asin=asin)
            if chapters:
                try:
                    duration = int(sum(chapter.get("length_ms", 0) for chapter in chapters) / 1000)
                except (AttributeError, TypeError) as exc:
                    self.logger.warning("Error calculating duration for ASIN %s: %s", asin, exc)

        try:
            # Podcasts use Mpeg (non-DRM MP3), audiobooks use HLS
            if media_type == MediaType.PODCAST_EPISODE:
                playback_info = await self._request(
                    "post",
                    f"content/{asin}/licenserequest",
                    body={
                        "consumption_type": "Streaming",
                        "drm_type": "Mpeg",
                        "quality": "High",
                    },
                )
            else:
                playback_info = await self._request(
                    "post",
                    f"content/{asin}/licenserequest",
                    body={
                        "quality": "High",
                        "response_groups": "content_reference,certificate",
                        "consumption_type": "Streaming",
                        "supported_media_features": {
                            "codecs": ["mp4a.40.2", "mp4a.40.42"],
                            "drm_types": [
                                "Hls",
                            ],
                        },
                        "spatial": False,
                    },
                )

            content_license = playback_info.get("content_license", {})
            if not content_license:
                self.logger.error("No content_license in playback_info for ASIN %s", asin)
                raise ValueError(f"Missing content_license for ASIN {asin}")  # noqa: TRY301 - converted to ValueError below

            content_metadata = content_license.get("content_metadata", {})
            content_reference = content_metadata.get("content_reference", {})
            size = content_reference.get("content_size_in_bytes", 0)

            stream_url = content_license.get("license_response")
            if not stream_url:
                self.logger.error("No license_response (stream URL) for ASIN %s", asin)
                raise ValueError(f"Missing stream URL for ASIN {asin}")  # noqa: TRY301 - converted to ValueError below

            acr = content_license.get("acr", "")
            if acr:
                self._acr_cache[(asin, media_type)] = acr

            content_type = (
                ContentType.MP3 if media_type == MediaType.PODCAST_EPISODE else ContentType.AAC
            )
        except Exception as exc:
            self.logger.error("Error getting stream details for ASIN %s: %s", asin, exc)
            raise ValueError(f"Failed to get stream details: {exc}") from exc

        return StreamDetails(
            provider=self.provider_instance,
            size=size,
            item_id=f"{asin}",
            audio_format=AudioFormat(content_type=content_type),
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path=stream_url,
            can_seek=True,
            allow_seek=True,
            duration=duration,
            data={"acr": acr},
        )

    async def get_last_position(self, asin: str) -> int:
        """
        Fetch the last-heard position in milliseconds for the given ASIN.

        :param asin: The audiobook ASIN to query.
        """
        if not asin or asin == "error":
            return 0
        try:
            result = await self._fetch_last_position(asin)
        except (ProviderUnavailableError, KeyError, TypeError, ValueError) as exc:
            self.logger.error("Error getting last position for ASIN %s: %s", asin, exc)
            return 0
        return result.position_ms if result else 0

    async def set_last_position(
        self,
        asin: str,
        pos: int,
        media_type: MediaType = MediaType.AUDIOBOOK,
        *,
        lookup_acr: bool = True,
    ) -> None:
        """
        Report last position to Audible.

        :param asin: The content ID (audiobook or podcast episode).
        :param pos: Position in seconds, 0 to start over.
        :param media_type: The type of media (audiobook or podcast episode).
        :param lookup_acr: Whether to request a license to obtain an uncached content reference.
        """
        if not asin or asin == "error" or pos < 0:
            return

        try:
            position_ms = pos * 1000

            acr = self._acr_cache.get((asin, media_type))
            if not acr:
                if not lookup_acr:
                    return
                stream_details = await self.get_stream(asin=asin, media_type=media_type)
                acr = stream_details.data.get("acr")

            if not acr:
                self.logger.warning("No ACR available for ASIN %s, cannot report position", asin)
                return

            await self._request(
                "put",
                f"lastpositions/{asin}",
                body={"acr": acr, "asin": asin, "position_ms": position_ms},
                response_callback=raise_for_status,
            )

            self.logger.debug("Successfully reported position %sms for ASIN %s", position_ms, asin)

        except (KeyError, TypeError) as exc:
            self.logger.error(
                "Error accessing data while reporting position for ASIN %s: %s", asin, exc
            )
        except TimeoutError as exc:
            self.logger.error("Timeout while reporting position for ASIN %s: %s", asin, exc)
        except ConnectionError as exc:
            self.logger.error(
                "Connection error while reporting position for ASIN %s: %s", asin, exc
            )
        except (audible.exceptions.RequestError, RetriesExhausted, RateLimited, ValueError) as exc:
            self.logger.error("Unexpected error reporting position for ASIN %s: %s", asin, exc)

    async def get_audible_resume_position(self, asin: str) -> tuple[bool, int, datetime | None]:
        """
        Return resume state for the given ASIN from Audible.

        :param asin: The audiobook ASIN to query.
        """
        if not asin or asin == "error":
            raise NotImplementedError
        try:
            result = await self._fetch_last_position(asin)
        except (ProviderUnavailableError, KeyError, TypeError, ValueError) as exc:
            self.logger.debug("Audible lastpositions fetch failed for %s: %s", asin, exc)
            raise NotImplementedError from exc
        if not result or result.position_ms == 0:
            raise NotImplementedError
        return False, result.position_ms, result.timestamp

    async def remember_progress_reset(self, asin: str) -> None:
        """
        Ignore everything Audible recorded for an audiobook up to now.

        :param asin: The audiobook ASIN that was marked as unplayed.
        """
        await self._remember_time(asin, CACHE_CATEGORY_PROGRESS_RESET, utc_timestamp())

    async def remember_finished(self, asin: str, timestamp: float) -> None:
        """
        Count only what Audible records after the given time as a second listen.

        :param asin: The ASIN of the finished audiobook.
        :param timestamp: When the audiobook was last heard (epoch seconds).
        """
        await self._remember_time(asin, CACHE_CATEGORY_FINISHED, timestamp)

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Fetch podcasts from the user's library with pagination."""
        response_groups = [
            "contributors",
            "media",
            "product_attrs",
            "product_desc",
            "product_details",
            "product_extended_attrs",
        ]

        async for item in self._fetch_library_items(
            ",".join(response_groups), PODCAST_CONTENT_TYPES
        ):
            if podcast := await self._process_podcast_item(item):
                yield podcast

    async def get_podcast(self, asin: str, use_cache: bool = True) -> Podcast:
        """
        Fetch full podcast details by ASIN.

        :param asin: The ASIN of the podcast.
        :param use_cache: Whether to use cached data if available.
        """
        if use_cache:
            cached_podcast = await self.mass.cache.get(
                key=asin,
                provider=self.provider_instance,
                category=CACHE_CATEGORY_PODCAST,
                default=None,
            )
            if cached_podcast is not None:
                return self._parse_podcast(cached_podcast)

        response = await self._call_api(
            f"library/{asin}",
            response_groups="""
                contributors, media, price, product_attrs, product_desc, product_details,
                product_extended_attrs, relationships
                """,
        )

        if response is None:
            raise MediaNotFoundError(f"Podcast with ASIN {asin} not found")

        item_data = response.get("item")
        if item_data is None:
            raise MediaNotFoundError(f"Podcast data for ASIN {asin} is empty")

        await self.mass.cache.set(
            key=asin,
            provider=self.provider_instance,
            category=CACHE_CATEGORY_PODCAST,
            data=item_data,
        )
        return self._parse_podcast(item_data)

    async def get_podcast_episodes(self, podcast_asin: str) -> AsyncGenerator[PodcastEpisode]:
        """
        Fetch all episodes for a podcast.

        :param podcast_asin: The ASIN of the parent podcast.
        """
        podcast = await self.get_podcast(podcast_asin)

        # Fetch episodes - they're typically in relationships or we need to query children
        response_groups = [
            "contributors",
            "media",
            "product_attrs",
            "product_desc",
            "product_details",
            "relationships",
        ]

        page = 1
        page_size = 50
        all_items: list[dict[str, Any]] = []

        while True:
            # Query for children of the podcast parent
            response = await self._call_api(
                "library",
                use_cache=False,
                response_groups=",".join(response_groups),
                parent_asin=podcast_asin,
                page=page,
                num_results=page_size,
            )

            items = response.get("items", [])
            if not items:
                break

            all_items.extend(items)

            page += 1
            if len(items) < page_size:
                break

        if all(ep.get("content_type") == SHOW_CONTENT_TYPE for ep in all_items):
            # a legacy series is released in one go, so its publication timestamps record the
            # ingestion rather than the episode order; the newest-first listing is all we have
            positions = [len(all_items) - idx for idx in range(len(all_items))]
        else:
            # the API lists most shows newest-first but serialised ones oldest-first, so rank on
            # the publication timestamp; release_date is date only and cannot separate episodes
            # that a serialised show published on the same day
            positions = rank_episodes_by_date([ep.get("publication_datetime") for ep in all_items])
        for position, episode_data in zip(positions, all_items, strict=True):
            try:
                yield self._parse_podcast_episode(episode_data, podcast, position)
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                asin = episode_data.get("asin", "unknown")
                self.logger.warning("Error parsing podcast episode %s: %s", asin, exc)

    async def get_podcast_episode(self, episode_asin: str) -> PodcastEpisode:
        """
        Fetch full podcast episode details by ASIN.

        :param episode_asin: The ASIN of the podcast episode.
        """
        response = await self._call_api(
            f"library/{episode_asin}",
            response_groups="""
                contributors, media, price, product_attrs, product_desc, product_details,
                product_extended_attrs, relationships
                """,
        )

        if response is None:
            raise MediaNotFoundError(f"Podcast episode with ASIN {episode_asin} not found")

        item_data = response.get("item")
        if item_data is None:
            raise MediaNotFoundError(f"Podcast episode data for ASIN {episode_asin} is empty")

        # Try to get parent podcast info from relationships
        podcast: Podcast | None = None
        relationships = item_data.get("relationships", [])
        for rel in relationships:
            if rel.get("relationship_type") == "parent":
                parent_asin = rel.get("asin")
                if parent_asin:
                    with suppress(MediaNotFoundError):
                        podcast = await self.get_podcast(parent_asin)
                break

        return self._parse_podcast_episode(item_data, podcast, 0)

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Get all authors and narrators of the audiobooks in the library."""
        authors: dict[str, str | None] = {}
        narrators: set[str] = set()
        async for item in self._fetch_library_items(
            "contributors,product_attrs", AUDIOBOOK_CONTENT_TYPES
        ):
            for name, asin in _parse_contributors(item.get("authors")).items():
                # only some books carry the ASIN of an author
                authors[name] = authors.get(name) or asin
            narrators.update(_parse_contributors(item.get("narrators")))
        for name, asin in authors.items():
            yield self._create_artist(name, ArtistType.AUTHOR, asin)
        for name in narrators:
            yield self._create_artist(name, ArtistType.NARRATOR)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """
        Get an author or narrator by id.

        :param prov_artist_id: The artist id, which is the role and the name.
        """
        role, _, name = prov_artist_id.partition(":")
        if not name or role not in (ArtistType.AUTHOR, ArtistType.NARRATOR):
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found")
        stored = await self.mass.music.artists.get_library_item_by_prov_id(
            prov_artist_id, self.provider_instance
        )
        # another spelling of the name may be the one that carries the ASIN
        asin = next(
            (
                mapping.details
                for mapping in (stored.provider_mappings if stored else ())
                if mapping.provider_domain == self.provider_domain and mapping.details
            ),
            None,
        )
        artist = self._create_artist(name, ArtistType(role), asin)
        if asin:
            await self._add_author_details(artist, asin)
        return artist

    async def get_series(self) -> dict[str, str]:
        """
        Get all unique series from the library.

        Returns dict mapping series ASIN to series title.
        """
        series: dict[str, str] = {}
        async for item in self._fetch_library_items(
            "series,product_attrs", AUDIOBOOK_CONTENT_TYPES
        ):
            for s in item.get("series") or []:
                asin = s.get("asin")
                title = s.get("title")
                if asin and title:
                    series[asin] = title
        return series

    async def get_genres(self) -> set[str]:
        """Get all unique genres from the library."""
        genres: set[str] = set()
        async for item in self._fetch_library_items("product_attrs", AUDIOBOOK_CONTENT_TYPES):
            for keyword in item.get("thesaurus_subject_keywords") or []:
                genres.add(keyword.replace("_", " ").replace("-", " ").title())
        return genres

    async def get_publishers(self) -> set[str]:
        """Get all unique publishers from the library."""
        publishers: set[str] = set()
        async for item in self._fetch_library_items("product_attrs", AUDIOBOOK_CONTENT_TYPES):
            publisher = item.get("publisher_name")
            if publisher:
                publishers.add(publisher)
        return publishers

    async def get_audiobooks_by_genre(self, genre: str) -> list[Audiobook]:
        """Get all audiobooks matching a genre, sorted by release date."""
        audiobooks: list[tuple[str, Audiobook]] = []
        genre_key = genre.lower().replace(" ", "_")
        genre_key_alt = genre.lower().replace(" ", "-")
        async for item in self._fetch_library_items(
            "contributors,media,product_attrs,product_desc,series", AUDIOBOOK_CONTENT_TYPES
        ):
            keywords = item.get("thesaurus_subject_keywords") or []
            if genre_key in keywords or genre_key_alt in keywords:
                release_date = item.get("release_date") or "0000-00-00"
                audiobooks.append((release_date, self._parse_audiobook(item)))
        audiobooks.sort(key=lambda x: x[0], reverse=True)
        return [book for _, book in audiobooks]

    async def get_audiobooks_by_publisher(self, publisher: str) -> list[Audiobook]:
        """Get all audiobooks from a specific publisher, sorted by release date."""
        audiobooks: list[tuple[str, Audiobook]] = []
        async for item in self._fetch_library_items(
            "contributors,media,product_attrs,product_desc,series", AUDIOBOOK_CONTENT_TYPES
        ):
            if item.get("publisher_name") == publisher:
                release_date = item.get("release_date") or "0000-00-00"
                audiobooks.append((release_date, self._parse_audiobook(item)))
        audiobooks.sort(key=lambda x: x[0], reverse=True)
        return [book for _, book in audiobooks]

    async def get_audiobooks_by_series(self, series_asin: str) -> list[Audiobook]:
        """Get all audiobooks in a specific series, ordered by sequence."""
        audiobooks: list[tuple[float, Audiobook]] = []
        async for item in self._fetch_library_items(
            "contributors,media,product_attrs,product_desc,series", AUDIOBOOK_CONTENT_TYPES
        ):
            for s in item.get("series") or []:
                if s.get("asin") == series_asin:
                    sequence = s.get("sequence")
                    try:
                        seq_num = float(sequence) if sequence else 999
                    except ValueError, TypeError:
                        seq_num = 999
                    audiobooks.append((seq_num, self._parse_audiobook(item)))
                    break
        audiobooks.sort(key=lambda x: x[0])
        return [book for _, book in audiobooks]

    async def deregister(self) -> None:
        """Deregister this provider from Audible."""
        await asyncio.to_thread(self.client.auth.deregister_device)

    async def _fetch_library_items(
        self,
        response_groups: str,
        content_types: tuple[str, ...],
    ) -> AsyncGenerator[dict[str, Any]]:
        """Fetch items from the library with pagination."""
        page = 1
        page_size = 50
        total_processed = 0
        max_iterations = 100
        iteration = 0

        while iteration < max_iterations:
            iteration += 1
            self.logger.debug(
                "Audible: Fetching library page %s (processed so far: %s)",
                page,
                total_processed,
            )

            library = await self._call_api(
                "library",
                use_cache=False,
                response_groups=response_groups,
                page=page,
                num_results=page_size,
            )

            items = library.get("items", [])

            if not items:
                break

            items_processed_this_page = 0
            for item in items:
                await asyncio.sleep(0)
                # Filter by content type if specified
                if content_types and item.get("content_delivery_type") not in content_types:
                    continue

                yield item
                items_processed_this_page += 1
                total_processed += 1

            self.logger.debug(
                "Audible: Processed %s items on page %s", items_processed_this_page, page
            )

            page += 1
            if len(items) < page_size:
                break

        if iteration >= max_iterations:
            self.logger.warning(
                "Audible: Reached maximum iteration limit (%s) with %s items processed",
                max_iterations,
                total_processed,
            )

    async def _process_audiobook_item(self, audiobook_data: dict[str, Any]) -> Audiobook | None:
        """Process a single audiobook item from the library."""
        # Ensure asin is a valid string
        asin = str(audiobook_data.get("asin", ""))
        cached_book = None
        if asin:
            cached_book = await self.mass.cache.get(
                key=asin,
                provider=self.provider_instance,
                category=CACHE_CATEGORY_AUDIOBOOK,
                default=None,
            )

        try:
            if cached_book is not None:
                # the listing holds the current series, the cached details may predate them
                return self._parse_audiobook(
                    {**cached_book, "series": audiobook_data.get("series")}
                )
            return self._parse_audiobook(audiobook_data)
        except (MediaNotFoundError, AttributeError, KeyError, TypeError, ValueError) as exc:
            self.provider.report_skipped_sync_item(MediaType.AUDIOBOOK, asin or None, exc)
            return None

    async def _enrich_audiobook(self, book: Audiobook, asin: str) -> None:
        """
        Enrich audiobook with chapters and resume position.

        This makes additional API calls and should only be used for full audiobook details,
        not during library sync.
        """
        chapters_data, position = await asyncio.gather(
            self._fetch_chapters(asin=asin), self.get_last_position(asin=asin)
        )
        if chapters_data:
            chapters: list[MediaItemChapter] = [
                self._parse_chapter_data(chapter, idx) for idx, chapter in enumerate(chapters_data)
            ]
            book.metadata.chapters = chapters
            # Update duration from chapters if available (more accurate)
            try:
                duration = int(sum(chapter.get("length_ms", 0) for chapter in chapters_data) / 1000)
                if duration > 0:
                    book.duration = duration
            except (AttributeError, TypeError) as exc:
                self.logger.warning(
                    "Error calculating duration from chapters for %s: %s", asin, exc
                )

        book.resume_position_ms = position

    async def _fetch_chapters(self, asin: str) -> list[dict[str, Any]]:
        """Fetch chapter data for an audiobook."""
        if not asin or asin == "error":
            self.logger.warning(
                "Invalid ASIN provided to _fetch_chapters, returning empty chapter list"
            )
            return []

        chapters_data: list[Any] = await self.mass.cache.get(
            key=asin, provider=self.provider_instance, category=CACHE_CATEGORY_CHAPTERS, default=[]
        )

        if not chapters_data:
            try:
                response = await self._call_api(
                    f"content/{asin}/metadata",
                    response_groups="chapter_info, always-returned, content_reference, content_url",
                    chapter_titles_type="Flat",
                )

                if not response:
                    self.logger.warning("Failed to get metadata for ASIN %s", asin)
                    return []

                content_metadata = response.get("content_metadata")
                if not content_metadata:
                    self.logger.warning("No content_metadata for ASIN %s", asin)
                    return []

                chapter_info = content_metadata.get("chapter_info")
                if not chapter_info:
                    self.logger.warning("No chapter_info for ASIN %s", asin)
                    return []

                chapters_data = chapter_info.get("chapters") or []

                await self.mass.cache.set(
                    key=asin,
                    data=chapters_data,
                    provider=self.provider_instance,
                    category=CACHE_CATEGORY_CHAPTERS,
                )
            except (ProviderUnavailableError, RateLimited, AttributeError) as exc:
                self.logger.error("Error fetching chapters for ASIN %s: %s", asin, exc)
                chapters_data = []

        return chapters_data

    @staticmethod
    def _parse_audible_timestamp(raw_ts: Any) -> datetime | None:
        """
        Parse an Audible timestamp value into a timezone-aware datetime.

        :param raw_ts: The raw timestamp value from the Audible annotation payload.
        """
        if not raw_ts or isinstance(raw_ts, bool):
            return None
        try:
            if isinstance(raw_ts, int | float) or (
                isinstance(raw_ts, str) and len(raw_ts) >= 10 and raw_ts.isdecimal()
            ):
                epoch = float(raw_ts)
                return from_utc_timestamp(epoch / 1000 if epoch >= 1e12 else epoch)
            parsed = from_iso_string(str(raw_ts))
        except ValueError, TypeError, OverflowError, OSError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    @staticmethod
    def _last_position_annotations(response: Any) -> list[Any]:
        annotations = (
            response.get("asin_last_position_heard_annots") if isinstance(response, dict) else None
        )
        return annotations if isinstance(annotations, list) else []

    @classmethod
    def _parse_last_position(cls, annotation: dict[str, Any]) -> LastPosition | None:
        last_position = annotation.get("last_position_heard")
        if not isinstance(last_position, dict):
            return None
        raw_position = last_position.get("position_ms", 0)
        if isinstance(raw_position, bool) or not isinstance(raw_position, str | int | float):
            return None
        try:
            position_ms = int(raw_position)
        except ValueError, OverflowError:
            return None
        if position_ms < 0:
            return None
        for field in ("last_updated", "reported_time", "last_updated_time", "timestamp"):
            for source in (last_position, annotation):
                if (timestamp := cls._parse_audible_timestamp(source.get(field))) is not None:
                    return LastPosition(position_ms, timestamp)
        return LastPosition(position_ms, None)

    async def _fetch_last_position(self, asin: str) -> LastPosition | None:
        """
        Fetch the last-heard position for a single ASIN from Audible.

        :param asin: The audiobook ASIN to query.
        """
        response = await self._call_api("annotations/lastpositions", asins=asin)
        return self._parse_last_positions(response, await self._get_progress_resets()).get(asin)

    @with_request_priority(RequestPriority.LOW)
    async def _fetch_last_positions(
        self, asins: Sequence[str], resets: dict[str, float]
    ) -> dict[str, LastPosition]:
        """
        Fetch the last-heard positions of many audiobooks, without those Audible did not answer.

        :param asins: The audiobook ASINs to query.
        :param resets: When each audiobook was marked as unplayed in Music Assistant.
        """
        positions: dict[str, LastPosition] = {}
        for batch in batched(asins, LAST_POSITIONS_BATCH_SIZE, strict=False):
            try:
                response = await self._request(
                    "get", "annotations/lastpositions", asins=",".join(batch)
                )
            except (audible.exceptions.RequestError, RetriesExhausted, RateLimited) as exc:
                # the next sync asks again, more requests now would likely fail too
                self.logger.warning("Could not fetch all Audible listening positions: %s", exc)
                break
            positions |= self._parse_last_positions(response, resets)
        return positions

    async def _remember_time(self, asin: str, category: int, timestamp: float) -> None:
        await self.mass.cache.set(
            key=asin,
            data=timestamp,
            provider=self.provider_instance,
            category=category,
            expiration=PROGRESS_STATE_EXPIRATION,
            persistent=True,
        )

    async def _get_progress_resets(self) -> dict[str, float]:
        """Return when each audiobook was marked as unplayed in Music Assistant."""
        return await self.mass.cache.get_all(
            provider=self.provider_instance, category=CACHE_CATEGORY_PROGRESS_RESET
        )

    def _parse_last_positions(
        self, response: Any, resets: dict[str, float]
    ) -> dict[str, LastPosition]:
        """
        Parse the last-heard positions per ASIN, without those from before a reset.

        :param response: The lastpositions response of the Audible API.
        :param resets: When each audiobook was marked as unplayed in Music Assistant.
        """
        positions: dict[str, LastPosition] = {}
        for annotation in self._last_position_annotations(response):
            if not isinstance(annotation, dict) or not (asin := annotation.get("asin")):
                continue
            if (position := self._parse_last_position(annotation)) is None:
                continue
            if (reset := resets.get(asin)) and (
                not position.position_ms
                or position.timestamp is None
                or position.timestamp.timestamp() <= reset
            ):
                continue
            positions[asin] = position
        return positions

    @staticmethod
    def _set_progress(
        book: Audiobook,
        last_position: LastPosition,
        *,
        finished: bool,
        finish_time: float | None,
    ) -> None:
        """
        Set the played state or resume position of an audiobook.

        :param book: The audiobook to update.
        :param last_position: The last heard position on Audible.
        :param finished: Whether Audible lists the audiobook as finished.
        :param finish_time: When the finished audiobook was last heard, None if newly finished.
        """
        position = last_position.position_ms / 1000
        if finished:
            # Audible may keep the finished state during a second listen
            finished = not (
                finish_time is not None
                and last_position.timestamp is not None
                and last_position.timestamp.timestamp() > finish_time
                and 0 < position < book.duration * FINISHED_MIN_SHARE
            )
        else:
            finished = 0 < book.duration - END_MARGIN_SECONDS <= position
        if finished:
            book.fully_played = True
        elif position or last_position.timestamp:
            book.fully_played = False
            book.resume_position_ms = last_position.position_ms
        book.resume_position_timestamp = last_position.timestamp

    async def _call_api(self, path: str, **kwargs: Any) -> Any:
        response = None
        use_cache = kwargs.pop("use_cache", False)
        params_str = json.dumps(kwargs, sort_keys=True)
        params_hash = hashlib.md5(params_str.encode()).hexdigest()
        cache_key_with_params = f"{path}:{params_hash}"
        if use_cache:
            response = await self.mass.cache.get(
                key=cache_key_with_params,
                provider=self.provider_instance,
                category=CACHE_CATEGORY_API,
            )
        if not response:
            try:
                response = await self._request("get", path, **kwargs)
            except (audible.exceptions.RequestError, RetriesExhausted) as exc:
                raise ProviderUnavailableError(
                    f"Audible API request failed for '{path}': {exc}"
                ) from exc
            await self.mass.cache.set(
                key=cache_key_with_params, provider=self.provider_instance, data=response
            )
        return response

    async def _add_author_details(self, artist: Artist, asin: str) -> None:
        """Add the picture and biography Audible has of an author."""
        response = await self._call_api(
            f"catalog/contributors/{asin}",
            use_cache=True,
            locale=self.mass.metadata.locale.replace("_", "-"),
        )
        author = response.get("contributor") or {}
        if image_url := author.get("profile_image_url"):
            artist.metadata.add_image(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=image_url,
                    provider=self.provider_instance,
                    remotely_accessible=True,
                )
            )
        if biography := author.get("bio"):
            artist.metadata.description = _html_to_txt(biography)
            artist.metadata.description_language = self.mass.metadata.preferred_language

    def _create_artist(self, name: str, artist_type: ArtistType, asin: str | None = None) -> Artist:
        """Create the artist for an author or narrator."""
        # Audible has no id for narrators and only for some authors
        artist_id = f"{artist_type.value}:{name}"
        return Artist(
            item_id=artist_id,
            provider=self.provider_instance,
            name=name,
            sort_name=name,
            artist_type=artist_type,
            provider_mappings={
                ProviderMapping(
                    item_id=artist_id,
                    provider_domain=self.provider_domain,
                    provider_instance=self.provider_instance,
                    details=asin,
                )
            },
        )

    def _create_images(self, image_path: str | None) -> list[MediaItemImage]:
        """Create image objects if image path exists."""
        images: list[MediaItemImage] = []
        if image_path:
            images.append(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=image_path,
                    provider=self.provider_instance,
                    remotely_accessible=True,
                )
            )
            images.append(
                MediaItemImage(
                    type=ImageType.CLEARART,
                    path=image_path,
                    provider=self.provider_instance,
                    remotely_accessible=True,
                )
            )
        return images

    def _parse_chapter_data(self, chapter_data: dict[str, Any], index: int) -> MediaItemChapter:
        """Parse chapter data into MediaItemChapter object."""
        try:
            start = int(chapter_data.get("start_offset_sec", 0))
        except TypeError, ValueError:
            start = 0

        try:
            length = int(chapter_data.get("length_ms", 0)) / 1000
        except TypeError, ValueError:
            length = 0

        raw_title = chapter_data.get("title")
        chapter_title: str
        if raw_title is None:
            chapter_title = f"Chapter {index + 1}"
        elif isinstance(raw_title, str):
            chapter_title = raw_title
        else:
            chapter_title = str(raw_title)

        return MediaItemChapter(position=index, name=chapter_title, start=start, end=start + length)

    def _parse_audiobook(self, audiobook_data: dict[str, Any] | None) -> Audiobook:
        """
        Parse audiobook data from API response.

        NOTE: This is a pure parser - no API calls allowed here.
        Chapters and resume position are fetched lazily when needed.
        """
        if audiobook_data is None:
            self.logger.error("Received None audiobook_data in _parse_audiobook")
            raise MediaNotFoundError("Audiobook data not found")

        asin = audiobook_data.get("asin", "")
        title = audiobook_data.get("title", "")

        # Parse authors and narrators
        narrators = [
            self._create_artist(name, ArtistType.NARRATOR)
            for name in _parse_contributors(audiobook_data.get("narrators"))
        ]
        authors = [
            self._create_artist(name, ArtistType.AUTHOR, asin)
            for name, asin in _parse_contributors(audiobook_data.get("authors")).items()
        ]

        # Get duration from runtime_length_min (provided by 'media' response group)
        # Chapters are fetched lazily when streaming, not during library sync
        runtime_minutes = audiobook_data.get("runtime_length_min", 0)
        duration = runtime_minutes * 60 if runtime_minutes else 0

        # Create audiobook object
        book = Audiobook(
            item_id=asin,
            provider=self.provider_instance,
            name=title,
            duration=duration,
            provider_mappings={
                ProviderMapping(
                    item_id=asin,
                    provider_domain=self.provider_domain,
                    provider_instance=self.provider_instance,
                )
            },
            publisher=audiobook_data.get("publisher_name"),
            authors=UniqueList(authors),
            narrators=UniqueList(narrators),
        )

        # Set metadata
        book.metadata.copyright = audiobook_data.get("copyright")
        for field in ("extended_product_description", "publisher_summary", "merchandising_summary"):
            raw = audiobook_data.get(field)
            if isinstance(raw, str) and (description := _html_to_txt(raw).strip()):
                book.metadata.description = description
                break
        book.metadata.languages = UniqueList([audiobook_data.get("language") or ""])
        # a book without a series has no series key, one without a volume number an empty sequence
        book.metadata.collections = UniqueList(
            MediaItemCollection(title=series["title"], sequence=series.get("sequence") or None)
            for series in audiobook_data.get("series") or []
        )
        if release_date := audiobook_data.get("release_date"):
            with suppress(ValueError):
                parsed_date = datetime.strptime(release_date, "%Y-%m-%d").astimezone(UTC)
                book.metadata.release_date = parsed_date

        # Set review if available
        reviews = audiobook_data.get("editorial_reviews", [])
        if reviews and reviews[0]:
            book.metadata.review = _html_to_txt(str(reviews[0]))

        # Set genres
        book.metadata.genres = {
            genre.replace("_", " ") for genre in (audiobook_data.get("platinum_keywords") or [])
        }

        # Add images
        image_path = (audiobook_data.get("product_images") or {}).get("500")
        book.metadata.images = UniqueList(self._create_images(image_path))

        # Chapters are not fetched during parsing - they are fetched lazily when streaming
        # This avoids N+1 API calls during library sync

        return book

    async def _process_podcast_item(self, podcast_data: dict[str, Any]) -> Podcast | None:
        """Process a single podcast item from the library."""
        asin = str(podcast_data.get("asin", ""))
        cached_podcast = None
        if asin:
            cached_podcast = await self.mass.cache.get(
                key=asin,
                provider=self.provider_instance,
                category=CACHE_CATEGORY_PODCAST,
                default=None,
            )

        try:
            if cached_podcast is not None:
                return self._parse_podcast(cached_podcast)
            return self._parse_podcast(podcast_data)
        except (MediaNotFoundError, AttributeError, KeyError, TypeError, ValueError) as exc:
            self.provider.report_skipped_sync_item(MediaType.PODCAST, asin or None, exc)
            return None

    def _parse_podcast(self, podcast_data: dict[str, Any] | None) -> Podcast:
        """
        Parse podcast data from API response.

        :param podcast_data: Raw podcast data from the Audible API.
        """
        if podcast_data is None:
            self.logger.error("Received None podcast_data in _parse_podcast")
            raise MediaNotFoundError("Podcast data not found")

        asin = podcast_data.get("asin", "")
        title = podcast_data.get("title", "")
        publisher = podcast_data.get("publisher_name", "")

        # Create podcast object
        podcast = Podcast(
            item_id=asin,
            provider=self.provider_instance,
            name=title,
            publisher=publisher,
            provider_mappings={
                ProviderMapping(
                    item_id=asin,
                    provider_domain=self.provider_domain,
                    provider_instance=self.provider_instance,
                )
            },
        )

        # Set metadata
        podcast.metadata.description = _html_to_txt(
            str(
                podcast_data.get("publisher_summary", "")
                or podcast_data.get("extended_product_description", "")
            )
        )
        podcast.metadata.languages = UniqueList([podcast_data.get("language") or ""])

        # Set genres
        podcast.metadata.genres = {
            genre.replace("_", " ") for genre in (podcast_data.get("platinum_keywords") or [])
        } or {DEFAULT_AUDIOBOOK_PODCAST_GENRE}

        # Add images
        image_path = (podcast_data.get("product_images") or {}).get("500")
        podcast.metadata.images = UniqueList(self._create_images(image_path))

        return podcast

    def _parse_podcast_episode(
        self,
        episode_data: dict[str, Any] | None,
        podcast: Podcast | None,
        position: int,
    ) -> PodcastEpisode:
        """
        Parse podcast episode data from API response.

        :param episode_data: Raw episode data from the Audible API.
        :param podcast: Parent podcast object (optional).
        :param position: Position/index of the episode in the podcast.
        """
        if episode_data is None:
            self.logger.error("Received None episode_data in _parse_podcast_episode")
            raise MediaNotFoundError("Podcast episode data not found")

        asin = episode_data.get("asin", "")
        title = episode_data.get("title", "")

        # Get duration from runtime_length_min
        runtime_minutes = episode_data.get("runtime_length_min", 0)
        duration = runtime_minutes * 60 if runtime_minutes else 0

        # Create podcast reference - use Podcast object or create ItemMapping
        podcast_ref: Podcast | ItemMapping
        if podcast is not None:
            podcast_ref = podcast
        else:
            # Try to get parent_asin from relationships for ItemMapping
            parent_asin = ""
            relationships = episode_data.get("relationships", [])
            for rel in relationships:
                if rel.get("relationship_type") == "parent":
                    parent_asin = rel.get("asin", "")
                    break

            if not parent_asin:
                self.logger.warning(
                    "No parent_asin found for podcast episode %s; parent podcast is unknown",
                    asin,
                )

            podcast_ref = ItemMapping(
                item_id=parent_asin or "",
                provider=self.provider_instance,
                name="Unknown Podcast",
                media_type=MediaType.PODCAST,
            )

        # Create episode object
        episode = PodcastEpisode(
            item_id=asin,
            provider=self.provider_instance,
            name=title,
            duration=duration,
            position=position,
            podcast=podcast_ref,
            provider_mappings={
                ProviderMapping(
                    item_id=asin,
                    provider_domain=self.provider_domain,
                    provider_instance=self.provider_instance,
                )
            },
        )

        # Set metadata
        episode.metadata.description = _html_to_txt(
            str(
                episode_data.get("publisher_summary", "")
                or episode_data.get("extended_product_description", "")
            )
        )

        if publication_datetime := episode_data.get("publication_datetime"):
            with suppress(TypeError, ValueError):
                episode.metadata.release_date = from_iso_string(publication_datetime)

        # Add images
        image_path = (episode_data.get("product_images") or {}).get("500")
        episode.metadata.images = UniqueList(self._create_images(image_path))

        return episode

    @throttle_with_retries
    async def _request(self, /, method: str, path: str, **kwargs: Any) -> Any:
        """
        Send a request to the Audible API within the rate limit of the provider.

        :param method: The HTTP method of the request: get, post or put.
        :param path: The API path to request.
        :param kwargs: Further arguments for the Audible client, such as query params or body.
        :raises RetriesExhausted: When Audible keeps rate limiting the account.
        """
        try:
            return await getattr(self.client, method)(path, **kwargs)
        except audible.exceptions.RatelimitError as err:
            raise RateLimited(
                "Audible rate limit",
                backoff_time=parse_retry_after(err.response.headers.get("Retry-After")),
            ) from err


def _parse_contributors(contributors: list[dict[str, Any]] | None) -> dict[str, str | None]:
    """
    Return the ASINs of authors or narrators by name, without translators and the like.

    :param contributors: The "authors" or "narrators" entries of an audiobook.
    """
    asins = {x["name"]: x.get("asin") for x in contributors or [] if x.get("name")}
    # a book that only lists such contributors keeps them
    return {
        name: asin for name, asin in asins.items() if not CONTRIBUTOR_ROLE_SEPARATOR.search(name)
    } or asins


def _html_to_txt(html_text: str) -> str:
    txt = html.unescape(html_text)
    tags = re.findall("<[^>]+>", txt)
    for tag in tags:
        txt = txt.replace(tag, "")
    return txt


async def audible_get_auth_info(locale: str) -> tuple[str, str, str]:
    """
    Generate the login URL and auth info for Audible OAuth flow.

    :param locale: The locale string (e.g., 'us', 'uk', 'de').
    :return: Tuple of (code_verifier, oauth_url, serial).
    """
    locale_obj = audible.localization.Locale(locale)
    code_verifier = await asyncio.to_thread(audible.login.create_code_verifier)
    oauth_url, serial = await asyncio.to_thread(
        audible.login.build_oauth_url,
        country_code=locale_obj.country_code,
        domain=locale_obj.domain,
        market_place_id=locale_obj.market_place_id,
        code_verifier=code_verifier,
        with_username=False,
    )

    return code_verifier.decode(), oauth_url, serial


async def audible_custom_login(
    code_verifier: str, response_url: str, serial: str, locale: str
) -> audible.Authenticator:
    """
    Complete the authentication using the code_verifier, response_url, and serial.

    :param code_verifier: The code verifier string used in OAuth flow.
    :param response_url: The response URL containing the authorization code.
    :param serial: The device serial number.
    :param locale: The locale string.
    :return: Audible Authenticator object.
    :raises LoginFailed: If authorization code is not found in the URL.
    """
    logger = logging.getLogger("audible_helper")
    auth = audible.Authenticator()
    auth.locale = audible.localization.Locale(locale)

    response_url_parsed = urlparse(response_url)
    parsed_qs = parse_qs(response_url_parsed.query)

    # Try multiple parameter names for authorization code
    # Audible may use different parameter names depending on the flow
    authorization_code = None
    for param_name in ["openid.oa2.authorization_code", "authorization_code", "code"]:
        if codes := parsed_qs.get(param_name):
            authorization_code = codes[0]
            logger.debug("Found authorization code in parameter: %s", param_name)
            break

    if not authorization_code:
        available_params = list(parsed_qs.keys())
        raise LoginFailed(
            f"Authorization code not found in URL. "
            f"Expected 'openid.oa2.authorization_code' but found parameters: {available_params}"
        )

    registration_data = await asyncio.to_thread(
        audible.register.register,
        authorization_code=authorization_code,
        code_verifier=code_verifier.encode(),
        domain=auth.locale.domain,
        serial=serial,
    )
    auth._update_attrs(**registration_data)

    # Log what auth methods are available after registration
    if auth.adp_token and auth.device_private_key:
        logger.info("Registration successful with signing auth (stable)")
    else:
        logger.warning("Registration successful but signing auth not available")

    return auth


async def check_file_exists(path: str | PathLike[str]) -> bool:
    """Async file exists check."""
    return await asyncio.to_thread(os.path.exists, path)


async def remove_file(path: str | PathLike[str]) -> None:
    """Async file delete."""
    await asyncio.to_thread(os.remove, path)
