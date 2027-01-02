"""
Deezer provider - provider facade.

Thin facade that delegates to specialized manager classes:
- DeezerMediaManager: library, search, item getters, mutations
- DeezerBrowseManager: browse tree, recommendations, virtual playlists
- DeezerStreamingManager: streaming, decryption, playback callbacks
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, NoReturn

from deezer_python_gql import GraphQLClientAuthError, GraphQLClientError
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ArtistType, ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import LoginFailed

from music_assistant.constants import CONF_ENTRY_UNOFFICIAL_PROVIDER
from music_assistant.helpers.app_vars import app_var
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin

from .browse import DeezerBrowseManager
from .constants import (
    API_RATE_LIMIT,
    API_RATE_PERIOD,
    CONF_QUALITY,
    CONF_SYNC_QUEUE,
    DECRYPT_KEY_ERROR,
    DECRYPT_KEY_LENGTH,
)
from .gql_client import ThrottledGQLClient
from .gw_client import (
    DeezerGWAuthError,
    DeezerGWError,
    DeezerGWNoSubscriptionError,
    GWClient,
)
from .media import DeezerMediaManager
from .rest_client import DeezerRESTClient
from .streaming import DeezerStreamingManager

if TYPE_CHECKING:
    from music_assistant_models.enums import ExternalID
    from music_assistant_models.media_items import (
        Album,
        Artist,
        Audiobook,
        BrowseFolder,
        ItemMapping,
        MediaItemType,
        Playlist,
        Podcast,
        PodcastEpisode,
        Radio,
        RecommendationFolder,
        SearchResults,
        Track,
        UniqueList,
    )
    from music_assistant_models.streamdetails import StreamDetails

SUPPORTED_FEATURES = {
    ProviderFeature.TRACK_BY_EXTERNAL_ID,
    ProviderFeature.ALBUM_BY_EXTERNAL_ID,
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.LIBRARY_ALBUMS_EDIT,
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    ProviderFeature.LIBRARY_ARTISTS_EDIT,
    ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    ProviderFeature.FAVORITE_ARTISTS_EDIT,
    ProviderFeature.ALBUM_METADATA,
    ProviderFeature.TRACK_METADATA,
    ProviderFeature.ARTIST_METADATA,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.PLAYLIST_TRACKS_MOVE,
    ProviderFeature.PLAYLIST_CREATE,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.SIMILAR_ARTISTS,
    ProviderFeature.LYRICS,
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.LIBRARY_PODCASTS_EDIT,
    ProviderFeature.LIBRARY_AUDIOBOOKS,
    ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT,
    ProviderFeature.AUTHOR_AUDIOBOOKS,
}

CONF_ARL_TOKEN = "arl_token"  # noqa: S105 - config key
CONF_FAMILY_PROFILE = "family_profile"


class DeezerProvider(RecommendationPayloadMixin, MusicProvider):
    """
    Deezer provider support.

    Delegates to specialized manager classes for clean separation of concerns.
    """

    gql_client: ThrottledGQLClient
    gw_client: GWClient
    rest_client: DeezerRESTClient
    media_manager: DeezerMediaManager
    browse_manager: DeezerBrowseManager
    streaming_manager: DeezerStreamingManager
    user_id: str

    @property
    def stream_format_supersedes_catalog(self) -> bool:
        """Return True: Deezer's format names do not give the full format."""
        return True

    @property
    def supported_artist_types(self) -> set[ArtistType]:
        """Return the artist types: audiobook authors are artists of their own."""
        return {ArtistType.SINGER, ArtistType.AUTHOR}

    @property
    def unskippable_sync_errors(self) -> tuple[type[Exception], ...]:
        """Return the errors a library sync must not swallow as an item failure."""
        # a rejected ARL fails every item, sync_library unloads the provider instead
        return (GraphQLClientAuthError, DeezerGWAuthError)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            CONF_ENTRY_UNOFFICIAL_PROVIDER,
            ConfigEntry(
                key=CONF_QUALITY,
                type=ConfigEntryType.STRING,
                default_value="FLAC_24",
                options=[
                    ConfigValueOption("FLAC_24"),
                    ConfigValueOption("FLAC"),
                    ConfigValueOption("MP3_320"),
                ],
            ),
            ConfigEntry(
                key=CONF_SYNC_QUEUE,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async init of the Deezer provider."""
        arl_token = str(self.get_setup_value(CONF_ARL_TOKEN))
        # a Family profile has no ARL of its own, it is reached through the admin's ARL
        family_profile = str(self.get_setup_value(CONF_FAMILY_PROFILE) or "")
        quality = str(self.config.get_value(CONF_QUALITY))
        throttler = ThrottlerManager(rate_limit=API_RATE_LIMIT, period=API_RATE_PERIOD)

        try:
            self.gql_client = ThrottledGQLClient(
                arl=arl_token,
                session=self.mass.http_session,
                throttler=throttler,
                account_id=family_profile,
            )
            logging.getLogger("deezer_python_gql").setLevel(self.logger.level + 10)
            me = await self.gql_client.get_me()
            if not me:
                msg = "Authentication returned no user data"
                raise GraphQLClientError(msg)  # noqa: TRY301 - converted to LoginFailed below
            self.user_id = me.id
            self.gw_client = GWClient(
                self.mass.http_session,
                arl_token,
                family_profile,
                max_format=quality,
                throttler=throttler,
            )
            await self.gw_client.setup()
        except DeezerGWNoSubscriptionError as err:
            self.logger.error("Deezer account has no streamable subscription: %s", err)
            raise LoginFailed(
                "This Deezer account has no subscription that Music Assistant can stream from.",
                translation_key="no_subscription",
                translation_owner=self.translation_owner,
            ) from err
        except DeezerGWAuthError as err:
            self.logger.error("Deezer GW authentication failed: %s", err)
            raise LoginFailed(
                "Deezer could not establish a playback session for this account.",
                translation_key="gw_no_session",
                translation_owner=self.translation_owner,
            ) from err
        except GraphQLClientAuthError as err:
            self.logger.error("Deezer ARL authentication failed: %s", err)
            raise LoginFailed(
                "Deezer could not authenticate with the supplied ARL token.",
                translation_key="arl_rejected",
                translation_owner=self.translation_owner,
            ) from err
        except (GraphQLClientError, DeezerGWError) as err:
            self.logger.error("Deezer authentication failed: %s", err)
            raise LoginFailed(
                "Deezer authentication failed. See the Music Assistant log for the reason.",
                translation_key="auth_failed",
                translation_owner=self.translation_owner,
            ) from err

        if len(app_var("deezer_decrypt_key")) != DECRYPT_KEY_LENGTH:
            self.logger.warning(DECRYPT_KEY_ERROR)

        self.media_manager = DeezerMediaManager(self)
        self.rest_client = DeezerRESTClient(self.mass)
        self.browse_manager = DeezerBrowseManager(self)
        self.streaming_manager = DeezerStreamingManager(self)

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload/close of the provider."""
        await super().unload(is_removed)

    async def sync_library(self, media_type: MediaType) -> None:
        """Run library sync for this provider."""
        try:
            await super().sync_library(media_type)
        except (GraphQLClientAuthError, DeezerGWAuthError) as err:
            self._raise_login_failed(err)

    # -- Library retrieval --

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve all library artists from Deezer."""
        async for item in self.media_manager.get_library_artists():
            yield item

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve all library albums from Deezer."""
        async for item in self.media_manager.get_library_albums():
            yield item

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve all library playlists from Deezer."""
        async for item in self.media_manager.get_library_playlists():
            yield item

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve all library tracks from Deezer."""
        async for item in self.media_manager.get_library_tracks():
            yield item

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve library/subscribed podcasts from Deezer."""
        async for item in self.media_manager.get_library_podcasts():
            yield item

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Retrieve library/subscribed audiobooks from Deezer."""
        async for item in self.media_manager.get_library_audiobooks():
            yield item

    # -- Search --

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Perform search on music provider."""
        return await self.media_manager.search(search_query, media_types, limit)

    # -- Item getters --

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        return await self.media_manager.get_artist(prov_artist_id)

    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        return await self.media_manager.get_album(prov_album_id)

    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        return await self.media_manager.get_track(prov_track_id)

    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """Retrieve a track by ISRC."""
        return await self.media_manager.get_track_by_external_id(external_id, external_id_type)

    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """Retrieve an album by barcode (UPC/EAN)."""
        return await self.media_manager.get_album_by_external_id(external_id, external_id_type)

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        return await self.media_manager.get_playlist(prov_playlist_id)

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """Get full radio/livestream details by id."""
        return await self.media_manager.get_radio(prov_radio_id)

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        return await self.media_manager.get_podcast(prov_podcast_id)

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get (full) podcast episode details by id."""
        return await self.media_manager.get_podcast_episode(prov_episode_id)

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details by id."""
        return await self.media_manager.get_audiobook(prov_audiobook_id)

    # -- Content getters --

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get all tracks in an album."""
        return await self.media_manager.get_album_tracks(prov_album_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        return await self.browse_manager.get_playlist_tracks(prov_playlist_id, page)

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get albums by an artist."""
        return await self.media_manager.get_artist_albums(prov_artist_id)

    async def get_artist_albums_page(
        self, prov_artist_id: str, page_token: str | None
    ) -> tuple[list[Album], str | None]:
        """Get a page of the albums by an artist, newest first."""
        return await self.media_manager.get_artist_albums_page(prov_artist_id, page_token)

    async def get_artist_topalbums(self, prov_artist_id: str) -> list[Album]:
        """Get top albums of an artist."""
        return await self.media_manager.get_artist_topalbums(prov_artist_id)

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get top tracks of an artist."""
        return await self.media_manager.get_artist_toptracks(prov_artist_id)

    async def get_author_audiobooks(self, prov_artist_id: str) -> list[Audiobook]:
        """Get audiobooks by an author."""
        return await self.media_manager.get_author_audiobooks(prov_artist_id)

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all episodes for a given podcast."""
        async for ep in self.media_manager.get_podcast_episodes(prov_podcast_id):
            yield ep

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Retrieve a dynamic list of tracks based on the provided item."""
        return await self.media_manager.get_similar_tracks(prov_track_id, limit)

    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Retrieve a list of artists similar to the provided artist."""
        return await self.media_manager.get_similar_artists(prov_artist_id, limit)

    # -- Library mutations --

    async def library_add(self, item: MediaItemType) -> bool:
        """Add an item to the provider's library/favorites."""
        return await self.media_manager.library_add(item)

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove an item from the provider's library/favorites."""
        return await self.media_manager.library_remove(prov_item_id, media_type)

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """Ban or unban a track or artist from the user's Deezer recommendations."""
        await self.media_manager.set_favorite(prov_item_id, media_type, favorite)

    # -- Playlist CRUD --

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        await self.media_manager.add_playlist_tracks(prov_playlist_id, prov_track_ids)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        await self.media_manager.remove_playlist_tracks(prov_playlist_id, positions_to_remove)

    async def forget_playlist_tracks(self, prov_playlist_id: str) -> None:
        """Drop what is kept of a playlist's tracks, so the next read fetches them anew."""
        await self.browse_manager.forget_playlist_tracks(prov_playlist_id)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one track of a playlist to another position (both 1-based)."""
        await self.media_manager.move_playlist_track(prov_playlist_id, from_position, to_position)

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """Create a new playlist on provider with given name."""
        return await self.media_manager.create_playlist(name, media_types)

    # -- Browse & Recommendations --

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """Browse Deezer content."""
        return await self.browse_manager.browse(path, super().browse)

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get Deezer's available recommendation rows, without items."""
        return await self.browse_manager.get_recommendations()

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        return await self.browse_manager.get_recommendation_items(item_id)

    # -- Streaming --

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """Get the resume position for a podcast episode."""
        return await self.streaming_manager.get_resume_position(item_id, media_type)

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """Handle callback when a podcast episode has been played or is playing."""
        try:
            await self.streaming_manager.on_played(
                media_type, prov_item_id, fully_played, position, media_item, is_playing
            )
        except (GraphQLClientAuthError, DeezerGWAuthError) as err:
            self._raise_login_failed(err)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        try:
            return await self.streaming_manager.get_stream_details(item_id, media_type)
        except (GraphQLClientAuthError, DeezerGWAuthError) as err:
            self._raise_login_failed(err)

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Return the audio stream for the provider item."""
        async for chunk in self.streaming_manager.get_audio_stream(streamdetails, seek_position):
            yield chunk

    async def on_stream_started(self, streamdetails: StreamDetails) -> None:
        """Handle callback when a track starts playing."""
        await self.streaming_manager.on_stream_started(streamdetails)

    async def on_streamed(self, streamdetails: StreamDetails) -> None:
        """Handle callback when an item completed streaming."""
        await self.streaming_manager.on_streamed(streamdetails)

    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch the recommendation folders fed by the shared gql recommendations payload."""
        return await self.browse_manager._fetch_recommendation_payload()

    def _raise_login_failed(self, err: Exception) -> NoReturn:
        """
        Hand the provider back to the user once Deezer rejects the account while it runs.

        Every following call fails the same way until the ARL is replaced. The error is
        reported like the same failure during setup.

        :param err: The authentication error Deezer returned.
        """
        if isinstance(err, DeezerGWAuthError):
            login_failed = LoginFailed(
                "Deezer could not establish a playback session for this account.",
                translation_key="gw_no_session",
                translation_owner=self.translation_owner,
            )
        else:
            login_failed = LoginFailed(
                "Deezer could not authenticate with the supplied ARL token.",
                translation_key="arl_rejected",
                translation_owner=self.translation_owner,
            )
        if self.available:
            self.logger.error("Deezer rejected the login: %s", err)
            self.unload_with_error(login_failed)
        raise login_failed from err
