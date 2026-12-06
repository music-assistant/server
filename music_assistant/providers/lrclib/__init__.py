"""
The LRCLIB Metadata provider for Music Assistant.

Used for retrieval of synchronized lyrics.
"""

from __future__ import annotations

import asyncio
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any, cast

from aiohttp import ClientError
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ProviderFeature
from music_assistant_models.errors import RateLimited, ResourceTemporarilyUnavailable
from music_assistant_models.media_items import MediaItemMetadata, Track

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.provider_proxy import wait_for_background_share
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)
from music_assistant.models.metadata_provider import MetadataProvider
from music_assistant.providers.lrclib.lyricsfile import parse_lyricsfile

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.TRACK_METADATA,
    ProviderFeature.LYRICS,
}

CONF_API_URL = "api_url"
DEFAULT_API_URL = "https://lrclib.net/api"


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return LrclibProvider(mass, manifest, config, SUPPORTED_FEATURES)


class LrclibProvider(MetadataProvider):
    """LRCLIB provider for handling synchronized lyrics."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            ConfigEntry(
                key=CONF_API_URL,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_API_URL,
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        # Get the API URL from config
        self.api_url = self.config.get_value(CONF_API_URL)

        # Only use strict throttling if using the default API
        # Background scans get a single attempt: metadata enrichment retries the track later.
        if self.api_url == DEFAULT_API_URL:
            self.throttler = ThrottlerManager(
                rate_limit=1, period=30, low_priority_retry_attempts=1
            )
            self.logger.debug("Using default API with standard throttling (1 request per 30s)")
        else:
            # Less strict throttling for custom API endpoint
            self.throttler = ThrottlerManager(rate_limit=1, period=1, low_priority_retry_attempts=1)
            self.logger.debug(
                "Using custom API endpoint: %s (throttling at 1 request per second)", self.api_url
            )

    async def get_track_metadata(self, track: Track) -> MediaItemMetadata | None:
        """Retrieve synchronized lyrics for a track."""
        if track.metadata and (track.metadata.lrc_lyrics or track.metadata.word_lyrics):
            self.logger.debug(
                "Synchronized lyrics already exist for %s, skipping LRCLIB lookup for this track.",
                track.name,
            )
            return None

        if not track.artists:
            self.logger.info("Skipping lyrics lookup for %s: No artist information", track.name)
            return None

        artist_name = track.artists[0].name
        album_name = track.album.name if track.album else ""

        duration = round(track.duration or 0)

        if not duration:
            self.logger.info("Skipping lyrics lookup for %s: No duration information", track.name)
            return None

        self.logger.debug(
            "Fetching synchronized lyrics for %s by %s (%s) on lrclib.net",
            track.name,
            artist_name,
            album_name,
        )

        search_params = {
            "track_name": track.name,
            "artist_name": artist_name,
            "album_name": album_name,
            "duration": duration,
        }

        self.logger.debug("Searching lyrics (sync-ed preferred) with params: %s", search_params)

        if data := await self._get_data(**search_params):
            metadata = MediaItemMetadata()
            if synced_lyrics := data.get("syncedLyrics"):
                metadata.lrc_lyrics = synced_lyrics
            if data.get("hasWordSync") and (lyricsfile := data.get("lyricsfile")):
                if word_lyrics := await asyncio.to_thread(
                    parse_lyricsfile, lyricsfile, self.logger
                ):
                    metadata.word_lyrics = [word_lyrics]
            if metadata.lrc_lyrics or metadata.word_lyrics:
                self.logger.debug("Found synchronized lyrics for %s by %s", track.name, artist_name)
                return metadata

            self.logger.debug(
                "No synchronized lyrics found for %s by %s with album name %s and with a "
                "duration within 2 secs of %s",
                track.name,
                artist_name,
                album_name,
                duration,
            )

            plain_lyrics = data.get("plainLyrics")

            if plain_lyrics:
                metadata = MediaItemMetadata()
                metadata.lyrics = plain_lyrics

                self.logger.debug("Found plain lyrics for %s by %s", track.name, artist_name)
                return metadata
            self.logger.info(
                "No lyrics found for %s by %s with album name %s and with a "
                "duration within 2 secs of %s",
                track.name,
                artist_name,
                album_name,
                duration,
            )
        return None

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    @throttle_with_retries
    @wait_for_background_share
    async def _get_data(self, /, **params: Any) -> dict[str, Any] | None:
        """Get data from LRCLib API with throttling and retries."""
        headers = {"User-Agent": MASS_USER_AGENT}
        try:
            async with self.mass.http_session.get(
                f"{self.api_url}/get", params=params, headers=headers
            ) as response:
                # 204/404 mean there are genuinely no lyrics for this track
                if response.status in (204, 404):
                    return None
                if response.status == 429:
                    raise RateLimited(
                        "LRCLIB rate limit",
                        backoff_time=parse_retry_after(response.headers.get("Retry-After")),
                    )
                response.raise_for_status()
                return cast("dict[str, Any]", await response.json())
        except (ClientError, TimeoutError, JSONDecodeError) as err:
            # any other failure (5xx, network, malformed json) is transient — surface it as
            # ResourceTemporarilyUnavailable so callers degrade instead of caching "no lyrics"
            # str() of a bare TimeoutError is empty
            msg = f"LRCLIB request failed: {str(err) or type(err).__name__}"
            raise ResourceTemporarilyUnavailable(msg) from err
