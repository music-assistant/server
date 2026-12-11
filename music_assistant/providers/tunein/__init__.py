"""Tune-In music provider support for MusicAssistant."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from music_assistant_models.enums import (
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import InvalidDataError, LoginFailed, MediaNotFoundError
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    ProviderMapping,
    Radio,
    RecommendationFolder,
    SearchResults,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_USERNAME
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType


API_URL = "https://opml.radiotime.com"
CACHE_CATEGORY_STREAMS = 1
CACHE_CATEGORY_BROWSE_MAP = 2

SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_RADIOS,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.RECOMMENDATIONS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return TuneInProvider(mass, manifest, config, SUPPORTED_FEATURES)


class TuneInProvider(MusicProvider):
    """Provider implementation for Tune In."""

    _throttler: Throttler
    _browse_url_map: dict[str, str]

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return ()

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._throttler = Throttler(rate_limit=1, period=2)
        self._browse_url_map = {}
        username = self.get_setup_value(CONF_USERNAME)
        if not username:
            msg = "Username is invalid"
            raise LoginFailed(msg)
        if isinstance(username, str) and "@" in username:
            self.logger.warning(
                "Email address detected instead of username, "
                "it is advised to use the tunein username instead of email."
            )

    async def browse(self, path: str) -> list[MediaItemType | BrowseFolder]:
        """Browse TuneIn catalog."""
        instance_base = path.split("://", 1)[0] + "://"
        sub_path = path.split("://", 1)[1] if "://" in path else ""

        if not sub_path:
            # top-level: fetch TuneIn catalog root categories
            data = await self.__get_data("Browse.ashx")
            if not data or "body" not in data:
                return []
            result: list[MediaItemType | BrowseFolder] = []
            for item in data["body"]:
                if item.get("type") == "link" and item.get("key") != "podcast":
                    key = self._browse_path_key(item["text"])
                    folder_path = f"{instance_base}{key}"
                    self._browse_url_map[folder_path] = item["URL"]
                    await self.mass.cache.set(
                        key=folder_path,
                        data=item["URL"],
                        provider=self.instance_id,
                        category=CACHE_CATEGORY_BROWSE_MAP,
                    )
                    result.append(
                        BrowseFolder(
                            item_id=item["key"],
                            provider=self.instance_id,
                            path=folder_path,
                            name=item["text"],
                        )
                    )
            return result

        # sub-level: resolve TuneIn URL from map (populated during navigation)
        tunein_url = self._browse_url_map.get(path)
        if not tunein_url:
            # try persistent cache so deep links work after a restart
            tunein_url = await self.mass.cache.get(
                path, provider=self.instance_id, category=CACHE_CATEGORY_BROWSE_MAP
            )
            if tunein_url:
                self._browse_url_map[path] = tunein_url
        if not tunein_url:
            # backward-compat: old paths had the URL-encoded TuneIn URL as sub_path
            if "%3A" in sub_path or sub_path.startswith("http"):
                tunein_url = unquote(sub_path)
            else:
                return []

        data = await self.__get_data(tunein_url, render="json")
        if not data or "body" not in data:
            return []

        result = []
        for item in data["body"]:
            item_type = item.get("type", "")
            if item_type == "audio" and "preset_id" in item:
                result.append(self._parse_radio_lazy(item))
            elif item_type == "link" and item.get("key") != "podcast":
                key = item.get("key") or self._browse_path_key(item["text"])
                folder_path = f"{path}/{key}"
                self._browse_url_map[folder_path] = item["URL"]
                await self.mass.cache.set(
                    key=folder_path,
                    data=item["URL"],
                    provider=self.instance_id,
                    category=CACHE_CATEGORY_BROWSE_MAP,
                )
                result.append(
                    BrowseFolder(
                        item_id=key,
                        provider=self.instance_id,
                        path=folder_path,
                        name=item["text"],
                    )
                )
            elif item.get("children"):
                # inline children group (e.g. "Stations", "Local Stations" on genre pages)
                for child in item["children"]:
                    if child.get("type") == "audio" and "preset_id" in child:
                        result.append(self._parse_radio_lazy(child))
        return result

    async def get_library_radios(self) -> AsyncGenerator[Radio]:
        """Retrieve library/subscribed radio stations from the provider."""
        data = await self.__get_data(
            "Browse.ashx", c="presets", username=self.get_setup_value(CONF_USERNAME)
        )
        if data is None or not isinstance(data.get("body"), list):
            raise InvalidDataError("TuneIn preset response contains no item list")
        async for item in self._parse_library_radio_items(data["body"]):
            yield item

    @use_cache(3600 * 24 * 30)  # Cache for 30 days
    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get radio station details."""
        if not prov_radio_id.startswith("http"):
            if "--" in prov_radio_id:
                # handle this for backwards compatibility
                prov_radio_id = prov_radio_id.split("--", maxsplit=1)[0]
            params = {"c": "composite", "detail": "listing", "id": prov_radio_id}
            result = await self.__get_data("Describe.ashx", **params)
            if result and result.get("body") and result["body"][0].get("children"):
                item = result["body"][0]["children"][0]
                stream_info = await self._get_stream_info(prov_radio_id)
                return self._parse_radio(item, stream_info)
        # fallback - e.g. for handle custom urls ...
        async for radio in self.get_library_radios():
            if radio.item_id == prov_radio_id:
                return radio
        msg = f"Item {prov_radio_id} not found"
        raise MediaNotFoundError(msg)

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this provider's available recommendation rows, without items."""
        return [
            RecommendationFolder(
                item_id="trending",
                provider=self.instance_id,
                name="Trending",
                translation_key="trending_stations",
                enabled_by_default=False,
            )
        ]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if item_id != "trending":
            return UniqueList()
        folder = await self._get_trending_folder()
        if folder is None:
            return UniqueList()
        return folder.items

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get stream details for a radio station."""
        if item_id.startswith("http"):
            # custom url
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=AudioFormat(
                    content_type=ContentType.UNKNOWN,
                ),
                media_type=MediaType.RADIO,
                stream_type=StreamType.HTTP,
                path=item_id,
                allow_seek=False,
                can_seek=False,
            )
        if "--" in item_id:
            # handle this for backwards compatibility
            item_id = item_id.split("--", maxsplit=1)[0]
        # stations move to new stream hosts, so resolve the current url at playback time
        if stream_info := await self._get_stream_info(item_id, refresh=True):
            # assuming here that the streams are sorted by quality (bitrate)
            # and the first one is the best quality
            preferred_stream = stream_info[0]
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                # set contenttype to unknown so ffmpeg can auto detect it
                audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
                media_type=MediaType.RADIO,
                stream_type=StreamType.HTTP,
                path=preferred_stream["url"],
                allow_seek=False,
                can_seek=False,
            )
        msg = f"Unable to retrieve stream details for {item_id}"
        raise MediaNotFoundError(msg)

    @use_cache(3600)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 10
    ) -> SearchResults:
        """Perform search on Tune-in music provider."""
        result = SearchResults()
        if MediaType.RADIO not in media_types:
            return result
        data = await self.__get_data("Search.ashx", query=search_query)
        radios = []
        if data and "body" in data:
            count = 0
            for item in data["body"]:
                if item.get("type") == "audio" and "preset_id" in item:
                    radios.append(self._parse_radio_lazy(item))
                    count += 1
                    if count >= limit:
                        break
        result.radio = radios
        return result

    @use_cache(3600 * 3, base_class=RecommendationFolder)
    async def _get_trending_folder(self) -> RecommendationFolder | None:
        """Get the trending stations row with items, or None if unavailable."""
        data = await self.__get_data("Browse.ashx", c="trending")
        if not data or "body" not in data:
            return None
        all_stations = [
            self._parse_radio_lazy(item)
            for item in data["body"]
            if item.get("type") == "audio" and "preset_id" in item
        ]
        return RecommendationFolder(
            item_id="trending",
            provider=self.instance_id,
            name="Trending",
            translation_key="trending_stations",
            items=UniqueList(random.sample(all_stations, min(20, len(all_stations)))),
        )

    async def _parse_library_radio_items(
        self, items: list[Any], folder: str | None = None
    ) -> AsyncGenerator[Radio]:
        """Parse playable radios from a TuneIn preset list."""
        for item in items:
            if not isinstance(item, dict):
                self.report_skipped_sync_item(
                    MediaType.RADIO,
                    None,
                    InvalidDataError("TuneIn preset listing contains a non-object entry"),
                )
                continue
            item_type = item.get("type", "")
            if "unavailable" in item.get("key", ""):
                continue
            if not item.get("is_available", True):
                continue
            if item_type == "audio":
                preset_id = item.get("preset_id")
                if not isinstance(preset_id, str) or not preset_id:
                    # not a favourite (audio entries are keyed by preset id), so it can never match a
                    # library item; skip it like browse does instead of holding back deletions
                    self.logger.debug("Skipping TuneIn audio entry without preset id: %s", item)
                    continue
                item_text = item.get("text")
                if not isinstance(item_text, str) or not item_text:
                    self.report_skipped_sync_item(
                        MediaType.RADIO,
                        preset_id,
                        InvalidDataError("TuneIn audio preset has no name"),
                    )
                    continue
                # each radio station can have multiple streams add each one as different quality
                stream_info = await self._get_stream_info(preset_id)
                if not stream_info:
                    self.report_skipped_sync_item(
                        MediaType.RADIO,
                        preset_id,
                        InvalidDataError("TuneIn audio preset has no streams"),
                    )
                    continue
                yield self._parse_radio(item, stream_info, folder)
            elif item_type == "link":
                item_url = item.get("URL")
                item_text = item.get("text")
                if (
                    not isinstance(item_url, str)
                    or not item_url
                    or not isinstance(item_text, str)
                    or not item_text
                ):
                    self.report_skipped_sync_item(
                        MediaType.RADIO,
                        None,
                        InvalidDataError("TuneIn link preset has no URL or name"),
                    )
                    continue
                if item.get("item") == "url":
                    # custom url
                    try:
                        yield self._parse_radio(item)
                    except InvalidDataError as err:
                        # there may be invalid custom urls, ignore those
                        self.report_skipped_sync_item(MediaType.RADIO, item_url, err)
                    continue
                # stations are in sublevel (new style)
                sublevel = await self.__get_data(item_url, render="json")
                if sublevel is None or not isinstance(sublevel.get("body"), list):
                    self.report_skipped_sync_item(
                        MediaType.RADIO,
                        None,
                        InvalidDataError("TuneIn preset folder contains no item list"),
                    )
                    continue
                async for subitem in self._parse_library_radio_items(sublevel["body"], item_text):
                    yield subitem
            elif "children" in item:
                # stations are in sublevel (old style ?)
                children = item["children"]
                item_text = item.get("text")
                if (
                    not isinstance(children, list)
                    or not isinstance(item_text, str)
                    or not item_text
                ):
                    self.report_skipped_sync_item(
                        MediaType.RADIO,
                        None,
                        InvalidDataError("TuneIn preset folder contains no item list or name"),
                    )
                    continue
                async for subitem in self._parse_library_radio_items(children, item_text):
                    yield subitem

    @staticmethod
    def _browse_path_key(text: str) -> str:
        """Convert a display name to a URL-safe path segment."""
        if " (" in text:
            text = text[: text.rfind(" (")]
        result = "".join(c if c.isalnum() else "_" for c in text.strip())
        while "__" in result:
            result = result.replace("__", "_")
        return result.strip("_") or "item"

    def _parse_radio_lazy(self, details: dict[str, Any]) -> Radio:
        """Create a Radio from a browse item without fetching stream info."""
        if "name" in details:
            name = details["name"]
        else:
            name = details["text"]
            if " | " in name:
                name = name.split(" | ")[1]
            name = name.split(" (")[0]
        radio = Radio(
            item_id=details["preset_id"],
            provider=self.instance_id,
            name=name,
            provider_mappings={
                ProviderMapping(
                    item_id=details["preset_id"],
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
                    details=details.get("URL", details["preset_id"]),
                    available=details.get("is_available", True),
                )
            },
        )
        if img := details.get("image") or details.get("logo"):
            radio.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=img.replace("http://", "https://", 1),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return radio

    def _parse_radio(
        self,
        details: dict[str, Any],
        stream_info: list[dict[str, Any]] | None = None,
        folder: str | None = None,
    ) -> Radio:
        """Parse Radio object from json obj returned from api."""
        if "name" in details:
            name = details["name"]
        else:
            # parse name from text attr
            name = details["text"]
            if " | " in name:
                name = name.split(" | ")[1]
            name = name.split(" (")[0]

        if stream_info is not None:
            # stream info is provided: parse first stream into provider mapping
            # assuming here that the streams are sorted by quality (bitrate)
            # and the first one is the best quality
            preferred_stream = stream_info[0]
            radio = Radio(
                item_id=details["preset_id"],
                provider=self.instance_id,
                name=name,
                provider_mappings={
                    ProviderMapping(
                        item_id=details["preset_id"],
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                        audio_format=AudioFormat(
                            content_type=ContentType.try_parse(preferred_stream["media_type"]),
                            bit_rate=preferred_stream.get("bitrate", 128),
                        ),
                        details=preferred_stream["url"],
                        available=details.get("is_available", True),
                    )
                },
            )
        else:
            # custom url (no stream object present)
            radio = Radio(
                item_id=details["URL"],
                provider=self.instance_id,
                name=name,
                provider_mappings={
                    ProviderMapping(
                        item_id=details["URL"],
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                        audio_format=AudioFormat(
                            content_type=ContentType.UNKNOWN,
                        ),
                        details=details["URL"],
                        available=details.get("is_available", True),
                    )
                },
            )

        # preset number is used for sorting (not present at stream time)
        preset_number = details.get("preset_number", 0)
        radio.position = preset_number
        if "text" in details:
            radio.metadata.description = details["text"]
        # image
        if img := details.get("image") or details.get("logo"):
            radio.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=img.replace("http://", "https://", 1),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return radio

    async def _get_stream_info(
        self, preset_id: str, *, refresh: bool = False
    ) -> list[dict[str, Any]]:
        """Get stream info for a radio station, optionally bypassing the cache."""
        cached_data = await self.mass.cache.get(
            preset_id, provider=self.instance_id, category=CACHE_CATEGORY_STREAMS
        )
        # We know from cache this is the right type
        assert cached_data is None or isinstance(cached_data, list)
        if cached_data and not refresh:
            return cached_data

        data = await self.__get_data("Tune.ashx", id=preset_id)
        if not data or not data.get("body"):
            # fall back to the last known streams when TuneIn returns none
            return cached_data or []

        body_data = data["body"]
        assert isinstance(body_data, list)

        await self.mass.cache.set(
            key=preset_id,
            data=body_data,
            provider=self.instance_id,
            category=CACHE_CATEGORY_STREAMS,
        )
        return body_data

    async def __get_data(self, endpoint: str, **kwargs: Any) -> dict[str, Any] | None:
        """Get data from api."""
        if endpoint.startswith("http"):
            url = endpoint
        else:
            url = f"{API_URL}/{endpoint}"
            kwargs["formats"] = "ogg,aac,wma,mp3,hls"
            kwargs["partnerId"] = "1"
            kwargs["render"] = "json"
        locale = self.mass.metadata.locale.replace("_", "-")
        language = locale.split("-")[0]
        headers = {"Accept-Language": f"{locale}, {language};q=0.9, *;q=0.5"}
        async with (
            self._throttler,
            self.mass.http_session.get(url, params=kwargs, headers=headers) as response,
        ):
            result: Any = await response.json()
            if not result or "error" in result:
                self.logger.error(url)
                self.logger.error(kwargs)
                return None
            assert isinstance(result, dict)
            return result
