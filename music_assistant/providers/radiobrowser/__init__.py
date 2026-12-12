"""RadioBrowser musicprovider support for MusicAssistant."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Final

from aiohttp import ClientResponseError, hdrs
from music_assistant_models.enums import (
    ContentType,
    ImageType,
    LinkType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    MediaItemImage,
    MediaItemLink,
    MediaItemType,
    ProviderMapping,
    Radio,
    SearchResults,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails
from radios import (
    FilterBy,
    Order,
    RadioBrowser,
    RadioBrowserConnectionError,
    RadioBrowserError,
    Station,
)

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)
from music_assistant.models.music_provider import MusicProvider

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.BROWSE,
}

# the library's default timeout of a request
REQUEST_TIMEOUT: Final = 8
# while the provider proxy is active, the timeout covers the proxy and the direct call that
# follows when the proxy fails: the proxy's own 15 s, then the library's default
PROXIED_REQUEST_TIMEOUT: Final = 23

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return RadioBrowserProvider(mass, manifest, config, SUPPORTED_FEATURES)


class RadioBrowserProvider(MusicProvider):
    """Provider implementation for RadioBrowser."""

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return ()

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        # radio-browser.info names no rate limit, so keep to a polite pace of our own
        self.throttler = ThrottlerManager(
            rate_limit=10, period=5, retry_attempts=3, initial_backoff=2
        )
        self.radios = _RadioBrowserClient(
            session=self.mass.http_session,
            user_agent=MASS_USER_AGENT,
            request_timeout=(
                PROXIED_REQUEST_TIMEOUT if self.mass.provider_proxy.active else REQUEST_TIMEOUT
            ),
        )
        try:
            await self._call_api(self.radios.stats)
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"RadioBrowser API unavailable: {err}") from err

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 10
    ) -> SearchResults:
        """Perform search on musicprovider."""
        result = SearchResults()
        if MediaType.RADIO not in media_types:
            return result

        try:
            searchresult = await self._call_api(
                lambda: self.radios.search(name=search_query, limit=limit)
            )
            result.radio = [await self._parse_radio(item) for item in searchresult]
        except RadioBrowserError as err:
            self.logger.warning("RadioBrowser search failed for query '%s': %s", search_query, err)

        return result

    async def browse(self, path: str) -> Sequence[MediaItemType | BrowseFolder]:
        """Browse this provider's items."""
        path_parts = [] if "://" not in path else path.split("://")[1].split("/")

        subpath = path_parts[0] if len(path_parts) > 0 else ""
        subsubpath = path_parts[1] if len(path_parts) > 1 else ""
        subsubsubpath = path_parts[2] if len(path_parts) > 2 else ""

        if not subpath:
            return [
                BrowseFolder(
                    item_id="popularity",
                    provider=self.domain,
                    path=path + "popularity",
                    name="",
                    translation_key="radiobrowser_by_popularity",
                ),
                BrowseFolder(
                    item_id="category",
                    provider=self.domain,
                    path=path + "category",
                    name="",
                    translation_key="radiobrowser_by_category",
                ),
            ]

        if subpath == "popularity":
            if not subsubpath:
                return [
                    BrowseFolder(
                        item_id="popular",
                        provider=self.domain,
                        path=path + "/popular",
                        name="",
                        translation_key="radiobrowser_by_clicks",
                    ),
                    BrowseFolder(
                        item_id="votes",
                        provider=self.domain,
                        path=path + "/votes",
                        name="",
                        translation_key="radiobrowser_by_votes",
                    ),
                ]

            if subsubpath == "popular":
                return await self.get_by_popularity()

            if subsubpath == "votes":
                return await self.get_by_votes()

        if subpath == "category":
            if not subsubpath:
                return [
                    BrowseFolder(
                        item_id="country",
                        provider=self.domain,
                        path=path + "/country",
                        name="",
                        translation_key="radiobrowser_by_country",
                    ),
                    BrowseFolder(
                        item_id="language",
                        provider=self.domain,
                        path=path + "/language",
                        name="",
                        translation_key="radiobrowser_by_language",
                    ),
                    BrowseFolder(
                        item_id="tag",
                        provider=self.domain,
                        path=path + "/tag",
                        name="",
                        translation_key="radiobrowser_by_tag",
                    ),
                ]

            if subsubpath == "country":
                if subsubsubpath:
                    return await self.get_by_country(subsubsubpath)
                return await self.get_country_folders(path)

            if subsubpath == "language":
                if subsubsubpath:
                    return await self.get_by_language(subsubsubpath)
                return await self.get_language_folders(path)

            if subsubpath == "tag":
                if subsubsubpath:
                    return await self.get_by_tag(subsubsubpath)
                return await self.get_tag_folders(path)

        return []

    @use_cache(3600 * 6)  # Cache for 6 hours
    async def get_by_popularity(self) -> Sequence[Radio]:
        """Get radio stations by popularity."""
        try:
            stations = await self._call_api(
                lambda: self.radios.stations(
                    hide_broken=True,
                    limit=1000,
                    order=Order.CLICK_COUNT,
                    reverse=True,
                )
            )
            return [await self._parse_radio(station) for station in stations]
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"Failed to fetch popular stations: {err}") from err

    @use_cache(3600 * 6)  # Cache for 6 hours
    async def get_by_votes(self) -> Sequence[Radio]:
        """Get radio stations by votes."""
        try:
            stations = await self._call_api(
                lambda: self.radios.stations(
                    hide_broken=True,
                    limit=1000,
                    order=Order.VOTES,
                    reverse=True,
                )
            )
            return [await self._parse_radio(station) for station in stations]
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"Failed to fetch stations by votes: {err}") from err

    @use_cache(3600 * 24 * 7)  # Cache for 7 days
    async def get_country_folders(self, base_path: str) -> list[BrowseFolder]:
        """Get a list of country names as BrowseFolder."""
        try:
            countries = await self._call_api(
                lambda: self.radios.countries(order=Order.NAME, hide_broken=True, limit=1000)
            )
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"Failed to fetch countries: {err}") from err

        items: list[BrowseFolder] = []
        for country in countries:
            folder = BrowseFolder(
                item_id=country.code.lower(),
                provider=self.domain,
                path=base_path + "/" + country.code.lower(),
                name=country.name,
            )
            if country.favicon and country.favicon.strip():
                folder.image = MediaItemImage(
                    type=ImageType.THUMB,
                    path=country.favicon,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            items.append(folder)
        return items

    @use_cache(3600 * 24 * 7)  # Cache for 7 days
    async def get_language_folders(self, base_path: str) -> list[BrowseFolder]:
        """Get a list of language names as BrowseFolder."""
        try:
            languages = await self._call_api(
                lambda: self.radios.languages(
                    order=Order.STATION_COUNT, reverse=True, hide_broken=True, limit=1000
                )
            )
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"Failed to fetch languages: {err}") from err

        return [
            BrowseFolder(
                item_id=language.name,
                provider=self.domain,
                path=base_path + "/" + language.name,
                name=language.name,
            )
            for language in languages
        ]

    @use_cache(3600 * 24 * 7)  # Cache for 7 days
    async def get_tag_folders(self, base_path: str) -> list[BrowseFolder]:
        """Get a list of tag names as BrowseFolder."""
        try:
            tags = await self._call_api(
                lambda: self.radios.tags(
                    hide_broken=True,
                    order=Order.STATION_COUNT,
                    reverse=True,
                    limit=100,
                )
            )
        except RadioBrowserError as err:
            raise ProviderUnavailableError(f"Failed to fetch tags: {err}") from err

        tags.sort(key=lambda tag: tag.name)
        return [
            BrowseFolder(
                item_id=tag.name,
                provider=self.domain,
                path=base_path + "/" + tag.name,
                name=tag.name.title(),
            )
            for tag in tags
        ]

    @use_cache(3600 * 24)  # Cache for 1 day
    async def get_by_country(self, country_code: str) -> list[Radio]:
        """Get radio stations by country."""
        try:
            stations = await self._call_api(
                lambda: self.radios.stations(
                    filter_by=FilterBy.COUNTRY_CODE_EXACT,
                    filter_term=country_code,
                    hide_broken=True,
                    limit=1000,
                    order=Order.CLICK_COUNT,
                    reverse=True,
                )
            )
            return [await self._parse_radio(station) for station in stations]
        except RadioBrowserError as err:
            raise ProviderUnavailableError(
                f"Failed to fetch stations for country {country_code}: {err}"
            ) from err

    @use_cache(3600 * 24)  # Cache for 1 day
    async def get_by_language(self, language: str) -> list[Radio]:
        """Get radio stations by language."""
        try:
            stations = await self._call_api(
                lambda: self.radios.stations(
                    filter_by=FilterBy.LANGUAGE_EXACT,
                    filter_term=language,
                    hide_broken=True,
                    limit=1000,
                    order=Order.CLICK_COUNT,
                    reverse=True,
                )
            )
            return [await self._parse_radio(station) for station in stations]
        except RadioBrowserError as err:
            raise ProviderUnavailableError(
                f"Failed to fetch stations for language {language}: {err}"
            ) from err

    @use_cache(3600 * 24)  # Cache for 1 day
    async def get_by_tag(self, tag: str) -> list[Radio]:
        """Get radio stations by tag."""
        try:
            stations = await self._call_api(
                lambda: self.radios.stations(
                    filter_by=FilterBy.TAG_EXACT,
                    filter_term=tag,
                    hide_broken=True,
                    limit=1000,
                    order=Order.CLICK_COUNT,
                    reverse=True,
                )
            )
            return [await self._parse_radio(station) for station in stations]
        except RadioBrowserError as err:
            raise ProviderUnavailableError(
                f"Failed to fetch stations for tag {tag}: {err}"
            ) from err

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get radio station details."""
        try:
            radio = await self._call_api(lambda: self.radios.station(uuid=prov_radio_id))
            if not radio:
                raise MediaNotFoundError(f"Radio station {prov_radio_id} not found")
            return await self._parse_radio(radio)
        except RadioBrowserError as err:
            raise ProviderUnavailableError(
                f"Failed to fetch radio station {prov_radio_id}: {err}"
            ) from err

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a radio station."""
        try:
            stream = await self._call_api(lambda: self.radios.station(uuid=item_id))
            if not stream:
                raise MediaNotFoundError(f"Radio station {item_id} not found")

            await self._call_api(lambda: self.radios.station_click(uuid=item_id))

            stream_url = stream.url_resolved or stream.url
            if not stream_url:
                raise MediaNotFoundError(f"Radio station {item_id} has no stream URL")

            return StreamDetails(
                provider=self.domain,
                item_id=item_id,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(stream.codec),
                    bit_rate=stream.bitrate or None,
                ),
                media_type=MediaType.RADIO,
                stream_type=StreamType.HTTP,
                path=stream_url,
                can_seek=False,
                allow_seek=False,
            )
        except RadioBrowserError as err:
            raise ProviderUnavailableError(
                f"Failed to get stream details for {item_id}: {err}"
            ) from err

    @throttle_with_retries
    async def _call_api[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """
        Send a request to radio-browser.info through the radios library, at the provider's pace.

        :param request: The library call that sends the request.
        :raises RetriesExhausted: When radio-browser.info keeps failing the request, or asks
            to wait.
        """
        try:
            return await request()
        except RadioBrowserConnectionError as err:
            # the library wraps every failure, an error status included, in its own error
            cause = err.__cause__
            if isinstance(cause, ClientResponseError) and cause.status == 429:
                retry_after = cause.headers.get(hdrs.RETRY_AFTER) if cause.headers else None
                raise RateLimited(
                    "RadioBrowser rate limit", backoff_time=parse_retry_after(retry_after)
                ) from err
            if isinstance(cause, ClientResponseError) and cause.status < 500:
                # any other refusal, which a retry would only repeat
                raise
            raise ResourceTemporarilyUnavailable(f"RadioBrowser unavailable: {err}") from err

    async def _parse_radio(self, radio_obj: Station) -> Radio:
        """Parse Radio object from json obj returned from api."""
        radio = Radio(
            item_id=radio_obj.uuid,
            provider=self.domain,
            name=radio_obj.name,
            provider_mappings={
                ProviderMapping(
                    item_id=radio_obj.uuid,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )
        radio.metadata.popularity = radio_obj.click_count
        if radio_obj.homepage:
            radio.metadata.links = {MediaItemLink(type=LinkType.WEBSITE, url=radio_obj.homepage)}
        if radio_obj.favicon:
            radio.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=radio_obj.favicon,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return radio


class _RadioBrowserClient(RadioBrowser):
    """Client of radio-browser.info that leaves retrying a request to the provider's throttler."""

    # the library's own retry resends a request within one throttler slot, also after a 429
    _request = inspect.unwrap(RadioBrowser._request)
