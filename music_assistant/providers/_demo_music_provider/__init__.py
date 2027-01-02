"""
DEMO/TEMPLATE Music Provider for Music Assistant.

This is an empty music provider with no actual implementation.
Its meant to get started developing a new music provider for Music Assistant.

Use it as a reference to discover what methods exists and what they should return.
Also it is good to look at existing music providers to get a better understanding,
due to the fact that providers may be flexible and support different features.

If you are relying on a third-party library to interact with the music source,
you can then reference your library in the manifest in the requirements section,
which is a list of (versioned!) python modules (pip syntax) that should be installed
when the provider is selected by the user.

Please keep in mind that Music Assistant is a fully async application and all
methods should be implemented as async methods. If you are not familiar with
async programming in Python, we recommend you to read up on it first.
If you are using a third-party library that is not async, you will need to use the
helper methods such as asyncio.to_thread or the create_task in the mass object to wrap
the calls to the library in a thread.

To add a new provider to Music Assistant, you need to create a new folder
in the providers folder with the name of your provider (e.g. 'my_music_provider').
In that folder you should create (at least) a __init__.py file and a manifest.json file.

As the provider gets bigger it is preferred to split it up. Start with __init__.py,
constants.py and provider.py. Other often used files are helpers.py, parsers.py and
streaming.py

Optional, but strongly desired, are icon.svg and icon_monochrome.svg files that will be used
as the icon for the provider in the UI (plus icon_dark.svg when icon.svg does not read on a
dark background), but if this is not possible then we also support a material design icon
in the manifest.json file.

IMPORTANT NOTE:
We strongly recommend developing on either macOS or Linux and start your development
environment by running the setup.sh script in the scripts folder of the repository.
This will create a virtual environment and install all dependencies needed for development.
See also our guide for more information:
https://contributors.music-assistant.io/providers/music-provider/

"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from music_assistant_models.enums import ContentType, MediaType, ProviderFeature, StreamType
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemTranscriptCue,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import (
        ConfigActionResult,
        ConfigEntry,
        ProviderConfig,
    )
    from music_assistant_models.enums import PlaybackState
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.music_provider import PlayReport
    from music_assistant.models.troubleshoot import TroubleshootProblem


SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.ARTIST_PLAYLISTS,
    ProviderFeature.LIBRARY_ARTISTS_EDIT,
    ProviderFeature.LIBRARY_ALBUMS_EDIT,
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
    ProviderFeature.SIMILAR_TRACKS,
    # MANDATORY
    # this constant should contain a set of provider-level features
    # that your music provider supports or an empty set if none.
    # for example 'ProviderFeature.BROWSE' if you can browse the provider's items.
    # see the ProviderFeature enum for all available features
    # the 'provides' of manifest.json lists the media types a user looks for the provider
    # under, for discovery only, before the provider is loaded; these features decide what
    # it does. leave out what depends on the account; a provider the user points at one kind
    # of content (such as a folder of music or audiobooks) lists every kind it can be set up for.
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    # setup is called when the user wants to setup a new provider instance.
    # you are free to do any preflight checks here and but you must return
    #  an instance of the provider.
    return MyDemoMusicprovider(mass, manifest, config, SUPPORTED_FEATURES)


class MyDemoMusicprovider(MusicProvider):
    """
    Example/demo Music provider.

    Note that this is always subclassed from MusicProvider,
    which in turn is a subclass of the generic Provider model.

    The base implementation already takes care of some convenience methods,
    such as the mass object and the logger. Take a look at the base class
    for more information on what is available.

    Just like with any other subclass, make sure that if you override
    any of the default methods (such as __init__), you call the super() method.
    In most cases its not needed to override any of the builtin methods and you only
    implement the abc methods with your actual implementation.
    """

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the (options) config entries for this (existing) provider instance.

        This is called only for an already set-up instance to render its options page,
        so you can read the current values with ``self.get_config_value`` and inspect
        capabilities with ``self.supported_features``. Return an empty tuple when the
        provider has no options.

        One-time setup input (credentials, tokens, an OAuth/QR login, picking a device,
        ...) is NOT collected here - it is collected by the interactive setup flow in
        ``setup_flow.py`` (see the ``run_setup`` function there). If your provider needs
        no setup input at all, simply omit ``setup_flow.py``.

        For one-shot buttons (e.g. "clear cache") add a ``ConfigEntryType.ACTION`` entry
        here and handle its press in ``handle_config_action`` below.
        """
        return ()

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """
        Handle a one-shot ACTION button press from the options page.

        Run the side effect for the pressed ``action`` (the ``action`` id of one of the
        ``ConfigEntryType.ACTION`` entries returned by ``get_config_entries``) and return
        None: the action is a one-off, with nothing to re-render. Raise (typically
        ``ActionUnavailable``) to report that the action could not run. Return config
        entries only when the options page must re-render with different entries.
        Delegate unknown actions to ``super()`` (which raises ``ActionUnavailable``).

        Remove this method entirely when your provider declares no ACTION entries.
        """
        return await super().handle_config_action(action)

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """
        Return the problems the troubleshooter offers for this provider, as they apply right now.

        Each problem shows as a card next to the ones the troubleshooter offers itself, such as
        an error or something missing from the library. Picking it offers the settings it names,
        set to the proposed values (None leaves the value to the user), and saves what the user
        submits. Label the card in ``strings.json`` under
        ``config_entries.troubleshoot_problem.options.<id>`` and explain the change under
        ``config_entries.troubleshoot_<id>.label``. For the details, see
        https://contributors.music-assistant.io/providers/troubleshooter-problems/

        Remove this method entirely when your provider has no problems of its own to offer.
        """
        # example: a provider whose fast mode is experimental offers the stable one, as long as
        # the fast one is in use
        # if self.get_config_value("stream_mode") == "fast":
        #     return [TroubleshootProblem("tracks_do_not_start", settings={"stream_mode": "stable"})]
        return []

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        # OPTIONAL
        # this is an optional method that you can implement if
        # relevant or leave out completely if not needed.
        # In most cases this can be omitted for music providers.

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        Called when provider is deregistered (e.g. MA exiting or config reloading).
        is_removed will be set to True when the provider is removed from the configuration.
        """
        # OPTIONAL
        # This is an optional method that you can implement if
        # relevant or leave out completely if not needed.
        # It will be called when the provider is unloaded from Music Assistant.
        # for example to disconnect from a service or clean up resources.

    @property
    def is_streaming_provider(self) -> bool:
        """
        Return True if the provider is a streaming provider.

        This literally means that the catalog is not the same as the library contents.
        For local based providers (files, plex), the catalog is the same as the library content.
        It also means that data is if this provider is NOT a streaming provider,
        data cross instances is unique, the catalog and library differs per instance.

        Setting this to True will only query one instance of the provider for search and lookups.
        Setting this to False will query all instances of this provider for search and lookups.
        """
        # For streaming providers return True here but for local file based providers return False.
        return True

    @property
    def supported_media_types(self) -> set[MediaType]:
        """
        Return the media types this provider can serve.

        Defaults to the media types the provider declares library support for.
        Override for providers that can serve (search/stream) media types they
        cannot list as library items, so they are eligible for search-based
        lookups such as cross-provider matching and versions.
        """
        # OPTIONAL - the default (derived from the LIBRARY_* features) is usually correct.
        return super().supported_media_types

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
        # OPTIONAL
        # Will only be called if you reported the SEARCH feature in the supported_features.
        # It allows searching your provider for media items.
        # See the model for SearchResults for more information on what to return, but
        # in general you should return a list of MediaItems for each media type.
        # For radio, a simple search of the available channel names is acceptable
        return SearchResults()

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve library artists from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_ARTISTS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite artists from your provider.
        # Warning: Async generator:
        # You should yield Artist objects for each artist in the library.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield Artist(
            # A simple example of an artist object,
            # you should replace this with actual data from your provider.
            # Explore the Artist model for all options and descriptions.
            item_id="123",
            provider=self.instance_id,
            name="Artist Name",
            provider_mappings={
                ProviderMapping(
                    # A provider mapping is used to provide details about this item on this provider
                    # Music Assistant differentiates between domain and instance id to account for
                    # multiple instances of the same provider.
                    # The instance_id is auto generated by MA.
                    item_id="123",
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    # set 'available' to false if the item is (temporary) unavailable
                    available=True,
                    audio_format=AudioFormat(
                        # provide details here about sample rate etc. if known
                        content_type=ContentType.FLAC,
                    ),
                )
            },
        )

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library albums from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_ALBUMS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite albums from your provider.
        # Warning: Async generator:
        # You should yield Album objects for each album in the library.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_TRACKS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite tracks from your provider.
        # Warning: Async generator:
        # You should yield Track objects for each track in the library.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve library/subscribed playlists from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_PLAYLISTS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite playlists from your provider.
        # Warning: Async generator:
        # You should yield Playlist objects for each playlist in the library.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_library_radios(self) -> AsyncGenerator[Radio]:
        """Retrieve library/subscribed radio stations from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_RADIOS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite radio stations from your provider.
        # To be clear, this is only implemented (and the LIBRARY_RADIOS feature declared
        # if the originating provider supports the concept of favourites or a library of
        # its own. This method synchronises the providers library with MA's library. It
        # is not acceptable to automatically add all channels to the users library.

        # Warning: Async generator:
        # You should yield Radio objects for each radio station in the library.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Retrieve library/subscribed audiobooks from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_AUDIOBOOKS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/favorite audiobooks from your provider.
        # Warning: Async generator:
        # You should yield Audiobook objects for each audiobook in the library.
        # Authors and narrators go in the 'authors' and 'narrators' of the Audiobook as
        # plain strings, unless you override supported_artist_types to include
        # ArtistType.AUTHOR or ArtistType.NARRATOR: then they must be Artist objects of
        # that type. The chapters go in 'metadata.chapters'.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve library/subscribed podcasts from the provider."""
        # OPTIONAL
        # Will only be called if you reported the LIBRARY_PODCASTS feature
        # in the supported_features and you did not override the default sync method.
        # It allows retrieving the library/subscribed podcasts from your provider.
        # Warning: Async generator:
        # You should yield Podcast objects for each podcast in the library.
        # Only the podcasts themselves are synced: their episodes are never stored in the
        # library and are fetched through get_podcast_episodes when needed.
        # NOTE: This is only called on each full sync of the library (at the specified interval).
        # You are free to implement caching in your provider, as long as you return all items
        # on each call. The Music Assistant will take care of adding/removing items from the
        # library based on the returned items in the (default) 'sync_library' method.
        # If you need more fine grained control over the sync process, you can override
        # the 'sync_library' method.
        yield  # type: ignore[misc]

    async def get_artist(self, prov_artist_id: str) -> Artist:  # type: ignore[empty-body]
        """Get full artist details by id."""
        # Get full details of a single Artist.
        # Mandatory only if you reported LIBRARY_ARTISTS in the supported_features.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:  # type: ignore[empty-body]
        """Get a list of all albums for the given artist."""
        # Get a list of all albums for the given artist.
        # Mandatory only if you reported ARTIST_ALBUMS in the supported_features.
        # NOTE: When the API pages through the discography, stop at ARTIST_ALBUMS_LIMIT
        # releases (music_assistant.models.music_provider) to keep the request count bounded.
        # To let someone scroll on through a longer discography (newest first), also override
        # get_artist_albums_page, which returns a page and the token of the next one.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 24, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:  # type: ignore[empty-body]
        """Get a list of most popular tracks for the given artist."""
        # Get a list of most popular tracks for the given artist.
        # Mandatory only if you reported ARTIST_TOPTRACKS in the supported_features.
        # Note that (local) file based providers will simply return all artist tracks here.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 24, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def get_artist_playlists(self, prov_artist_id: str) -> list[Playlist]:  # type: ignore[empty-body]
        """Get a list of playlists for the given artist."""
        # Get the playlists your service lists for the given artist: playlists made by the
        # artist or playlists that feature the artist.
        # Mandatory only if you reported ARTIST_PLAYLISTS in the supported_features.
        # NOTE: At most 100 playlists are used, so do not request more than that.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 24, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def get_album(self, prov_album_id: str) -> Album:  # type: ignore[empty-body]
        """Get full album details by id."""
        # Get full details of a single Album.
        # Mandatory only if you reported LIBRARY_ALBUMS in the supported_features.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.

    async def get_track(self, prov_track_id: str) -> Track:  # type: ignore[empty-body]
        """Get full track details by id."""
        # Get full details of a single Track.
        # Mandatory only if you reported LIBRARY_TRACKS in the supported_features.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:  # type: ignore[empty-body]
        """Get full playlist details by id."""
        # Get full details of a single Playlist.
        # Mandatory only if you reported LIBRARY_PLAYLISTS in the supported
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.

    async def get_radio(self, prov_radio_id: str) -> Radio:  # type: ignore[empty-body]
        """Get full radio details by id."""
        # Get full details of a single Radio station.
        # Mandatory only if you reported LIBRARY_RADIOS in the supported_features.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:  # type: ignore[empty-body]
        """Get full audiobook details by id."""
        # Get full details of a single Audiobook, including its chapters (if any).
        # Mandatory only if you reported LIBRARY_AUDIOBOOKS in the supported_features.
        # NOTE: Always cache the result, so the provider's API is not called again for
        # data Music Assistant already has. The @use_cache decorator from
        # music_assistant.controllers.cache does this for you.
        # Keep the listening progress of the user (fully_played, resume_position_ms) out of
        # a cached result.

    async def get_author_audiobooks(self, prov_artist_id: str) -> list[Audiobook]:  # type: ignore[empty-body]
        """Get a list of all audiobooks for the given author."""
        # Get a list of all audiobooks for the given author.
        # This only applies if your provider has authors as Artist objects, see
        # get_library_audiobooks. It is only called if you reported the
        # AUTHOR_AUDIOBOOKS feature in the supported_features. Without it Music Assistant
        # lists the audiobooks of the author that are in its library.
        # NOTE: When the API pages through the audiobooks of the author, stop at
        # ARTIST_ALBUMS_LIMIT audiobooks (music_assistant.models.music_provider) to keep the
        # request count bounded.
        # NOTE: Always cache the result, so the provider's API is not called again for
        # data Music Assistant already has. The @use_cache decorator from
        # music_assistant.controllers.cache does this for you.

    async def get_narrator_audiobooks(self, prov_artist_id: str) -> list[Audiobook]:  # type: ignore[empty-body]
        """Get a list of all audiobooks for the given narrator."""
        # Get a list of all audiobooks for the given narrator.
        # This only applies if your provider has narrators as Artist objects, see
        # get_library_audiobooks. It is only called if you reported the
        # NARRATOR_AUDIOBOOKS feature in the supported_features. Without it Music Assistant
        # lists the audiobooks of the narrator that are in its library.
        # NOTE: When the API pages through the audiobooks of the narrator, stop at
        # ARTIST_ALBUMS_LIMIT audiobooks (music_assistant.models.music_provider) to keep the
        # request count bounded.
        # NOTE: Always cache the result, so the provider's API is not called again for
        # data Music Assistant already has. The @use_cache decorator from
        # music_assistant.controllers.cache does this for you.

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:  # type: ignore[empty-body]
        """Get full podcast details by id."""
        # Get full details of a single Podcast.
        # Mandatory only if you reported LIBRARY_PODCASTS in the supported_features.
        # NOTE: Always cache the result, so the provider's API is not called again for
        # data Music Assistant already has. The @use_cache decorator from
        # music_assistant.controllers.cache does this for you.

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all PodcastEpisodes for given podcast id."""
        # Get all episodes of a given podcast.
        # Mandatory only if you reported LIBRARY_PODCASTS in the supported_features.
        # Warning: Async generator:
        # You should yield PodcastEpisode objects for each episode of the podcast.
        # IMPORTANT: Set the 'position' of each episode so that the oldest episode has the
        # lowest number and the newest the highest. The episode listing is sorted on it, so
        # do not number the episodes by the order your API happens to return them in.
        # rank_episodes_by_date in music_assistant.helpers.podcast_parsers works the positions
        # out from the publication dates. Leave the position at 0 where it is unknown.
        # See also:
        # https://contributors.music-assistant.io/providers/music-provider/#podcast-episodes
        # NOTE: Episodes are not stored in the library, so they are fetched from the provider
        # whenever Music Assistant needs them. Always cache the listing, so the provider's
        # API is not called again for data Music Assistant already has.
        # Keep the listening progress of the user (fully_played, resume_position_ms) out of
        # a cached result.
        yield  # type: ignore[misc]

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:  # type: ignore[empty-body]
        """Get (full) podcast episode details by id."""
        # Get full details of a single PodcastEpisode.
        # Mandatory only if you reported LIBRARY_PODCASTS in the supported_features.
        # NOTE: Always cache the result, so the provider's API is not called again for
        # data Music Assistant already has. The @use_cache decorator from
        # music_assistant.controllers.cache does this for you.

    async def get_podcast_episode_transcript(
        self, prov_episode_id: str
    ) -> tuple[str | None, list[MediaItemTranscriptCue] | None]:
        """
        Get a podcast episode's transcript as (readable text, timed cues).

        Returns (None, None) when the provider has no transcript for the episode.
        """
        # OPTIONAL
        # Only implement this if your provider has transcripts for its episodes,
        # otherwise leave it out completely.
        # Return the transcript as plain readable text, and as a list of timed cues as well
        # if the source has timings. Either one may be None.
        return None, None

    async def get_album_tracks(  # type: ignore[empty-body]
        self,
        prov_album_id: str,
    ) -> list[Track]:
        """Get album tracks for given album id."""
        # Get all tracks for a given album.
        # Mandatory only if you reported ARTIST_ALBUMS in the supported_features.
        # NOTE: Because this is often static data, it is advised to apply caching here
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 24, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def get_playlist_tracks(  # type: ignore[empty-body]
        self,
        prov_playlist_id: str,
        page: int = 0,
    ) -> list[Track]:
        """Get all playlist tracks for given playlist id."""
        # Get all tracks for a given playlist.
        # Mandatory only if you reported LIBRARY_PLAYLISTS in the supported_features.
        # NOTE: It is advised to apply caching here (if possible)
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 3, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to provider's library. Return true on success."""
        # Add an item to your provider's library.
        # This is only called if the provider supports the EDIT feature for the media type.
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from provider's library. Return true on success."""
        # Remove an item from your provider's library.
        # This is only called if the provider supports the EDIT feature for the media type.
        return True

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        # Add track(s) to a playlist.
        # This is only called if the provider supports the PLAYLIST_TRACKS_EDIT feature.

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        # Remove track(s) from a playlist.
        # This is only called if the provider supports the PLAYLIST_TRACKS_EDIT feature.

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:  # type: ignore[empty-body]
        """Create a new playlist on provider with given name."""
        # Create a new playlist on the provider.
        # This is only called if the provider supports the PLAYLIST_CREATE feature.

    async def get_similar_tracks(  # type: ignore[empty-body]
        self, prov_track_id: str, limit: int = 25
    ) -> list[Track]:
        """Retrieve a dynamic list of similar tracks based on the provided track."""
        # Get a list of similar tracks based on the provided track.
        # This is only called if the provider supports the SIMILAR_TRACKS feature.
        # NOTE: It is advised to apply caching here (if possible)
        # to avoid too many calls to the provider's API.
        # You can use the @use_cache decorator from music_assistant.controllers.cache
        # to easily apply caching to this method.
        # As this returns a collection that also serves as good fallback data, decorate it with
        # allow_expired_cache=True, e.g. @use_cache(3600 * 24, allow_expired_cache=True).
        # That serves the stale result instantly while refreshing it in the background.

    async def get_resume_position(  # type: ignore[empty-body]
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """
        Get progress (resume point) details for the given Audiobook or Podcast episode.

        This is a separate call from the regular get_item call to ensure the resume position
        is always up-to-date and because a lot providers have this info present on a dedicated
        endpoint.

        Will be called right before playback starts to ensure the resume position is correct.

        Returns a boolean with the fully_played status
        and an integer with the resume position in ms,
        and an optional timestamp as datetime when this resume position was set.
        """
        # optional function to get the resume position of a audiobook or podcast episode
        # only implement this if your provider supports providing this information!

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a track/radio."""
        # Get stream details for a track, radio, podcast episode or audiobook.
        # Implementing this method is MANDATORY to allow playback.
        # The StreamDetails contain info how Music Assistant can play the item.
        # item_id is the id of the item to play and media_type tells which kind it is,
        # for example an episode id for MediaType.PODCAST_EPISODE.
        # You should return a StreamDetails object here with the info as accurate as possible
        # to allow Music Assistant to process the audio using ffmpeg.
        # IMPORTANT: Streaming providers (ie. is_streaming_provider = True) are NOT allowed
        # to cache any audio data from the provider locally. Streaming providers must always
        # return a valid stream url in the StreamDetails with an optional encryption key in
        # case  of encrypted streams.
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                # provide details here about sample rate etc. if known
                # set content type to unknown to let ffmpeg guess the codec/container
                content_type=ContentType.UNKNOWN,
            ),
            media_type=media_type,
            # streamtype defines how the stream is provided
            # for most providers this will be HTTP but you can also use CUSTOM
            # to provide a custom stream generator in get_audio_stream.
            stream_type=StreamType.HTTP,
            # explore the StreamDetails model and StreamType enum for more options
            # but the above should be the mandatory fields to set.
            allow_seek=True,
            # set allow_seek to True if the stream may be seeked
            can_seek=True,
            # set can_seek to True if the stream supports seeking
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the (custom) audio stream for the provider item.

        Will only be called when the stream_type is set to CUSTOM.
        """
        # this is an async generator that should yield raw audio bytes
        # for the given streamdetails. You can use this to provide a custom
        # stream generator for the audio stream. This is only called when the
        # stream_type is set to CUSTOM in the get_stream_details method.
        yield  # type: ignore[misc]

    async def on_stream_started(
        self,
        streamdetails: StreamDetails,
    ) -> None:
        """
        Handle callback when the first audio of given streamdetails reaches a player.

        Called once per playback, so unlike get_stream_details never for a preload.
        A playback that triggers this callback is followed by at least one on_streamed.
        """
        # This is an OPTIONAL callback that is called when an item starts playing.
        # You can use this e.g. to report the start of playback to the music service.

    async def on_streamed(
        self,
        streamdetails: StreamDetails,
    ) -> None:
        """
        Handle callback when given streamdetails completed streaming.

        To get the number of seconds streamed, see streamdetails.seconds_streamed.
        To get the number of seconds seeked/skipped, see streamdetails.seek_position.
        Note that seconds_streamed is the total streamed seconds, so without seeked time.

        NOTE: Due to internal and player buffering,
        this may be called in advance of the actual completion.
        """
        # This is an OPTIONAL callback that is called when an item has been streamed.
        # You can use this e.g. for playback reporting or statistics.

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
        Handle callback when a (playable) media item has been played.

        This is called by the Queue controller when;
            - a track has been fully played
            - a track has been stopped (or skipped) after being played
            - every 30s when a track is playing

        Fully played is True when the track has been played to the end.

        Position is the last known position of the track in seconds, to sync resume state.
        When fully_played is set to false and position is 0,
        the user marked the item as unplayed in the UI.

        is_playing is True when the track is currently playing.

        media_item is the full media item details of the played/playing track.
        """
        # This is an OPTIONAL callback that is called when an item has been streamed.
        # You can use this e.g. for playback reporting or statistics.

    async def on_played_batch(self, reports: list[PlayReport]) -> None:
        """Handle callback when a user marked several items as played or unplayed at once."""
        # This is an OPTIONAL callback, only override it if the service can take several
        # items in one request. By default each item is handed to on_played.
        await super().on_played_batch(reports)

    async def on_playback_progress(
        self,
        report: MediaItemPlaybackProgressReport,
        prov_item_id: str,
        state: PlaybackState,
    ) -> None:
        """
        Handle callback when the playback of an item this provider streamed progresses.

        Called only on the provider instance that streamed the item, and only once a player
        received audio of it: when it starts, pauses, resumes or stops, when the next item
        starts and every 30s while it plays.

        :param report: The playback progress report; ``player_id`` names the playing player.
        :param prov_item_id: The provider-specific id of the streamed item.
        :param state: PLAYING or PAUSED while the item is current, IDLE once it stopped,
            ended or was skipped.
        """
        # This is an OPTIONAL callback for reporting playback back to the music service,
        # e.g. the device and position the service shows as playing now.

    async def resolve_image(self, path: str) -> str | bytes:
        """
        Resolve an image from an image path.

        This either returns (a generator to get) raw bytes of the image or
        a string with an http(s) URL or local path that is accessible from the server.
        """
        # This is an OPTIONAL method that you can implement to resolve image paths.
        # This is used to resolve image paths that are returned in the MediaItems.
        # You can return a URL to an image or a generator that yields the raw bytes of the image.
        # This will only be called when you set 'remotely_accessible'
        # to false in a MediaItemImage object.
        return path

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. provider_id://artists).
        """
        # Browse your provider's recommendations/media items.
        # This is only called if you reported the BROWSE feature in the supported_features.
        # You should return a list of MediaItems or ItemMappings for the given path.
        # Note that you can return nested levels with BrowseFolder items.

        # Ordinarily if the LIBRARY_* feature is declared then browse()
        # is not implemented here as the MusicProvider base model has a default
        # implementation which calls the get_library_*() methods.
        # In this case the expectation is that adding to the library is done via search().
        # For radio, where the LIBRARY_RADIOS feature is not declared, then browse() should
        # be implemented

        return []

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """
        Get this provider's available recommendation rows, without items.

        Must be fast: return static or cached row descriptors only, without
        live backend calls. The items for a row are fetched separately
        through get_recommendation_items.
        """
        # This is only called if you reported the RECOMMENDATIONS feature
        # in the supported_features.
        # Return one RecommendationFolder per recommendation row, filling in only
        # the descriptor fields and leaving 'items' at its (empty) default, e.g.:
        #     RecommendationFolder(
        #         item_id="new_releases",
        #         provider=self.instance_id,
        #         name="New Releases",
        #         translation_key="new_releases",
        #         icon="mdi-album",
        #         enabled_by_default=False,
        #     )
        # A row is off by default: turning a row on for every user needs the
        # core team's agreement, so a new row stays off (enabled_by_default=False).
        # Keep each row's item_id STABLE across calls and releases: the frontend
        # stores user preferences (such as which rows are enabled) keyed on it.
        # This method must be fast: do NOT perform any backend/network calls here.
        # Local checks are fine, e.g. omitting rows that require a logged-in account.
        # If your provider can only fetch its recommendations as one bulk payload,
        # use the RecommendationPayloadMixin (music_assistant.models.recommendation_payload):
        # implement _fetch_recommendation_payload() and serve this method from
        # _recommendation_rows_from_payload(). List the mixin before the provider base
        # class (class MyProvider(RecommendationPayloadMixin, MusicProvider)) so its
        # unload() override can cancel in-flight payload tasks.
        return []

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        # This is only called if you reported the RECOMMENDATIONS feature
        # in the supported_features.
        # Live backend fetches belong here: match on the given item_id and
        # fetch/build the items for just that row, e.g.:
        #     if item_id == "new_releases":
        #         return UniqueList(await self._fetch_new_releases())
        # An unknown item_id must return an empty UniqueList (do not raise).
        # NOTE: It is advised to apply caching here (if possible) to avoid too
        # many calls to the provider's API. You can use the @use_cache decorator
        # from music_assistant.controllers.cache: it keys on the item_id argument,
        # giving each row its own cache entry.
        # If you use the RecommendationPayloadMixin (see get_recommendations),
        # serve this method from _recommendation_items_from_payload(item_id) instead.
        return UniqueList()

    async def get_library_sync_marker(self, media_type: MediaType) -> str | None:
        """Return a marker of the library listing of the given media type."""
        # Optional: return a cheap marker of your library listing (a single request), for
        # example its total combined with the id of the newest item. It must change whenever
        # the listing changes. A scheduled sync skips a media type whose marker did not change
        # since its last complete sync; a full sync still runs at least once a week.
        # Return None (the default) when your provider cannot tell a change cheaply:
        # every sync then runs in full.
        return None

    async def sync_library(self, media_type: MediaType) -> None:
        """Run library sync for this provider."""
        # Run a full sync of the library for the given media type.
        # This is called by the music controller to sync items from your provider to the MA library.
        # As a generic rule of thumb the default implementation within the MusicProvider
        # base model should be sufficient for most (streaming) providers.
        # If you need to do some custom sync logic, you can override this method.
        # For example the filesystem provider in MA, overrides this method to scan the filesystem.
