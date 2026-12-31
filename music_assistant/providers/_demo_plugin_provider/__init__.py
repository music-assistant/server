"""
DEMO/TEMPLATE Plugin Provider for Music Assistant.

This is an empty plugin provider with no actual implementation.
Its meant to get started developing a new plugin provider for Music Assistant.

Use it as a reference to discover what methods exists and what they should return.
Also it is good to look at existing plugin providers to get a better understanding.

In general, a plugin provider does not have any mandatory implementation details.
It provides additional functionality to Music Assistant and most often it will
interact with the existing core controllers and event logic. For example a Scrobble plugin.

If your plugin needs to communicate with external services or devices, you need to
use a dedicated (async) library for that. You can add these dependencies to the
manifest.json file in the requirements section,
which is a list of (versioned!) python modules (pip syntax) that should be installed
when the provider is selected by the user.

To add a new plugin provider to Music Assistant, you need to create a new folder
in the providers folder with the name of your provider (e.g. 'my_plugin_provider').
In that folder you should create (at least) a __init__.py file and a manifest.json file.

Optional is an icon.svg file that will be used as the icon for the provider in the UI
(plus icon_monochrome.svg, and icon_dark.svg when icon.svg does not read on a dark background),
but we also support that you specify a material design icon in the manifest.json file.

Optional is a strings.json file with the texts of the provider in English, which are
translated into the other languages. This demo keeps the label of its menu action there
(menu_actions.<id>.label), the message its menu action answers with (config_actions.<key>)
and the label of its page (page.label). The descriptions of its tools for AI assistants
(mcp_tools) are English only and stay in manifest.json.

IMPORTANT NOTE:
We strongly recommend developing on either macOS or Linux and start your development
environment by running the setup.sh scripts in the scripts folder of the repository.
This will create a virtual environment and install all dependencies needed for development.
See also our guide for more information:
https://contributors.music-assistant.io/providers/other-providers/#plugin-providers

"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

from aiohttp import web
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import (
    AudioSource,
    Playlist,
    ProviderMapping,
    SearchResults,
    UniqueList,
)
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.uri import parse_uri
from music_assistant.models.media_capabilities import SourceControlValue
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.enums import SourceControl
    from music_assistant_models.media_items import (
        BrowseFolder,
        ItemMapping,
        MediaItemType,
        RecommendationFolder,
        Track,
    )
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


# stable id for the single AudioSource this demo provider exposes;
# combined with the provider instance_id this forms the persistent browse/play uri
# (e.g. `<instance_id>://audio_source/main`) listed when browsing this provider. AudioSource
# items are not favoritable / library-backed in MA core today.
AUDIO_SOURCE_ID = "main"

SUPPORTED_FEATURES = {
    # MANDATORY
    # this constant should contain a set of provider-level features
    # that your provider supports or an empty set if none.
    # see the ProviderFeature enum for all available features.
    # this demo declares two of the plugin-specific features to demonstrate the concept:
    # 'AUDIO_SOURCE' means the provider exposes a (live) audio source to Music Assistant
    # and 'SCROBBLE' means it receives a report of every media item that is played.
    # the 'provides' of manifest.json lists them as 'audio_source' and 'scrobble', for
    # discovery only, before the provider is loaded; these features decide what it does.
    ProviderFeature.AUDIO_SOURCE,
    ProviderFeature.SCROBBLE,
}

# the kinds of media item the page shows, and how many it resolves in one request
PAGE_MEDIA_TYPES: Final = (MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST, MediaType.PLAYLIST)
MAX_PAGE_ITEMS: Final = 25


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    # setup is called when the user wants to setup a new provider instance.
    # you are free to do any preflight checks here and but you must return
    # an instance of the provider.
    return MyDemoPluginprovider(mass, manifest, config, SUPPORTED_FEATURES)


class MyDemoPluginprovider(PluginProvider):
    """
    Example/demo Plugin provider.

    Note that this is always subclassed from PluginProvider,
    which in turn is a subclass of the generic Provider model.

    The base implementation already takes care of some convenience methods,
    such as the mass object and the logger. Take a look at the base class
    for more information on what is available.

    Just like with any other subclass, make sure that if you override
    any of the default methods (such as __init__), you call the super() method.
    In most cases its not needed to override any of the builtin methods and you only
    implement the abc methods with your actual implementation.
    """

    # tracks which player currently owns the exclusive AudioSource. Set in
    # on_source_selected (NOT in get_stream_details, which MA calls once per
    # session rather than for every stream request).
    _in_use_by_player: str | None = None
    # tracks the active stream_session_id for the current stream request.
    # Paired with _in_use_by_player: same-queue reconnects refresh this token
    # without changing _in_use_by_player, so stream loops and generator
    # finallys must guard their lock release on both still matching.
    _active_session_id: str | None = None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the (options) config entries for this (existing) provider instance.

        Return an empty tuple when the provider has no options. Interactive setup
        input (if any) is collected by a ``setup_flow.py`` module; one-shot buttons
        are declared here as ``ConfigEntryType.ACTION`` entries and handled in
        ``handle_config_action``.
        """
        return ()

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        # OPTIONAL
        # this is an optional method that you can implement if
        # relevant or leave out completely if not needed.
        # it will be called after the provider has been fully loaded into Music Assistant.
        # you can use this for instance to trigger custom (non-mdns) discovery of plugins
        # or any other logic that needs to run after the provider is fully loaded.

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        Called when provider is deregistered (e.g. MA exiting or config reloading).
        is_removed will be set to True when the provider is removed from the configuration.
        """
        # OPTIONAL
        # this is an optional method that you can implement if
        # relevant or leave out completely if not needed.
        # it will be called when the provider is unloaded from Music Assistant.
        # this means also when the provider is getting reloaded

    async def handle_menu_action(
        self, action_id: str, uri: str, player_id: str | None
    ) -> ConfigActionResult | None:
        """Run a menu action this provider declares in its manifest, for a media item."""
        # OPTIONAL
        # Implement when manifest.json declares "menu_actions". The app shows those entries
        # in the menu of a media item and the server calls this method of the instance the
        # user chose, so a provider with several instances answers for each of them, and
        # registers nothing itself. The server already checked that the user may use this
        # instance and holds the "scope" of the action, that the uri is of one of its
        # "media_types", and, for an action with "requires_player": true, that player_id is
        # a player the user may use (it is None for any other action). It only checked the
        # kind of item in the uri, not that the item exists or belongs to this provider, so
        # look the item up yourself, as below.
        # Answer nothing, or a ConfigActionResult with a message the app shows and/or a url
        # it opens once; its translation_key is looked up in config_actions of strings.json.
        # A provider that declares a "page" can also answer open_page: a path relative to that
        # page, with an optional query, that the app opens (show_on_page below).
        # Raise a MusicAssistantError to tell the user the action failed: get_item_by_uri
        # below raises MediaNotFoundError for an unknown item.
        if action_id == "show_on_page":
            return ConfigActionResult(open_page=f"item?uri={quote(uri)}")
        if action_id != "show_item":
            return await super().handle_menu_action(action_id, uri, player_id)
        item = await self.mass.music.get_item_by_uri(uri)
        return ConfigActionResult(
            message=f"The demo plugin was asked about {item.name}",
            translation_key="show_item",
            translation_args=[item.name],
        )

    async def handle_mcp_tool(
        self, tool_id: str, arguments: dict[str, Any], player_id: str | None
    ) -> dict[str, Any]:
        """Run a tool for AI assistants this provider declares in its manifest."""
        # OPTIONAL
        # Implement when manifest.json declares "mcp_tools": tools that AI assistants, such as
        # Home Assistant Assist, use through the MCP server of Music Assistant. A tool declares
        # an "id", a "description", the "scope" a user needs, optionally an "input_schema" of
        # its arguments, and "requires_player": true when it acts on a player. The server
        # offers it as "<domain>__<id>", as read-only when its scope ends in ".read", and calls
        # this method of the instance the user picked (the assistant gets an "instance"
        # argument when the user may use several), so the provider registers nothing itself.
        # The server already checked that the user may use this instance and holds the scope
        # of the tool, that the arguments match the input schema (every declared one is in
        # arguments: the passed value, else its default, else None), and, for a tool with
        # "requires_player": true, that player_id is a player the user may use (it is None for
        # any other tool).
        # Return a dict of JSON values for the assistant to read: keep it short and refer to
        # media items by their uri. Raise a MusicAssistantError to tell the assistant the tool
        # failed, with a message it can read.
        # Descriptions are English and are read by a language model: like the results, they
        # only describe the tool and its outcome, never instruct the assistant otherwise.
        if tool_id != "list_sources":
            return await super().handle_mcp_tool(tool_id, arguments, player_id)
        sources: list[dict[str, Any]] = []
        for source in await self.get_audio_sources():
            entry: dict[str, Any] = {
                "uri": source.uri,
                "name": source.name,
                "in_use": self._in_use_by_player is not None,
            }
            if arguments["include_format"]:
                audio_format = next(iter(source.provider_mappings)).audio_format
                entry["audio_format"] = (
                    f"{audio_format.content_type.value}, {audio_format.sample_rate} Hz, "
                    f"{audio_format.bit_depth} bit, {audio_format.channels} channels"
                )
            sources.append(entry)
        return {"sources": sources}

    async def handle_page_request(self, request: web.Request, path: str) -> web.StreamResponse:
        """Serve a request to the page of this provider instance."""
        # OPTIONAL
        # Implement when manifest.json declares a "page", such as a small web interface. The
        # app lists it in its main menu and shows it inside the app, or in a tab of its own,
        # behind a short-lived address for the user who chose it. The server calls this as
        # that user (get_current_user()) for every request to it, with the path after the
        # page's root. The page runs sandboxed: it gets no token and can not reach the app, so
        # it talks to the provider through relative urls to its own sub-paths. PAGE_HTML at the
        # bottom of this file shows what a page can use inside the app.
        if path == "api/status":
            user = get_current_user()
            return web.json_response(
                {
                    "user": user.display_name or user.username if user else "",
                    "source_in_use": self._in_use_by_player is not None,
                }
            )
        if path == "api/items" and request.method == "POST":
            return await self._answer_page_items(request)
        if path in ("", "item"):
            # "item" is the path the show_on_page menu action answers; the page reads its query
            return web.Response(text=PAGE_HTML, content_type="text/html")
        return web.Response(status=404)

    async def get_audio_sources(self) -> list[AudioSource]:
        """Return the AudioSources this plugin currently exposes."""
        # OPTIONAL
        # Will only be called if ProviderFeature.AUDIO_SOURCE is declared.
        #
        # Return one or more AudioSource MediaItems describing the live
        # inputs this plugin offers. AudioSources are listed when browsing this
        # provider and can be played on any player via
        # the standard play_media flow. Capability flags (can_play_pause,
        # can_seek, can_next_previous) drive which control buttons the UI
        # surfaces and which commands the server proxies through to
        # on_source_control.
        #
        # Most plugins expose a single source; for those, build it once in
        # __init__ and return the cached instance here. Plugins that expose
        # multiple sources (e.g. a hardware bridge with multiple inputs) can
        # rebuild the list at call time.
        return [
            AudioSource(
                item_id=AUDIO_SOURCE_ID,
                provider=self.instance_id,
                name=self.name,
                provider_mappings={
                    ProviderMapping(
                        item_id=AUDIO_SOURCE_ID,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                        audio_format=AudioFormat(
                            content_type=ContentType.PCM_S16LE,
                            sample_rate=44100,
                            bit_depth=16,
                            channels=2,
                        ),
                    )
                },
                can_play_pause=False,
                can_seek=False,
                can_next_previous=False,
                exclusive=True,
                allow_external_trigger=False,
            )
        ]

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return StreamDetails for streaming an item owned by this plugin."""
        # OPTIONAL
        # Called for any playable item this plugin exposes; media_type tells you
        # which kind. This demo only has an AudioSource.
        #
        # MUST be side-effect-free — no exclusivity claim, no busy raise.
        # MA calls this once per session, after the first on_source_selected,
        # and reuses the result for every later stream request of the session.
        # Ownership is claimed in on_source_selected (which fires on every
        # stream request) — see the example below.
        #
        # Return a StreamDetails with stream_type=CUSTOM when audio comes from
        # an async generator (get_audio_stream below), or stream_type=NAMED_PIPE
        # plus a path when audio comes from a named pipe / file. stream_metadata
        # carries the initial track info; update it at runtime via
        # mass.players.audio_sources.update_metadata(owner_player_id, ...), with the
        # owner_player_id that on_source_selected received.
        #
        # Set needs_pacing=True when your source can deliver audio faster than
        # it plays (a decoder, a sink that is read on demand, or this demo's
        # silence); the server then holds it to playback speed. Leave it off
        # for audio a sender pushes at playback pace (a receiver such as
        # AirPlay or VBAN).
        #
        # Silence-during-pause contract:
        # - stream_type=CUSTOM: the server wraps your audio generator with a
        #   silence-keepalive, so you can just stop yielding bytes while the
        #   upstream device is paused. The wrapper inserts silence frames at
        #   the declared PCM format and the player stays connected.
        # - stream_type=NAMED_PIPE: the underlying process MUST keep writing
        #   silence to the pipe during pause (most popular binaries like
        #   shairport-sync and librespot do this in passthrough mode). If
        #   the producer actually stops writing, ffmpeg will block and the
        #   player will eventually disconnect.
        if item_id != AUDIO_SOURCE_ID:
            raise MediaNotFoundError(f"Unknown AudioSource: {item_id}")
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.PCM_S16LE,
                sample_rate=44100,
                bit_depth=16,
                channels=2,
            ),
            media_type=MediaType.AUDIO_SOURCE,
            stream_type=StreamType.CUSTOM,
            stream_metadata=StreamMetadata(title=self.name),
            needs_pacing=True,
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Yield raw audio bytes for the given streamdetails."""
        # OPTIONAL
        # Will only be called when get_stream_details returned
        # stream_type=StreamType.CUSTOM. Yield bytes in the PCM format declared
        # by streamdetails.audio_format. Release any per-stream resources in a
        # try/finally — the consumer closes the generator when playback ends.
        #
        # Lock release pattern: snapshot BOTH the queue id AND the active
        # session id at stream start, then guard the finally release on both
        # still matching. A queue_id-only guard is unsafe for same-queue
        # reconnects: when the player drops + reopens the same URL,
        # on_source_selected fires again with a fresh stream_session_id (but
        # the same queue id), and the prior generator's teardown would
        # otherwise clear the lock that now belongs to the new session.
        consumer_queue = self._in_use_by_player
        captured_session_id = self._active_session_id
        # 100ms of silence at 44.1kHz/16bit/stereo PCM — matches the audio_format
        # declared in get_stream_details. Replace with your actual byte source.
        pcm_chunk = b"\x00" * (44100 * 2 * 2 // 10)
        try:
            for _ in range(100):
                yield pcm_chunk
        finally:
            if (
                self._in_use_by_player == consumer_queue
                and self._active_session_id == captured_session_id
            ):
                self._in_use_by_player = None

    async def on_source_control(
        self,
        source_id: str,
        action: SourceControl,
        value: SourceControlValue = None,
    ) -> None:
        """Handle a playback control command for the active AudioSource."""
        # OPTIONAL
        # Called when the AudioSource plays on a player and the user
        # invokes a control whose capability flag (can_play_pause, can_seek,
        # can_next_previous) is True. value carries SEEK position in seconds
        # and is unused for other actions.
        # Plugins that advertise no controls do not need to override this.
        # Volume sync (e.g. mirroring the upstream app's volume slider) lives
        # on the separate on_volume_change hook below.
        raise NotImplementedError

    async def on_volume_change(self, source_id: str, volume: int) -> None:
        """React to a volume change on the player streaming this AudioSource."""
        # OPTIONAL
        # Implement when the plugin wants to sync the upstream device's volume
        # display with MA (e.g. Spotify Connect mirroring the Spotify app slider).
        # Fired only on the direct queue owner — group volume changes fire once
        # at the group level, not per child.

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """React to a playback progress report of a media item."""
        # OPTIONAL
        # Will only be called if ProviderFeature.SCROBBLE is declared.
        # Fired throughout the playback of a media item and whenever its playback state
        # changes (pause, end, skip); the report says whether the item is still playing and
        # whether it was played to completion, and names the playing user and player so you
        # can filter on those. It can fire before loaded_in_mass ran, so ignore reports
        # until everything the plugin needs is set up.
        # Scrobblers typically forward the report to a ScrobblerHelper subclass
        # (music_assistant.helpers.scrobbler), which handles now-playing updates, duplicate
        # suppression and the shared user/player filter options.
        self.logger.info("Media item played report received: %s", report)

    async def on_source_selected(
        self, source_id: str, player_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """React to an AudioSource being selected for playback on a player."""
        # OPTIONAL — fires on every stream request, before get_stream_details.
        # This is the single point where exclusive AudioSources claim
        # ownership: doing it here (instead of in get_stream_details, which
        # runs once per session) lets every new stream request, such as a
        # player-switch handoff, take the source over.
        #
        # Plugins MUST store stream_session_id so the matching
        # on_source_unselected callback can reject stale teardowns from
        # superseded same-queue requests. Store owner_player_id for anything you
        # act on later: it is the user-facing player, while player_id is the id
        # the stream is fetched under (that of the output protocol that renders
        # the audio), no player or queue id; mass.players.get_player_by_protocol
        # returns its player. To read the owner, look it up with
        # mass.players.get_player(owner_player_id) and read its published state
        # (player.state). Typical pattern for exclusive sources:
        #
        #     if self._in_use_by_player and self._in_use_by_player != owner_player_id:
        #         await self.mass.players.cmd_stop(self._in_use_by_player)
        #     self._in_use_by_player = owner_player_id  # claim (overwrites prior queue's)
        #     self._active_session_id = stream_session_id
        #
        # If allow_player_switch is False and the requesting player is not the
        # configured target, redirect via mass.player_queues.play_media(
        # mass.player_queues.queue_id_for(target), uri) and then RAISE so the
        # original (disallowed) request does not continue into get_stream_details
        # and stream to the wrong player.
        # A player id stored in the config can be a legacy id of a player that was
        # merged into another one: resolve it with mass.players.resolve_player_id()
        # where you read it (see "Legacy Ids" in the players controller README.md).

    async def on_source_unselected(
        self, source_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """React to MA tearing down a stream of this AudioSource."""
        # OPTIONAL — fires when a stream on_source_selected was fired for ends, so
        # it runs regardless of how streaming ended (normal completion, client
        # disconnect, exception). Lets NAMED_PIPE plugins release ownership
        # without depending on an external session event.
        #
        # Guard with a stream_session_id match — NOT just a owner_player_id match —
        # so a stale callback from a superseded same-queue request (player
        # drops + reopens the same URL before the prior finally fires) cannot
        # clear the live claim of the new stream:
        #
        #     if self._active_session_id != stream_session_id:
        #         return
        #     self._active_session_id = None
        #     if self._in_use_by_player == owner_player_id:
        #         self._in_use_by_player = None

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Perform a search against this plugin's content."""
        # OPTIONAL
        # Will only be called if ProviderFeature.SEARCH is declared.
        # Return a SearchResults with items belonging to this plugin (typically
        # Playlist items whose provider_mappings point back to this plugin).
        # The global search controller interleaves the result with results
        # from other providers.
        return SearchResults()

    async def get_similar_tracks(self, track: Track, limit: int = 25) -> list[Track]:
        """Retrieve a list of similar tracks for the given track."""
        # OPTIONAL
        # Will only be called if ProviderFeature.SIMILAR_TRACKS is declared.
        # Results should be Track objects with provider_mappings pointing to
        # existing music providers so MA's playback path resolves normally.
        return []

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get this plugin's available recommendation rows, without items."""
        # OPTIONAL
        # Will only be called if ProviderFeature.RECOMMENDATIONS is declared.
        # Return the recommendation rows this plugin offers as
        # RecommendationFolder objects WITHOUT items (leave the default empty
        # items list). This must be fast: hardcoded or locally cached row
        # descriptors only, no backend calls — MA uses it to instantly render
        # the row shells and the recommendations settings page.
        # Keep each row's item_id stable across calls and restarts: the user's
        # per-row preferences (enabled/hidden, order) are keyed on it.
        # A row is off by default: turning a row on for every user needs the
        # core team's agreement, so a new row stays off (enabled_by_default=False).
        return []

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """Get the items for a single recommendation row."""
        # OPTIONAL
        # Will only be called if ProviderFeature.RECOMMENDATIONS is declared.
        # Called separately (possibly in parallel) for each enabled row
        # returned by get_recommendations; any (slow) backend fetching belongs
        # here, not in get_recommendations. Rows may contain Playlist items
        # pointing back to this plugin via their provider_mappings; users can
        # add such a Playlist to their library through the standard
        # add-to-library flow.
        # Return an empty UniqueList for an unknown item_id.
        return UniqueList()

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """Browse this plugin's contents."""
        # OPTIONAL
        # Will only be called if ProviderFeature.BROWSE is declared.
        # Plugins surfacing playlists should yield Playlist items here. Each
        # Playlist MUST have at least one ProviderMapping pointing back to
        # this plugin's instance_id/domain so MA can resolve get_playlist /
        # get_playlist_tracks against the correct provider when the user adds
        # it to their library.
        return []

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return details of a single playlist owned by this plugin."""
        # OPTIONAL
        # Implement when surfacing playlists via browse / recommendations so
        # MA can refresh metadata once a user adds it to their library.
        return Playlist(
            item_id=prov_playlist_id,
            provider=self.instance_id,
            name="Example Playlist",
            provider_mappings={
                ProviderMapping(
                    item_id=prov_playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return a page of tracks for a playlist owned by this plugin."""
        # OPTIONAL
        # Implement when surfacing playlists. Tracks SHOULD carry
        # ProviderMappings pointing to real music providers so MA's playback
        # path resolves normally.
        return []

    async def _answer_page_items(self, request: web.Request) -> web.Response:
        """Answer the name and kind of each media item whose uri the page posts."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        uris = body.get("uris") if isinstance(body, dict) else None
        if (
            not isinstance(uris, list)
            or not 0 < len(uris) <= MAX_PAGE_ITEMS
            or not all(isinstance(uri, str) for uri in uris)
        ):
            return web.json_response(
                {"error": f'Post 1 to {MAX_PAGE_ITEMS} uris as {{"uris": [...]}}'}, status=400
            )
        # resolve what the user picked and nothing more: a page never walks a catalogue
        items = []
        try:
            for uri in uris:
                # only media items: a URL would make the server look up that address, and so
                # would a built-in track, whose id is an address
                media_type, provider, _ = await parse_uri(uri)
                if media_type not in PAGE_MEDIA_TYPES or (
                    provider == "builtin" and media_type == MediaType.TRACK
                ):
                    return web.json_response({"error": f"Not a media item: {uri}"}, status=400)
                item = await self.mass.music.get_item_by_uri(uri)
                items.append({"uri": item.uri, "name": item.name, "media_type": item.media_type})
        except MusicAssistantError as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response({"items": items})


# The page of this provider. It works both inside the app and in a tab of its own, so it
# keeps working on a server whose app still opens pages in a tab.
PAGE_HTML: Final = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Demo plugin page</title>
<style>
  /* Inside the app the page gets the app's theme as --ma-* variables on :root, and
     data-ma-scheme="light" or "dark" on <html>. In a tab of its own they are absent,
     so every var() has a fallback. */
  html:not([data-ma-scheme]) { color-scheme: light dark; }
  body {
    margin: 0;
    padding: 16px;
    background: var(--ma-background, Canvas);
    color: var(--ma-foreground, CanvasText);
    font-family: var(--ma-font-family, system-ui, sans-serif);
  }
  .card {
    margin-bottom: 12px;
    padding: 4px 16px 12px;
    background: var(--ma-card, Canvas);
    color: var(--ma-card-foreground, CanvasText);
    border: 1px solid var(--ma-border, GrayText);
    border-radius: var(--ma-radius, 0.625rem);
  }
  .muted { color: var(--ma-muted-foreground, GrayText); }
  button {
    padding: 8px 14px;
    background: var(--ma-primary, #03a9f4);
    color: var(--ma-primary-foreground, #fff);
    border: 0;
    border-radius: var(--ma-radius, 0.625rem);
    font: inherit;
    cursor: pointer;
  }
</style>
</head>
<body>
<div class="card">
  <p id="status" class="muted">Loading…</p>
  <button id="pick" hidden>Pick tracks</button>
</div>
<div id="items" class="card" hidden></div>
<script>
  // Keep scripts and styles inline: inside the app a page can load nothing else.
  // Request only the page's own paths, written relative as below: they resolve against
  // document.baseURI, the page's own address. Inside the app the app relays them, in a tab
  // of its own they go straight to the server. Read the page's address and query from
  // document.baseURI too, never from location: inside the app that is about:srcdoc.
  // window.musicAssistant exists only inside the app, so check for it before using it.
  const ma = window.musicAssistant;
  const statusLine = document.getElementById("status");
  const itemsCard = document.getElementById("items");

  async function loadStatus() {
    try {
      const status = await (await fetch("api/status")).json();
      const state = status.source_in_use ? "in use" : "free";
      statusLine.textContent = `Hello ${status.user}, the demo audio source is ${state}.`;
      ma?.setTitle(status.user);
    } catch {
      statusLine.textContent = "The demo plugin can not be reached.";
    }
  }

  // Show the media items of these uris, with a button that opens each one in the app.
  async function showItems(uris, heading) {
    let response, answer;
    try {
      response = await fetch("api/items", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ uris }),
      });
      answer = await response.json();
    } catch {
      // not JSON, such as the text of an address that expired in a tab of its own
      response = { ok: false };
      answer = { error: "The demo plugin can not be reached, reload the page." };
    }
    const title = document.createElement("h3");
    title.textContent = response.ok ? heading : answer.error;
    itemsCard.replaceChildren(title);
    for (const item of answer.items ?? []) {
      const row = document.createElement("p");
      row.textContent = `${item.name} (${item.media_type}) `;
      if (ma) {
        const open = document.createElement("button");
        open.textContent = "Open";
        open.onclick = () => ma.openItem(item.uri);
        row.append(open);
      }
      itemsCard.append(row);
    }
    itemsCard.hidden = false;
    return answer.items ?? [];
  }

  // the show_on_page menu action opens the page at item?uri=<uri of the item>
  const chosen = new URL(document.baseURI).searchParams.get("uri");
  if (chosen) showItems([chosen], "You chose");

  if (ma?.pick) {
    const pick = document.getElementById("pick");
    pick.hidden = false;
    pick.onclick = async () => {
      // the uris the user chose in the app's search, or [] when cancelled
      const uris = await ma.pick({ mediaTypes: ["track"], multiple: true });
      if (!uris.length) return;
      const items = await showItems(uris, "You picked");
      if (items.length) ma.toast(`Picked ${items.length} track(s)`, "success");
    };
  }

  loadStatus();
</script>
</body>
</html>
"""
