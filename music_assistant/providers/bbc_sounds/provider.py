"""BBC Sounds provider implementation."""

from collections.abc import AsyncGenerator, Sequence
from datetime import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING

from auntie_sounds import SCHEDULE_TIMEZONE, LoginFailedError, SoundsClient, exceptions
from auntie_sounds.content import MAX_PODCAST_EPISODES
from auntie_sounds.models import (
    EpisodeTypes,
    Menu,
    PlayableItem,
    RadioShow,
    ScheduleItem,
)
from auntie_sounds.playback import PlayStatus
from music_assistant_models.enums import (
    MediaType,
    ProviderFeature,
    QueueOption,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    Radio,
    RecommendationFolder,
    SearchResults,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import (
    CONF_ENTRY_UNOFFICIAL_PROVIDER,
    CONF_PASSWORD,
    CONF_USERNAME,
)
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers import datetime
from music_assistant.helpers.podcast_parsers import rank_episodes_by_date
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin
from music_assistant.providers.bbc_sounds.adaptor import Adaptor, ConversionError
from music_assistant.providers.bbc_sounds.browse import BrowseManager, broadcast_time_cache_key
from music_assistant.providers.bbc_sounds.constants import Constants
from music_assistant.providers.bbc_sounds.live_rewind import (
    LiveProgrammeId,
)
from music_assistant.providers.bbc_sounds.naming import TitleParts, release_order, season_number
from music_assistant.providers.bbc_sounds.now_playing import NowPlayingManager
from music_assistant.providers.bbc_sounds.streaming import StreamManager

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigActionResult, ConfigEntry
    from music_assistant_models.streamdetails import StreamDetails

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_PODCASTS,
}
# the leading rows of the recommended menu are the ones shown by default
DEFAULT_ENABLED_RECOMMENDATION_ROWS = 2


class BBCSoundsProvider(RecommendationPayloadMixin, MusicProvider):
    """A MusicProvider class to interact with the BBC Sounds API via auntie-sounds."""

    recommendation_payload_ttl = 3600 * 3
    username: str
    password: str
    client: SoundsClient

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Return the media types this provider can serve."""
        return {MediaType.RADIO, MediaType.PODCAST, MediaType.PODCAST_EPISODE}

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to set up this provider."""
        return (CONF_ENTRY_UNOFFICIAL_PROVIDER,)

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.username = str(self.get_setup_value(CONF_USERNAME) or "")
        self.password = str(self.get_setup_value(CONF_PASSWORD) or "")
        log_level = self.logger.getEffectiveLevel()
        if self.username and self.password:
            self.client = SoundsClient(
                session=self.mass.http_session,
                username=self.username,
                password=self.password,
                log_level=log_level,
                cookie_file_location=Path(self.mass.storage_path)
                / f"bbc_sounds_{self.instance_id}.jar",
            )
            await self.client.start()
            try:
                await self.client.login()
            except BaseException as e:
                await self.client.close()
                if isinstance(e, LoginFailedError):
                    raise LoginFailed(e) from e
                raise

        else:
            self.client = SoundsClient(session=self.mass.http_session, log_level=log_level)
            await self.client.start()

        self._create_managers()

    async def unload(self, is_removed: bool = False) -> None:
        """Close the provider's session and, on removal, delete its stored cookies."""
        self.logger.debug("Closing BBC Sounds provider session...")
        try:
            client: SoundsClient | None = getattr(self, "client", None)
            if client:
                await client.close()
            # If the provider has been removed, clean up the cookie jar
            if client and is_removed:
                client.delete_stored_cookies()
                self.logger.debug("Deleted any stored cookies.")
        finally:
            await super().unload(is_removed)

    async def loaded_in_mass(self) -> None:
        """Do post-loaded actions."""
        if not self.browse_manager.menu or (
            isinstance(self.browse_manager.menu, Menu) and not self.browse_manager.menu.sub_items
        ):
            await self.browse_manager.refresh_menu_from_api()

    @use_cache(expiration=Constants.DEFAULT_EXPIRATION)
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        episode_info = await self.client.content.get_by_pid(pid=prov_track_id)
        track = await self.adaptor.new_object(episode_info, force_type=Track)
        if not isinstance(track, Track):
            raise MusicAssistantError(f"Incorrect track returned for {prov_track_id}")
        return track

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get full podcast episode details by id."""
        if programme_id := LiveProgrammeId.parse(prov_episode_id):
            return await self._get_live_programme_episode(programme_id)
        return await self._get_on_demand_episode(prov_episode_id)

    @use_cache(expiration=Constants.DEFAULT_EXPIRATION)
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        self.logger.debug("Getting podcast for %s", prov_podcast_id)
        try:
            podcast = await self.client.content.get_podcast(pid=prov_podcast_id)
        except exceptions.NotFoundError as e:
            raise MediaNotFoundError(e) from e
        except exceptions.SoundsException as e:
            raise MusicAssistantError(e) from e
        ma_podcast = await self.adaptor.new_object(source_obj=podcast, force_type=Podcast)

        if isinstance(ma_podcast, Podcast):
            return ma_podcast
        raise MusicAssistantError("Incorrect format for podcast")

    async def get_podcast_episodes(
        self,
        prov_podcast_id: str,
    ) -> AsyncGenerator[PodcastEpisode]:
        """Get all PodcastEpisodes for given podcast id."""
        self.logger.debug("Getting podcast episodes for %s", prov_podcast_id)
        podcast = await self.client.content.get_podcast(
            pid=prov_podcast_id, include_episodes=True, max_episodes=MAX_PODCAST_EPISODES
        )

        # Episodes outside any season have no season number
        listed: list[tuple[int | None, EpisodeTypes]] = []
        listed.extend(
            (None, episode)
            for episode in podcast.sub_items or []
            if isinstance(episode, EpisodeTypes)
        )

        # Seasons are numbered from their name, when present. It's then removed
        # from the episode's title. A season with has no series number keeps its name in
        # the episode title.
        for season in podcast.seasons or []:
            number = season_number(season.titles.secondary)
            listed.extend((number, episode) for episode in season.sub_items or [])

        # The publisher's numbering trumps release dates, as repeats can break the order
        groups = bool(podcast.sub_items) + len(podcast.seasons or [])
        numbered = groups == 1 and all(
            episode.episode_number is not None or episode.is_promo for _, episode in listed
        )
        if numbered:
            positions = rank_episodes_by_date([episode.episode_number for _, episode in listed])
        else:
            # Oldest first, same day episodes by when they became available
            positions = rank_episodes_by_date([release_order(episode) for _, episode in listed])
        for (season_num, episode), position in zip(listed, positions, strict=True):
            try:
                ma_episode = await self.adaptor.new_object(
                    source_obj=episode,
                    force_type=PodcastEpisode,
                    title_parts=TitleParts.PODCAST,
                )
            except ConversionError:
                self.logger.error("Couldn't convert podcast episode %s", episode)
                continue
            if isinstance(ma_episode, PodcastEpisode):
                ma_episode.season = season_num
                ma_episode.position = position
                yield ma_episode

    @use_cache(expiration=Constants.SHORT_EXPIRATION)
    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get full radio details by id."""
        self.logger.debug("Getting radio for %s", prov_radio_id)
        try:
            station = await self.client.stations.get_station(prov_radio_id, include_stream=True)
        except exceptions.NotFoundError as e:
            raise MediaNotFoundError(e) from e
        except exceptions.SoundsException as e:
            raise MusicAssistantError(e) from e

        if station:
            ma_radio = await self.adaptor.new_object(station, force_type=Radio)
            if ma_radio and isinstance(ma_radio, Radio):
                return ma_radio

        self.logger.error("Failed to retrieve station with details: %s", station)
        raise MediaNotFoundError(f"No valid radio stream found for {prov_radio_id}")

    @property
    def is_streaming_provider(self) -> bool:
        """Return True as the provider is a streaming provider."""
        return True

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this provider's available recommendation rows, without items."""
        if not self.client.is_signed_in:
            return []
        return await self._recommendation_rows_from_payload()

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if not self.client.is_signed_in:
            return UniqueList()
        return await self._recommendation_items_from_payload(item_id)

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. provider_id://artists).
        """
        return await self.browse_manager.browse(path)

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve the API's 'My Sounds > Subscribed' contents."""
        if not self.password:
            return
        for programme in await self.client.personal.get_subscriptions():
            if isinstance(
                podcast := await self.adaptor.new_object(programme, force_type=Podcast), Podcast
            ):
                yield podcast

    async def search(
        self, search_query: str, media_types: list[MediaType] | None, limit: int = 5
    ) -> SearchResults:
        """Perform search for BBC Sounds content."""
        results = SearchResults()
        search_result = await self.client.content.search(search_query)
        self.logger.debug(search_result)

        if media_types is None or MediaType.RADIO in media_types:
            radios = [await self.adaptor.new_object(radio) for radio in search_result.stations]
            results.radio = [radio for radio in radios if isinstance(radio, Radio)]

        if media_types is None or MediaType.PODCAST in media_types:
            podcasts = [await self.adaptor.new_object(show) for show in search_result.shows]
            results.podcasts = [podcast for podcast in podcasts if isinstance(podcast, Podcast)]

        return results

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """Handle callback when a (playable) media item has been played."""
        # live programme ids are not known to the BBC, even when the programme has ended and
        # was played from its on-demand version
        if self.client.is_signed_in and not LiveProgrammeId.parse(prov_item_id):
            if media_type != MediaType.RADIO:
                # Handle Sounds API play status updates
                action = None

                if is_playing:
                    action = PlayStatus.STARTED if position < 30 else PlayStatus.HEARTBEAT
                elif fully_played:
                    action = PlayStatus.ENDED
                else:
                    action = PlayStatus.PAUSED

                if action:
                    try:
                        vpid = await self.stream_manager._get_vpid(prov_item_id)
                        if not vpid:
                            self.logger.debug("No version pid for %s", prov_item_id)
                            return
                        success = await self.client.playback.update_episode_play_status(
                            pid=prov_item_id, vpid=vpid, action=action, elapsed_time=position
                        )
                        self.logger.debug("Updated play status: %s", success)
                    except exceptions.SoundsException as e:
                        if is_playing:
                            # the next report follows
                            self.logger.exception("Error updating play status")
                            return
                        if isinstance(e, exceptions.NotFoundError):
                            raise MediaNotFoundError(e) from e
                        raise ProviderUnavailableError(e) from e

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of a programme on air now, from its start plus the seek position.

        :param streamdetails: Stream details of the programme.
        :param seek_position: Position within the programme to start from, in seconds.
        """
        async for chunk in self.stream_manager.get_audio_stream(streamdetails, seek_position):
            yield chunk

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a track/radio."""
        return await self.stream_manager.get_stream_details(item_id, media_type)

    async def handle_menu_action(
        self, action_id: str, uri: str, player_id: str | None
    ) -> ConfigActionResult | None:
        """Handle a menu action from manifest's menu_actions."""
        if action_id != "listen_from_start":
            return await super().handle_menu_action(action_id, uri, player_id)
        return await self._listen_from_start(uri, player_id)

    async def live_programme(self, programme_id: LiveProgrammeId) -> ScheduleItem | RadioShow:
        """
        Find a programme played from the live stream in its station's schedule.

        :param programme_id: The programme's broadcast slot.
        """
        episode_date = (
            datetime.from_utc_timestamp(programme_id.start)
            .astimezone(SCHEDULE_TIMEZONE)
            .date()
            .isoformat()
        )
        schedule = await self.client.schedules.get_schedule(
            station_id=programme_id.station_id, date=episode_date
        )
        # a programme that has aired is listed as a RadioShow rather than a ScheduleItem
        for item in schedule.sub_items if schedule and schedule.sub_items else []:
            # Match on start time too, as pid can be rebroadcast at different times,
            # albeit unlikely to be twice in the same day
            if (
                isinstance(item, (ScheduleItem, RadioShow))
                and item.item_id == programme_id.pid
                and item.start is not None
                and int(item.start.timestamp()) == programme_id.start
            ):
                return item
        raise MediaNotFoundError(
            f"Programme {programme_id.pid} not found in the {episode_date} schedule"
        )

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, dt | None]:
        """
        If logged in, get the API's version of the episode's resume position.

        :param item_id: The pid of the episode.
        :param media_type: The media type of the item.
        """
        if not self.client.is_signed_in or LiveProgrammeId.parse(item_id):
            raise NotImplementedError
        try:
            episode = await self.client.content.get_by_pid(item_id)
        except exceptions.SoundsException as err:
            self.logger.debug("No progress from BBC Sounds for %s: %s", item_id, err)
            raise NotImplementedError from err
        progress = episode.progress if isinstance(episode, PlayableItem) else None
        if progress:
            self.logger.debug("Got progress from BBC Sounds for %s: %s", item_id, progress)
        # the API doesn't say when the progress was set, or that an episode was finished
        return False, progress.value * 1000 if progress else 0, None

    async def _listen_from_start(
        self, uri: str, player_id: str | None
    ) -> ConfigActionResult | None:
        """Handle a 'listen from start' menu request."""
        if not player_id:
            return None
        item = await self.mass.music.get_item_by_uri(uri)
        if isinstance(item, BrowseFolder):
            return None
        provider_mapping = next(
            (m for m in item.provider_mappings if m.provider_instance == self.instance_id), None
        )
        if provider_mapping is None:
            raise MediaNotFoundError(f"Couldn't find station {item.name}")
        try:
            current_programme = await self.client.schedules.on_air(provider_mapping.item_id)
            if current_programme is None:
                raise MediaNotFoundError(f"Nothing is on air on {item.name}")
            playable_version = await self.adaptor.new_live_programme(current_programme)
        except (exceptions.SoundsException, ConversionError) as err:
            raise MusicAssistantError(
                f"Error when trying to play from start on {item.name}"
            ) from err
        await self.mass.player_queues.play_media(
            self.mass.player_queues.queue_id_for(player_id),
            playable_version,
            option=QueueOption.PLAY,
            start_position=0,
        )
        return None

    def _create_managers(self) -> None:
        self.adaptor = Adaptor(self)
        self.now_playing = NowPlayingManager(self)
        self.stream_manager = StreamManager(self, self.now_playing)
        self.browse_manager = BrowseManager(self)

    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch the recommendation menu folders, with items."""
        self.logger.debug("Getting recommendations from API")
        folders: list[RecommendationFolder] = []

        for item in await self.client.get_recommendation_folders():
            folder = await self.adaptor.new_object(item, force_type=RecommendationFolder)
            if isinstance(folder, RecommendationFolder):
                folder.enabled_by_default = len(folders) < DEFAULT_ENABLED_RECOMMENDATION_ROWS
                folders.append(folder)
        return folders

    @use_cache(expiration=Constants.SHORT_EXPIRATION)
    async def _get_live_programme_episode(self, programme_id: LiveProgrammeId) -> PodcastEpisode:
        """Get the episode of a programme that is (or was) played from the live stream."""
        return await self.adaptor.new_live_programme(await self.live_programme(programme_id))

    @use_cache(expiration=Constants.DEFAULT_EXPIRATION, cache_checksum="v3")
    async def _get_on_demand_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get the details of an on-demand podcast episode or radio show by id."""
        self.logger.debug("Getting podcast episode for %s", prov_episode_id)
        try:
            episode = await self.client.content.get_by_pid(prov_episode_id)
        except exceptions.NotFoundError as e:
            raise MediaNotFoundError(e) from e
        except exceptions.SoundsException as e:
            raise MusicAssistantError(e) from e

        # This can return a mixture of episode/clip types
        if not isinstance(episode, EpisodeTypes):
            raise UnplayableMediaError(
                f"Unexpected type {type(episode).__name__} for episode {prov_episode_id}"
            )
        # A previously-aired radio show fetched by its pid has no schedule time, only its
        # release date, so use the broadcast time kept when its schedule was browsed
        if isinstance(episode, RadioShow) and not episode.start:
            broadcast_time = await self.mass.cache.get(
                key=broadcast_time_cache_key(prov_episode_id), provider=self.domain
            )
            if broadcast_time:
                episode.start, episode.end = (
                    datetime.from_iso_string(time) if time else None for time in broadcast_time
                )
        ma_episode = await self.adaptor.new_object(
            episode, force_type=PodcastEpisode, title_parts=TitleParts.EPISODE_DETAILS
        )
        if not ma_episode:
            raise MediaNotFoundError(f"Podcast episode {prov_episode_id} not found")
        if type(ma_episode) is not PodcastEpisode:
            raise UnplayableMediaError(f"Incorrect format for episode {prov_episode_id}")
        return ma_episode
