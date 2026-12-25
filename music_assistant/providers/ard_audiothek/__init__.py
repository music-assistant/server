"""ARD Audiotek Music Provider for Music Assistant."""

from __future__ import annotations

import asyncio
import copy
import math
import time
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from gql import Client, GraphQLRequest
from gql.transport.aiohttp import AIOHTTPTransport
from gql.transport.exceptions import TransportServerError
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    ImageType,
    LinkType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemLink,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.constants import CONF_PASSWORD, DEFAULT_AUDIOBOOK_PODCAST_GENRE
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.streams.constants import (
    HLS_RADIO_LIVE_START_SECONDS,
    STREAMDETAILS_HLS_START_SECONDS_KEY,
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
)
from music_assistant.helpers.datetime import from_utc_timestamp, utc
from music_assistant.helpers.podcast_parsers import rank_episodes_by_date
from music_assistant.helpers.throttle_retry import ThrottlerManager, parse_retry_after
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.ard_audiothek.auth import (
    BACKOFF_SECONDS,
    PlayHistoryEntry,
    add_subscription,
    get_play_history,
    get_subscribed_podcast_ids,
    refresh_tokens,
    remove_play_history_entry,
    remove_subscription,
    set_play_history_entry,
)
from music_assistant.providers.ard_audiothek.database_queries import (
    editorial_categories_query,
    editorial_category_shows_query,
    episode_asset_id_query,
    livestream_query,
    organizations_query,
    publication_services_query,
    publications_list_query,
    search_radios_query,
    search_shows_query,
    show_episode_query,
    show_query,
)
from music_assistant.providers.ard_audiothek.now_playing import (
    FAILED_UPDATE_INTERVAL,
    LIVE_EDGE_LATENCY,
    NOW_PLAYING_CACHE_SECONDS,
    NOW_PLAYING_RATE_LIMIT,
    NOW_PLAYING_RATE_PERIOD,
    NOW_PLAYING_TIMEOUT,
    NOW_PLAYING_URL,
    OnAirHistory,
    find_station_entry,
    parse_on_air_items,
)

if TYPE_CHECKING:
    from graphql import ExecutionResult
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

# Config for login
CONF_EMAIL = "email"
CONF_TOKEN_BEARER = "token"  # noqa: S105 - config key
CONF_EXPIRY_TIME = "token_expiry"
CONF_USERID = "user_id"
CONF_DISPLAY_NAME = "display_name"
CONF_REFRESH_TOKEN = "refresh_token"  # noqa: S105 - config key

# Constants for config actions
CONF_ACTION_AUTH = "authenticate"
CONF_ACTION_CLEAR_AUTH = "clear_auth"

# General config
CONF_MAX_BITRATE = "max_num_episodes"
CONF_PODCAST_FINISHED = "podcast_finished_time"

ARD_AUDIOTHEK_GRAPHQL = "https://api.ardaudiothek.de/graphql"
PROGRESS_CACHE_SECONDS = 60
MIN_HISTORY_PLAYTIME = 30
REFRESH_RETRY_SECONDS = 60
# the program item on display, kept with the stream so a repeat does not replace a found cover
SHOWN_NOW_PLAYING_KEY = "ard_shown_now_playing"
# the songs and programs the station announced, until the listener has heard them
ON_AIR_HISTORY_KEY = "ard_on_air_history"
# the ARD account cannot be reached, so its data is skipped and the public catalogue still served
ACCOUNT_ERRORS = (
    LoginFailed,
    ResourceTemporarilyUnavailable,
    RuntimeError,
    aiohttp.ClientError,
    TimeoutError,
)

# the browse folder with the categories of ARD Sounds, like Hörbuch, Hörspiel or Für Kinder
BROWSE_CATEGORIES = "categories"
CATEGORY_IMAGE_WIDTH = 600
# ARD sends a category in one answer; the largest one had 315 shows in November 2026
CATEGORY_SHOWS_LIMIT = 500
# a show's episode listing is read again when its episode count or newest episode changes;
# this bounds how long an edit to an older episode goes unseen
EPISODE_LISTING_EXPIRATION = 3600 * 24 * 7

# shared by all instances, as they all talk to the same ARD API
GRAPHQL_THROTTLER = ThrottlerManager(rate_limit=5, period=1)
# seconds a GraphQL request may take once it has a slot of the rate limit
GRAPHQL_REQUEST_TIMEOUT = 10

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
}
# without a linked account there is no library, and a sync of an empty one would remove the
# podcasts (and their likes) a former account synced
ACCOUNT_FEATURES = {
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.LIBRARY_PODCASTS_EDIT,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    features = set(SUPPORTED_FEATURES)
    if mass.config.get_provider_setup_value(config.instance_id, CONF_REFRESH_TOKEN):
        features |= ACCOUNT_FEATURES
    return ARDAudiothek(mass, manifest, config, features)


class _ThrottledTransport(AIOHTTPTransport):
    """GraphQL transport that sends each request within the rate limit of the ARD API."""

    async def execute(
        self,
        request: GraphQLRequest,
        *,
        extra_args: dict[str, Any] | None = None,
        upload_files: bool = False,
    ) -> ExecutionResult:
        """
        Execute the request once a slot of the rate limit is free.

        :raises RateLimited: When ARD reports too many requests, and while it has asked to
            wait for longer than a request waits.
        """
        # the query objects are shared, so a request that runs while this one waits for
        # a slot sets its own variables on the same object: keep the ones of this request
        request = GraphQLRequest(request)
        async with GRAPHQL_THROTTLER.acquire(), asyncio.timeout(GRAPHQL_REQUEST_TIMEOUT):
            try:
                return await super().execute(
                    request, extra_args=extra_args, upload_files=upload_files
                )
            except TransportServerError as err:
                if err.code != 429:
                    raise
                wait = math.ceil(GRAPHQL_THROTTLER.cooldown_remaining)
                raise RateLimited("ARD Audiothek rate limit", backoff_time=wait) from err

    async def _prepare_result(self, response: aiohttp.ClientResponse) -> ExecutionResult:
        """Return the result of an answer, holding back the next requests when ARD asks to wait."""
        retry_after = parse_retry_after(response.headers.get("Retry-After"))
        if response.status == 429:
            retry_after = retry_after or BACKOFF_SECONDS
        if retry_after:
            # the wait holds for every request to the API, not only this one
            GRAPHQL_THROTTLER.set_cooldown(retry_after)
        return await super()._prepare_result(response)


def _create_aiohttptransport(headers: dict[str, str] | None = None) -> AIOHTTPTransport:
    return _ThrottledTransport(url=ARD_AUDIOTHEK_GRAPHQL, headers=headers, ssl=True)


class ARDAudiothek(MusicProvider):
    """ARD Audiothek Music provider."""

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the configuration (options) entries for the ARD Audiothek provider.

        Credentials and the token/user-id/expiry stash are collected/persisted by the
        setup flow; the options surface only shows who is signed in plus the tunables.
        """
        display_name = str(self.get_setup_value(CONF_DISPLAY_NAME) or "")
        email = str(self.get_setup_value(CONF_EMAIL) or "")
        return (
            ConfigEntry(
                key="label_text",
                type=ConfigEntryType.LABEL,
                translation_params=[display_name, email.replace("@", "(at)")],
                hidden=not display_name,
            ),
            ConfigEntry(
                key=CONF_MAX_BITRATE,
                type=ConfigEntryType.INTEGER,
                required=False,
                default_value=0,
            ),
            ConfigEntry(
                key=CONF_PODCAST_FINISHED,
                type=ConfigEntryType.INTEGER,
                required=False,
                default_value=95,
            ),
        )

    async def get_client(self) -> Client:
        """Return a new client for one request, refreshing an expired token first."""
        _refresh_token = self.get_setup_value(CONF_REFRESH_TOKEN)
        self.token = self.get_setup_value(CONF_TOKEN_BEARER)
        self.user_id = self.get_setup_value(CONF_USERID)
        self.token_expire = from_utc_timestamp(
            float(str(self.get_setup_value(CONF_EXPIRY_TIME) or 0))
        )

        self.max_bitrate = int(float(str(self.config.get_value(CONF_MAX_BITRATE))))

        if _refresh_token and self._token_expired():
            async with self._refresh_lock:
                # requests waiting here use the token the first one refreshed
                if self._token_expired():
                    refreshed = time.monotonic() >= self._refresh_retry_at and (
                        await self._refresh_login(str(_refresh_token))
                    )
                    if not refreshed:
                        # without a valid token the public catalogue is still served
                        self.token = None
                        self.user_id = None

        headers = None
        if self.token:
            headers = {"Authorization": f"Bearer {self.token}"}
        # a client holds one connection at a time, so requests that run at the same time
        # each need their own. No schema is fetched: ARD checks each query itself, and the
        # schema it publishes does not pass local validation. The transport limits the time
        # of a request itself, so that its wait for the rate limit is not part of it
        return Client(transport=_create_aiohttptransport(headers), execute_timeout=None)

    async def handle_async_init(self) -> None:
        """Pass config values to client and initialize."""
        self._refresh_retry_at: float = 0.0
        self._refresh_lock = asyncio.Lock()
        self._account_error: Exception | None = None
        self.remote_progress: dict[str, PlayHistoryEntry] = {}
        # the play history is keyed by an episode's asset id, not by the core id we use
        self._asset_ids: dict[str, str] = {}
        self._durations: dict[str, int] = {}
        self._progress_fetched_at: float = -PROGRESS_CACHE_SECONDS
        # a playing station asks again later, so a call fails at once on a cooldown
        self._now_playing_throttler = ThrottlerManager(
            rate_limit=NOW_PLAYING_RATE_LIMIT,
            period=NOW_PLAYING_RATE_PERIOD,
            foreground_waits_out_cooldown=False,
        )
        self._drop_password_login()
        await self.get_client()

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """Return: finished, position_ms."""
        assert media_type == MediaType.PODCAST_EPISODE
        # called right before playback, so it must see progress made elsewhere just now
        await self._update_progress(force=True)
        if self.remote_progress:
            await self._get_asset_id(item_id)
        entry = self._get_history_entry(item_id)
        return *self._get_progress(item_id), entry.updated_on if entry else None

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """Update progress."""
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return
        if media_item is None or not isinstance(media_item, PodcastEpisode):
            return
        if media_type != MediaType.PODCAST_EPISODE:
            return
        time_limit = int(str(self.config.get_value(CONF_PODCAST_FINISHED)))
        duration = media_item.duration or 0
        completed = fully_played or (duration > 0 and position / duration * 100 >= time_limit)
        # Music Assistant reports an episode marked as unplayed with position 0
        mark_unplayed = position == 0 and not completed and not is_playing
        # like the ARD Sounds apps, only episodes listened to for a while enter the history
        if not mark_unplayed and position < MIN_HISTORY_PLAYTIME and not completed:
            self.logger.debug("Not storing progress of %s, played only %ss", prov_item_id, position)
            return
        id_token, user_id = await self._get_account()
        if not (asset_id := await self._get_asset_id(prov_item_id)):
            self.logger.debug("Not storing progress of %s, ARD knows no asset id", prov_item_id)
            return
        if mark_unplayed:
            await remove_play_history_entry(self.mass.http_session, id_token, user_id, asset_id)
            self.remote_progress.pop(asset_id, None)
            self.logger.debug("Removed %s (%s) from the ARD play history", prov_item_id, asset_id)
            return
        await set_play_history_entry(
            self.mass.http_session,
            id_token,
            user_id,
            asset_id,
            position,
            completed,
        )
        self.logger.debug(
            "Stored progress of %s (%s) in the ARD play history: %ss, completed: %s",
            prov_item_id,
            asset_id,
            position,
            completed,
        )
        self.remote_progress[asset_id] = PlayHistoryEntry(completed, float(position), utc())

    @property
    def is_streaming_provider(self) -> bool:
        """Search and lookup always search remote."""
        return True

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """
        Perform search on musicprovider.

        :param search_query: Search query.
        :param media_types: A list of media_types to include.
        :param limit: Number of items to return in the search (per type).
        """
        podcasts = []
        radios = []

        if MediaType.PODCAST in media_types:
            async with await self.get_client() as session:
                search_shows_query.variable_values = {"query": search_query, "limit": limit}
                search_shows = (await session.execute(search_shows_query))["search"]["shows"][
                    "nodes"
                ]

            for element in search_shows:
                podcasts += [
                    _parse_podcast(
                        self.domain,
                        self.instance_id,
                        element,
                        element["coreId"],
                    )
                ]

        if MediaType.RADIO in media_types:
            async with await self.get_client() as session:
                search_radios_query.variable_values = {
                    "filter": {"title": {"includesInsensitive": search_query}},
                    "first": limit,
                }
                search_radios = (await session.execute(search_radios_query))[
                    "permanentLivestreams"
                ]["nodes"]

            for element in search_radios:
                radios += [
                    _parse_radio(
                        self.domain,
                        self.instance_id,
                        element,
                        element["coreId"],
                    )
                ]

        return SearchResults(podcasts=podcasts, radio=radios)

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get full radio details by id."""
        # Get full details of a single Radio station.
        # Mandatory only if you reported LIBRARY_RADIOS in the supported_features.
        async with await self.get_client() as session:
            livestream_query.variable_values = {"coreId": prov_radio_id}
            rad = (await session.execute(livestream_query))["permanentLivestreamByCoreId"]
        if not rad:
            raise MediaNotFoundError("Radio not found.")
        return _parse_radio(
            self.domain,
            self.instance_id,
            rad,
            prov_radio_id,
        )

    async def library_add(self, item: MediaItemType) -> bool:
        """Subscribe to a podcast in the ARD account."""
        if item.media_type != MediaType.PODCAST:
            return await super().library_add(item)
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return False
        id_token, user_id = await self._get_account()
        await add_subscription(self.mass.http_session, id_token, user_id, item.item_id)
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Unsubscribe from a podcast in the ARD account."""
        if media_type != MediaType.PODCAST:
            return await super().library_remove(prov_item_id, media_type)
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return False
        id_token, user_id = await self._get_account()
        await remove_subscription(self.mass.http_session, id_token, user_id, prov_item_id)
        return True

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """
        Retrieve library/subscribed podcasts from the provider.

        Minified podcast information is enough.
        """
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            return
        # raising when the account cannot be reached keeps the sync from dropping the podcasts
        id_token, user_id = await self._get_account()
        podcast_ids = await get_subscribed_podcast_ids(self.mass.http_session, id_token, user_id)
        self.logger.debug(
            "ARD account has %s subscribed podcasts: %s", len(podcast_ids), podcast_ids
        )
        for podcast_id in podcast_ids:
            try:
                podcast = await self.get_podcast(podcast_id)
            except Exception as err:  # noqa: BLE001 - see the comment below
                # one podcast ARD cannot serve must not end the sync of the others
                self.logger.warning("Skipping subscribed podcast %s: %r", podcast_id, err)
                self.report_skipped_sync_item(MediaType.PODCAST, podcast_id, err)
                continue
            yield podcast

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse through the ARD Audiothek.

        This supports browsing through Podcasts and Radio stations, by organization or by
        category.
        :param path: The path to browse, (e.g. provider_id://artists).
        """
        part_parts = path.split("://")[1].split("/")
        if part_parts[0] == BROWSE_CATEGORIES:
            if len(part_parts) > 1 and part_parts[1]:
                return await self.get_category_shows(part_parts[1])
            return await self.get_categories(path)
        organization = part_parts[0] if part_parts else ""
        provider = part_parts[1] if len(part_parts) > 1 else ""
        radio_station = part_parts[2] if len(part_parts) > 2 else ""

        if not organization:
            categories = BrowseFolder(
                item_id=BROWSE_CATEGORIES,
                provider=self.domain,
                path=path + BROWSE_CATEGORIES,
                name="Categories",
                translation_key=BROWSE_CATEGORIES,
            )
            return [categories, *await self.get_organizations(path)]

        if not provider:
            # list radios for specific organization
            return await self.get_publication_services(path, organization)

        if not radio_station:
            return await self.get_publications_list(provider)

        return []

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get podcast."""
        async with await self.get_client() as session:
            show_query.variable_values = {"showId": prov_podcast_id}
            result = (await session.execute(show_query))["show"]
            if not result:
                raise MediaNotFoundError("Podcast not found.")

        return _parse_podcast(
            self.domain,
            self.instance_id,
            result,
            prov_podcast_id,
        )

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get podcast episodes."""
        await self._update_progress()
        show_title, episodes = await self._get_episode_nodes(prov_podcast_id)
        # the API lists the episodes newest first, so every page has to be in before they can
        # be ranked oldest to newest
        positions = rank_episodes_by_date([_publish_date(episode) for episode in episodes])
        for position, episode in zip(positions, episodes, strict=True):
            episode_id = episode["coreId"]
            self._remember_episode(episode_id, episode)
            yield _parse_podcast_episode(
                self.domain,
                self.instance_id,
                episode,
                prov_podcast_id,
                show_title,
                position,
                self._get_progress(episode_id),
            )

    @use_cache(3600 * 24)  # cache for 24 hours
    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get single podcast episode."""
        await self._update_progress()
        async with await self.get_client() as session:
            show_episode_query.variable_values = {"coreId": prov_episode_id}
            result = (await session.execute(show_episode_query))["itemByCoreId"]
        if not result:
            raise MediaNotFoundError("Podcast episode not found")
        self._remember_episode(prov_episode_id, result)
        progress = self._get_progress(prov_episode_id)
        return _parse_podcast_episode(
            self.domain,
            self.instance_id,
            result,
            result["showId"],
            result["show"]["title"],
            0,
            progress,
        )

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a radio station."""
        async with await self.get_client() as session:
            if media_type == MediaType.RADIO:
                livestream_query.variable_values = {"coreId": item_id}
                result = (await session.execute(livestream_query))["permanentLivestreamByCoreId"]
                seek = False
            elif media_type == MediaType.PODCAST_EPISODE:
                show_episode_query.variable_values = {"coreId": item_id}
                result = (await session.execute(show_episode_query))["itemByCoreId"]
                seek = True
            else:
                raise UnplayableMediaError(f"Unsupported media type: {media_type}")

        streams = result["audioList"]
        if len(streams) == 0:
            raise MediaNotFoundError("No stream available.")

        def filter_func(val: dict[str, Any]) -> bool:
            if self.max_bitrate == 0:
                return True
            return int(val["audioBitrate"]) < self.max_bitrate

        filtered_streams = list(filter(filter_func, streams))
        if len(filtered_streams) == 0:
            raise UnplayableMediaError("No stream exceeding the minimum bitrate available.")
        selected_stream = max(filtered_streams, key=lambda x: x["audioBitrate"])

        stream_details = StreamDetails(
            provider=self.domain,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.try_parse(selected_stream["audioCodec"]),
            ),
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path=fix_url(selected_stream["href"]),
            can_seek=seek,
            allow_seek=seek,
        )
        if media_type == MediaType.RADIO:
            # the queue asks for the metadata once playback runs, so the start waits for nothing
            stream_details.stream_metadata_update_callback = self._update_stream_metadata
            # the stream itself only names the program, the program service has the song
            stream_details.data = {STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True}
        return stream_details

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_organizations(self, path: str) -> list[BrowseFolder]:
        """Create a list of all available organizations."""
        async with await self.get_client() as session:
            result = (await session.execute(organizations_query))["organizations"]["nodes"]
        organizations = []

        for org in result:
            if all(
                b["coreId"] is None for b in org["publicationServicesByOrganizationName"]["nodes"]
            ):
                # No available station
                continue
            image = None
            for pub in org["publicationServicesByOrganizationName"]["nodes"]:
                pub_title = pub["title"].lower()
                org_name = org["name"].lower()
                org_title = org["title"].lower()
                if pub_title in (org_name, org_title) or pub_title.replace(" ", "") == org_name:
                    image = create_media_image(self.domain, pub["imagesList"])
                    break
            organizations += [
                BrowseFolder(
                    item_id=org["coreId"],
                    provider=self.domain,
                    path=path + org["coreId"],
                    image=image,
                    name=org["title"],
                )
            ]

        return organizations

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_categories(self, path: str) -> list[BrowseFolder]:
        """
        Create a list of the categories of ARD Sounds.

        :param path: The browse path of the categories folder.
        """
        async with await self.get_client() as session:
            result = (await session.execute(editorial_categories_query))["editorialCategories"][
                "nodes"
            ]
        categories = []
        for category in result:
            if not category["coreId"] or not (title := (category["title"] or "").strip()):
                continue
            image = None
            if image_url := _category_image_url(category["image"]):
                image = MediaItemImage(
                    type=ImageType.THUMB,
                    path=image_url,
                    provider=self.domain,
                    remotely_accessible=True,
                )
            categories.append(
                BrowseFolder(
                    item_id=category["coreId"],
                    provider=self.domain,
                    path=path + "/" + category["coreId"],
                    image=image,
                    name=title,
                )
            )
        return categories

    @use_cache(3600 * 24)  # cache for 24 hours
    async def get_category_shows(self, core_id: str) -> list[Podcast]:
        """
        Create a list of the shows in a category.

        :param core_id: The core id of the category.
        """
        async with await self.get_client() as session:
            editorial_category_shows_query.variable_values = {
                "coreId": core_id,
                "first": CATEGORY_SHOWS_LIMIT,
            }
            result = (await session.execute(editorial_category_shows_query))[
                "editorialCategoryByCoreId"
            ]
        if not result:
            raise MediaNotFoundError("Category not found.")
        return [
            _parse_podcast(self.domain, self.instance_id, show, show["coreId"])
            for show in result["programSets"]["nodes"]
            if show["coreId"] and show["items"]["totalCount"]
        ]

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_publication_services(self, path: str, core_id: str) -> list[BrowseFolder]:
        """Create a list of publications for a given organization."""
        async with await self.get_client() as session:
            publication_services_query.variable_values = {"coreId": core_id}
            result = (await session.execute(publication_services_query))["organizationByCoreId"][
                "publicationServicesByOrganizationName"
            ]["nodes"]
        publications = []

        for pub in result:
            if not pub["coreId"]:
                continue
            publications += [
                BrowseFolder(
                    item_id=pub["coreId"],
                    provider=self.domain,
                    path=path + "/" + pub["coreId"],
                    image=create_media_image(self.domain, pub["imagesList"]),
                    name=pub["title"],
                )
            ]

        return publications

    @use_cache(3600 * 24 * 7)  # cache for 7 days
    async def get_publications_list(self, core_id: str) -> list[Radio | Podcast]:
        """Create list of available radio stations and shows for a publication service."""
        async with await self.get_client() as session:
            publications_list_query.variable_values = {"coreId": core_id}
            result = (await session.execute(publications_list_query))["publicationServiceByCoreId"]

        publications = []  # type: list[Radio | Podcast]

        if not result:
            raise MediaNotFoundError("Publication service not found.")

        for rad in result["permanentLivestreams"]["nodes"]:
            if not rad["coreId"]:
                continue

            radio = _parse_radio(self.domain, self.instance_id, rad, rad["coreId"])

            publications += [radio]

        for pod in result["shows"]["nodes"]:
            if not pod["coreId"]:
                continue

            podcast = _parse_podcast(
                self.domain,
                self.instance_id,
                pod,
                pod["coreId"],
            )
            publications += [podcast]

        return publications

    def _token_expired(self) -> bool:
        return self.token is None or self.user_id is None or self.token_expire < utc()

    async def _refresh_login(self, refresh_token: str) -> bool:
        try:
            tokens = await refresh_tokens(self.mass.http_session, refresh_token)
        except LoginFailed as err:
            self.logger.warning(
                "ARD rejected the account login, please sign in to your ARD account again: %s", err
            )
            # retrying a rejected token cannot succeed, so the account rests until a new sign-in
            self._refresh_retry_at = math.inf
            self._account_error = err
            return False
        except (ResourceTemporarilyUnavailable, aiohttp.ClientError, TimeoutError) as err:
            self.logger.warning(
                "Could not refresh the ARD login, continuing without the account for now: %s", err
            )
            backoff = getattr(err, "backoff_time", 0) or REFRESH_RETRY_SECONDS
            self._refresh_retry_at = time.monotonic() + backoff
            self._account_error = err
            return False
        self._account_error = None
        self.token = tokens.id_token
        self.user_id = tokens.user_id
        self.token_expire = from_utc_timestamp(tokens.expires_at - 60)
        self.logger.debug(
            "Refreshed the ARD login, valid until %s",
            self.token_expire.astimezone().isoformat(timespec="seconds"),
        )
        self._update_setup_data(CONF_REFRESH_TOKEN, tokens.refresh_token)
        self._update_setup_data(CONF_TOKEN_BEARER, tokens.id_token)
        self._update_setup_data(CONF_USERID, tokens.user_id)
        self._update_setup_data(CONF_DISPLAY_NAME, tokens.display_name)
        self._update_setup_data(CONF_EXPIRY_TIME, str(tokens.expires_at - 60))
        return True

    def _drop_password_login(self) -> None:
        """Forget the credentials of the former password login, which ARD no longer accepts."""
        if self.get_setup_value(CONF_REFRESH_TOKEN) or not self.get_setup_value(CONF_PASSWORD):
            return
        self.logger.warning(
            "ARD no longer accepts password logins, continuing without the account. "
            "Please sign in to your ARD account again in the provider settings"
        )
        try:
            for key in (
                CONF_EMAIL,
                CONF_PASSWORD,
                CONF_TOKEN_BEARER,
                CONF_USERID,
                CONF_DISPLAY_NAME,
                CONF_EXPIRY_TIME,
            ):
                self._update_setup_data(key, None)
        except KeyError as err:
            # a failed cleanup is retried on the next start and must not keep the provider down
            self.logger.debug("Could not clear the former ARD credentials: %r", err)

    async def _get_account(self) -> tuple[str, str]:
        """
        Return the ID token and user id of the linked ARD account.

        :raises LoginFailed: When ARD rejected the account login.
        :raises ResourceTemporarilyUnavailable: When the account cannot be reached right now.
        """
        await self.get_client()
        if self.token and self.user_id:
            return str(self.token), str(self.user_id)
        if isinstance(self._account_error, LoginFailed):
            raise self._account_error
        raise ResourceTemporarilyUnavailable(
            "The ARD account cannot be reached right now", backoff_time=REFRESH_RETRY_SECONDS
        )

    async def _update_progress(self, force: bool = False) -> None:
        if not self.get_setup_value(CONF_REFRESH_TOKEN):
            self.remote_progress = {}
            return
        # listing episodes asks for the progress many times in a row
        if not force and time.monotonic() - self._progress_fetched_at < PROGRESS_CACHE_SECONDS:
            return
        try:
            id_token, user_id = await self._get_account()
            self.remote_progress = await get_play_history(self.mass.http_session, id_token, user_id)
        except ACCOUNT_ERRORS as err:
            # progress is optional, listing and playing the episodes is not
            self.logger.warning("Could not fetch the ARD play history: %s", err)
        self._progress_fetched_at = time.monotonic()

    def _get_progress(self, episode_id: str) -> tuple[bool, int]:
        if not (entry := self._get_history_entry(episode_id)):
            return False, 0
        time_limit = int(str(self.config.get_value(CONF_PODCAST_FINISHED)))
        duration = self._durations.get(episode_id) or 0
        finished = entry.completed or (
            duration > 0 and entry.playtime / duration * 100 >= time_limit
        )
        return finished, int(entry.playtime * 1000)

    def _remember_episode(self, episode_id: str, episode: dict[str, Any]) -> None:
        if episode.get("assetId"):
            self._asset_ids[episode_id] = str(episode["assetId"])
        if episode.get("duration"):
            self._durations[episode_id] = int(episode["duration"])

    def _get_history_entry(self, episode_id: str) -> PlayHistoryEntry | None:
        asset_id = self._asset_ids.get(episode_id)
        return self.remote_progress.get(asset_id) if asset_id else None

    async def _get_episode_nodes(self, prov_podcast_id: str) -> tuple[str, list[dict[str, Any]]]:
        """
        Return the title and the playable episodes of a show as the API lists them.

        :param prov_podcast_id: The show's core id.
        """
        depublished_filter = {"isPublished": {"equalTo": True}}
        cache_key = f"podcast_episodes.{prov_podcast_id}"
        async with await self.get_client() as session:
            # the newest episode and the count tell whether the cached listing still holds;
            # the count alone misses shows that drop their oldest episode with each new one
            show_query.variable_values = {
                "showId": prov_podcast_id,
                "first": 1,
                "offset": 0,
                "filter": depublished_filter,
            }
            result = (await session.execute(show_query))["show"]
            show_title = result["title"]
            length = result["items"]["totalCount"]
            newest = result["items"]["nodes"]
            checksum = str(length)
            if newest:
                # an episode without audio is left out of the listing, so the newest one
                # getting its audio changes the listing as well
                checksum += f".{newest[0]['coreId']}.{bool(newest[0]['audioList'])}"
            if (
                episodes := await self.mass.cache.get(
                    cache_key, provider=self.instance_id, checksum=checksum, allow_bypass=True
                )
            ) is not None:
                return show_title, episodes
            episodes = []
            # ranking by date needs every page in before anything can be yielded, so pull
            # them in large chunks. A long running archive costs 6 requests here rather than 21
            step_size = 512
            for offset in range(0, length, step_size):
                show_query.variable_values = {
                    "showId": prov_podcast_id,
                    "first": step_size,
                    "offset": offset,
                    "filter": depublished_filter,
                }
                result = (await session.execute(show_query))["show"]
                show_title = result["title"]
                episodes += [
                    # the audio files are read again when an episode plays
                    {key: value for key, value in episode.items() if key != "audioList"}
                    for episode in result["items"]["nodes"]
                    if episode["audioList"] and episode["status"] != "DEPUBLISHED"
                ]
        await self.mass.cache.set(
            cache_key,
            episodes,
            expiration=EPISODE_LISTING_EXPIRATION,
            provider=self.instance_id,
            checksum=checksum,
        )
        return show_title, episodes

    async def _get_asset_id(self, episode_id: str) -> str | None:
        if asset_id := self._asset_ids.get(episode_id):
            return asset_id
        async with await self.get_client() as session:
            episode_asset_id_query.variable_values = {"coreId": episode_id}
            result = (await session.execute(episode_asset_id_query))["itemByCoreId"]
        if not result or not result.get("assetId"):
            return None
        self._remember_episode(episode_id, result)
        return self._asset_ids[episode_id]

    async def _update_stream_metadata(
        self, stream_details: StreamDetails, elapsed_time: int
    ) -> None:
        """
        Show the song or the program that plays on a radio station now.

        :param stream_details: The stream details of the station to update.
        :param elapsed_time: Elapsed playback time in seconds (unused, the station is live).
        """
        try:
            answer = await self._fetch_now_playing(stream_details.item_id)
        except (aiohttp.ClientError, TimeoutError, ValueError, RateLimited) as err:
            # says nothing about what plays, so the last known metadata stays
            self.logger.debug("Could not get what plays on %s: %s", stream_details.item_id, err)
            stream_details.stream_metadata_update_interval = _failed_update_interval(err)
            return
        data = stream_details.data
        history: OnAirHistory = data.setdefault(ON_AIR_HISTORY_KEY, OnAirHistory())
        now = utc()
        # the service times items by the studio, the listener hears them later
        heard_at = now - timedelta(seconds=_listener_delay(stream_details))
        items = parse_on_air_items(find_station_entry(answer, stream_details.item_id))
        if items:
            history.add(items, heard_at)
        else:
            history.clear()
        stream_details.stream_metadata_update_interval = history.next_update_interval(now, heard_at)
        on_air = history.on_air(heard_at)
        if on_air is None:
            data.pop(SHOWN_NOW_PLAYING_KEY, None)
            self._show_stream_metadata(stream_details, None)
            return
        if data.get(SHOWN_NOW_PLAYING_KEY) == on_air.key:
            return
        data[SHOWN_NOW_PLAYING_KEY] = on_air.key
        self._show_stream_metadata(stream_details, on_air.metadata(heard_at, now))
        if on_air.is_song and not on_air.has_cover:
            # in the background, so a slow lookup does not hold up the start of playback
            self.mass.create_task(
                self._show_found_cover(stream_details, on_air.key),
                task_name="ard_audiothek_radio_cover",
            )

    async def _show_found_cover(self, stream_details: StreamDetails, shown_key: str) -> None:
        """
        Look up a cover for the song on display and show it, unless the station moved on.

        :param stream_details: The stream details of the station.
        :param shown_key: The key of the song the lookup is for.
        """
        # the lookup replaces the metadata it is given, so it gets a copy
        lookup = copy.copy(stream_details)
        await self.mass.metadata.update_radio_stream_artwork(lookup)
        found = lookup.stream_metadata
        shown = stream_details.stream_metadata
        if stream_details.data.get(SHOWN_NOW_PLAYING_KEY) != shown_key:
            self.logger.debug("Ignoring a found cover, %s moved on", stream_details.item_id)
            return
        if found is None or shown is None or found.image_url == shown.image_url:
            return
        # the lookup can also correct a swapped artist and title; the progress stays
        self._show_stream_metadata(
            stream_details,
            replace(shown, title=found.title, artist=found.artist, image_url=found.image_url),
        )

    def _show_stream_metadata(
        self, stream_details: StreamDetails, metadata: StreamMetadata | None
    ) -> None:
        """Show new stream metadata at once, instead of at the next update of the queue."""
        if metadata == stream_details.stream_metadata:
            return
        stream_details.stream_metadata = metadata
        if stream_details.queue_id:
            self.mass.player_queues.signal_update(stream_details.queue_id)

    @use_cache(NOW_PLAYING_CACHE_SECONDS)
    async def _fetch_now_playing(self, livestream_id: str) -> Any:
        """
        Return the answer of the program service for one livestream.

        :param livestream_id: The id of the livestream to ask for.
        :raises RateLimited: While the service has asked every station to wait.
        """
        async with (
            self._now_playing_throttler.acquire(),
            self.mass.http_session.get(
                NOW_PLAYING_URL, params={"ids": livestream_id}, timeout=NOW_PLAYING_TIMEOUT
            ) as response,
        ):
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            if response.status >= 400 and retry_after:
                # the wait holds for every station and player, not only this one
                self._now_playing_throttler.set_cooldown(retry_after)
            response.raise_for_status()
            return await response.json(content_type=None)


def _failed_update_interval(err: Exception) -> int:
    """Return the seconds to wait after a failed request, longer when the service asks for it."""
    if isinstance(err, RateLimited):
        return max(FAILED_UPDATE_INTERVAL, err.backoff_time)
    if isinstance(err, aiohttp.ClientResponseError) and err.headers:
        retry_after = parse_retry_after(err.headers.get("Retry-After"))
        return max(FAILED_UPDATE_INTERVAL, retry_after)
    return FAILED_UPDATE_INTERVAL


def _listener_delay(stream_details: StreamDetails) -> float:
    """Return the seconds the listener hears a radio station behind its studio."""
    # MA records how far behind the live edge an HLS stream started, unset before playback
    hls_start = (stream_details.data or {}).get(STREAMDETAILS_HLS_START_SECONDS_KEY)
    if hls_start is not None:
        return float(hls_start) + LIVE_EDGE_LATENCY
    if stream_details.stream_type == StreamType.HLS or ".m3u8" in str(stream_details.path):
        return HLS_RADIO_LIVE_START_SECONDS + LIVE_EDGE_LATENCY
    return LIVE_EDGE_LATENCY


def _parse_social_media(
    homepage_url: str | None, social_media_accounts: list[dict[str, str | None]] | None
) -> set[MediaItemLink]:
    return_set = set()
    if homepage_url:
        return_set.add(MediaItemLink(type=LinkType.WEBSITE, url=homepage_url))
    for entry in social_media_accounts or []:
        if entry["url"]:
            link_type = None
            match entry["service"]:
                case "FACEBOOK":
                    link_type = LinkType.FACEBOOK
                case "INSTAGRAM":
                    link_type = LinkType.INSTAGRAM
                case "TIKTOK":
                    link_type = LinkType.TIKTOK
            if link_type:
                return_set.add(MediaItemLink(type=link_type, url=entry["url"]))
    return return_set


def _parse_podcast(
    domain: str,
    instance_id: str,
    podcast_query: dict[str, Any],
    podcast_id: str,
) -> Podcast:
    podcast = Podcast(
        name=podcast_query["title"],
        item_id=podcast_id,
        publisher=podcast_query["publicationService"]["title"],
        provider=instance_id,
        provider_mappings={
            ProviderMapping(
                item_id=podcast_id,
                provider_domain=domain,
                provider_instance=instance_id,
            )
        },
        total_episodes=podcast_query["items"]["totalCount"],
    )

    podcast.metadata.links = _parse_social_media(
        podcast_query["publicationService"]["homepageUrl"],
        podcast_query["publicationService"]["socialMediaAccounts"],
    )

    podcast.metadata.description = podcast_query["synopsis"]
    podcast.metadata.genres = {r["title"] for r in podcast_query["editorialCategoriesList"]} or {
        DEFAULT_AUDIOBOOK_PODCAST_GENRE
    }

    podcast.metadata.add_image(create_media_image(domain, podcast_query["imagesList"]))

    return podcast


def _parse_radio(
    domain: str,
    instance_id: str,
    radio_query: dict[str, Any],
    radio_id: str,
) -> Radio:
    radio = Radio(
        name=radio_query["title"],
        item_id=radio_id,
        provider=domain,
        provider_mappings={
            ProviderMapping(
                item_id=radio_id,
                provider_domain=domain,
                provider_instance=instance_id,
            )
        },
    )

    radio.metadata.links = _parse_social_media(
        radio_query["publicationService"]["homepageUrl"],
        radio_query["publicationService"]["socialMediaAccounts"],
    )

    radio.metadata.description = radio_query["publicationService"]["synopsis"]
    radio.metadata.genres = {radio_query["publicationService"]["genre"]}

    radio.metadata.add_image(create_media_image(domain, radio_query["imagesList"]))

    return radio


def _publish_date(episode: dict[str, Any]) -> datetime | None:
    """Return the publication date of an episode, or None when it has none we can read."""
    if not (raw := episode.get("publishDate")):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _parse_podcast_episode(
    domain: str,
    instance_id: str,
    episode: dict[str, Any],
    podcast_id: str,
    podcast_title: str,
    position: int,
    progress: tuple[bool, int],
) -> PodcastEpisode:
    podcast_episode = PodcastEpisode(
        name=episode["title"],
        duration=episode["duration"],
        item_id=episode["coreId"],
        provider=instance_id,
        podcast=ItemMapping(
            item_id=podcast_id,
            provider=instance_id,
            name=podcast_title,
            media_type=MediaType.PODCAST,
        ),
        provider_mappings={
            ProviderMapping(
                item_id=episode["coreId"],
                provider_domain=domain,
                provider_instance=instance_id,
            )
        },
        position=position,
        # no episode_number: ARD's episodeNumber is the part in a "(2/5)" series, not the show's
        fully_played=progress[0],
        resume_position_ms=progress[1],
    )

    podcast_episode.metadata.add_image(create_media_image(domain, episode["imagesList"]))
    podcast_episode.metadata.description = episode["summary"]
    podcast_episode.metadata.release_date = _publish_date(episode)
    return podcast_episode


def create_media_image(domain: str, image_list: list[dict[str, str]]) -> MediaItemImage:
    """Extract the image for hopefully all possible cases."""
    image_url = ""
    selected_img = image_list[0] if image_list else None
    for img in image_list:
        if img["aspectRatio"] == "1x1":
            selected_img = img
            break
    if selected_img:
        image_url = selected_img["url"].replace("{width}", str(selected_img["width"]))
    return MediaItemImage(
        type=ImageType.THUMB,
        path=image_url,
        provider=domain,
        remotely_accessible=True,
    )


def _category_image_url(image: dict[str, str | None] | None) -> str | None:
    """Return the square picture of a category, or its wide one when it has no square one."""
    if not image:
        return None
    url = image.get("url1X1") or image.get("url")
    if not url:
        return None
    return url.replace("{width}", str(CATEGORY_IMAGE_WIDTH))


def fix_url(url: str) -> str:
    """Fix some of the stream urls, which do not provide a protocol."""
    if url.startswith("//"):
        url = "https:" + url
    return url
