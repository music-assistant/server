"""Demo Player implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    PlaybackState,
    PlayerFeature,
    ProtocolRole,
)
from music_assistant_models.player import PlayerOptionValueType, PlayerSource

from music_assistant.constants import PlaybackMethod
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol

if TYPE_CHECKING:
    from music_assistant.models.player import Player
    from music_assistant.models.troubleshoot import TroubleshootProblem

    from .provider import DemoPlayerprovider


class DemoPlayer(PlayerProtocol):
    """
    The protocol object of a demo device.

    A provider implements one of these per device: it reports what the device does
    through the `_attr_*` values (or by overriding the properties) and sends the commands
    to it. The player that users and clients see is built from it by the player controller
    and is available as `self.player` while the protocol is attached.
    """

    # the role this protocol has for its device: NATIVE (the default) for the
    # vendor's own control plane, AUDIO for an audio protocol next to it (AirPlay, Cast,
    # DLNA, ...), VIRTUAL for a group player, CONTROL for control without audio.
    _attr_role = ProtocolRole.NATIVE

    def __init__(self, provider: DemoPlayerprovider, protocol_id: str) -> None:
        """Initialize the protocol object."""
        super().__init__(provider, protocol_id)
        # init some static variables
        self._attr_name = f"Demo Player {protocol_id}"
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.POWER,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PLAY_ANNOUNCEMENT,
            PlayerFeature.SET_MEMBERS,
        }
        # demo players can be (sync) grouped with other players of this provider
        self._attr_can_group_with = {provider.instance_id}
        # a real device adds every identifier it really has to self._attr_device_info (a MAC
        # address checked with is_valid_mac_address, its IP address, a UUID, ...): the players
        # controller puts the protocols of one device on one player with them, see
        # "What a Provider Has to Do" in controllers/players/README.md.
        # the values this demo device starts with; a real provider reads them from the device
        self._attr_powered = True
        self._attr_volume_muted = False
        self._attr_volume_level = 50

    async def on_config_updated(self) -> None:
        """Handle logic when the PlayerConfig is first loaded or updated."""
        # OPTIONAL
        # This method is optional and should be implemented if you need to handle
        # any initialization logic after the config was initially loaded or updated.
        # This is called when the protocol is attached and self.config was loaded.
        # And also when the config was updated.
        # You don't need to call update_state() here.

    @property
    def needs_poll(self) -> bool:
        """Return if the player needs to be polled for state updates."""
        # OPTIONAL
        # return True (or set _attr_needs_poll) only if the device does not tell you when its
        # state changes (no callback or event from its native api/library): the players
        # controller then calls poll() every poll_interval seconds. Polling is a last resort.
        # This demo device has no events of its own, so it is polled.
        return True

    @property
    def poll_interval(self) -> int:
        """Return the interval in seconds to poll the player for state updates."""
        # OPTIONAL
        # used in conjunction with the needs_poll property.
        # this should return the interval in seconds to poll the player for state updates.
        return 5 if self._attr_playback_state == PlaybackState.PLAYING else 30

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods the player can play a queue with."""
        # OPTIONAL
        # Every player is offered track by track (PlaybackMethod.TRACK_BY_TRACK) and the
        # continuous stream, and the player queue (the next track is handed over ahead of time
        # with enqueue_next_media) with PlayerFeature.ENQUEUE. Track by track, the queue starts
        # each next track once the player went idle at the end of the one before, so the
        # player must report the item it plays, its state and its position while it plays. A
        # player that asks for each next track itself also overrides requests_next_item.
        # Override this to leave a method out, such as track by track on a player that gets a
        # queue as one stream pushed to it or that cannot report the end of a track. The user
        # picks one of these in the playback method setting; without a choice the player queue
        # plays when offered, else the continuous stream: override default_playback_method for
        # another default.
        # This demo player does not report the end of a track, so it leaves track by track out.
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the player plays, with their sample rates and bit depths."""
        # OPTIONAL
        # The formats the player can be streamed in, in order of preference: each one a codec
        # with the sample rates and bit depths the player plays it in. The codecs give the
        # player its playback quality levels (WAV is lossless uncompressed, FLAC lossless
        # compressed, MP3 compressed); a level without a codec is not offered. A codec can
        # have more than one entry, for example when it plays 24 bit at some rates only.
        # The default is WAV, FLAC and MP3 in every sample rate and bit depth the sample rates
        # setting offers, which the user narrows in that setting (see
        # declares_supported_sample_rates). A player that plays FLAC up to 96 kHz/24 bit and
        # MP3 in 16 bit would return:
        # [
        #     PlayableFormat(ContentType.FLAC, (44100, 48000, 88200, 96000), (16, 24)),
        #     PlayableFormat(ContentType.MP3, (44100, 48000), (16,)),
        # ]
        # A device that plays 5.1 or 7.1 lists 6 or 8 next to 2 in the channels of each format
        # it takes that layout in: FLAC, WAV and raw PCM carry a layout, and Dolby Digital Plus
        # (ContentType.EAC3) carries 5.1, over HLS (Delivery.HLS) at 48 kHz only. A player that
        # lists 5.1 only in Dolby Digital Plus gets that codec for the items with more than two
        # channels, and every other item in stereo in its usual codec. The sample rates and
        # bit depths of a format hold for every channel count it lists, so a layout the device
        # takes in other rates or depths gets an entry of its own:
        # [
        #     PlayableFormat(ContentType.FLAC, (44100, 48000), (16, 24), channels=(6,)),
        #     PlayableFormat(ContentType.FLAC, (44100, 48000, 88200, 96000), (16, 24)),
        # ]
        # The output channels setting of the player then offers the listed layouts, with
        # stereo as its default. Once the user picked one, a stream arrives in that layout
        # when the codec it goes out in lists it, in the order FL FR FC LFE BL BR, in 7.1
        # followed by SL SR, with a stereo source on the front pair. A stream that starts
        # while the player leads other players or plays along with one is stereo. A change
        # of its members leaves the stream that plays as it is, also where that stream goes
        # on into a next track: the next stream that is opened for the player has the layout
        # the members give by then.
        formats = super().playable_formats
        # the first demo player is the surround example: a lossless codec lists
        # stereo, 5.1 and 7.1. The other demo players stay stereo.
        if getattr(self, "protocol_id", "") != "demo_0":
            return formats
        return [
            PlayableFormat(
                playable.codec,
                playable.sample_rates,
                playable.bit_depths,
                playable.deliveries,
                channels=(2, 6, 8) if playable.codec.is_lossless() else playable.channels,
            )
            for playable in formats
        ]

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return whether the playable formats hold the sample rates the player plays."""
        # OPTIONAL
        # Return True when playable_formats holds what the device plays, for example because
        # the device reports its formats. Leave it False (the default) to let the user pick
        # the sample rates in the sample rates setting of the player.
        return False

    @property
    def source_list(self) -> list[PlayerSource]:
        """Return list of available (native) sources for this player."""
        # OPTIONAL - required only if you specified PlayerFeature.SELECT_SOURCE
        # this is an optional property that you can implement if your
        # player supports (external) source control (aux, HDMI, etc.).
        # If your player does not support sources, you can leave this out completely.
        return [
            PlayerSource(
                id="line_in",
                name="Line-In",
                passive=False,
                # an input of the device itself (like Line-in, TV or Optical),
                # not a service or preset it can switch to
                is_input=True,
                can_play_pause=False,
                can_next_previous=False,
                can_seek=False,
            ),
            PlayerSource(
                id="spotify_connect",
                name="Spotify",
                # by specifying passive=True, we indicate that this source
                # is not actively selectable by the user from the UI.
                passive=True,
                can_play_pause=True,
                can_next_previous=True,
                can_seek=True,
            ),
        ]

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return the Config Entries of this protocol, stored on its record under player_protocols/."""
        # OPTIONAL
        # this method is optional and should be implemented if you need player specific
        # configuration entries. If you do not need player specific configuration entries,
        # you can leave this method out completely.
        # note that the config controller will always add a set of default config entries
        # if you want, you can override those by specifying the same key as a default entry.
        return [
            # example of a player specific config entry
            # you can also override a default entry by specifying the same key
            # as a default entry, but with a different type or default value.
            ConfigEntry(
                key="demo_player_setting",
                type=ConfigEntryType.STRING,
                label="Demo Player Setting",
                required=False,
                default_value="default_value",
                description="This is a demo player setting.",
            ),
        ]

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the problems the troubleshooter offers for a player playing through this protocol."""
        # OPTIONAL
        # the troubleshooter of a player shows each as a card next to its own playback problems,
        # and offers the settings of this protocol that it names, see
        # https://contributors.music-assistant.io/providers/troubleshooter-problems/
        # A protocol with a delay setting offers it for a player that is out of sync, for the
        # user to set:
        # return [TroubleshootProblem(PROBLEM_OUT_OF_SYNC, settings={CONF_SYNC_ADJUST: None})]
        return []

    async def power(self, powered: bool) -> None:
        """Handle POWER command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.POWER
        # this method should send a power on/off command to the given player.
        logger = self.provider.logger.getChild(self.protocol_id)
        if powered:
            # In this demo implementation we just set the power state to ON
            # and optimistically update the state.
            # In a real implementation you would read the actual value from the player
            # either from a callback or by polling the player.
            logger.info("Received POWER ON command on player %s", self.display_name)
            self._attr_powered = True
        else:
            # In this demo implementation we just set the power state to OFF
            # and optimistically update the state.
            # In a real implementation you would read the actual value from the player
            # either from a callback or by polling the player.
            logger.info("Received POWER OFF command on player %s", self.display_name)
            self._attr_powered = False
        # publish the change through the state of the player this protocol is attached to
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.VOLUME_SET
        # this method should send a volume set command to the given player.

        # In this demo implementation we just set the volume level
        # and optimistically update the state.
        # In a real implementation you would send a command to the actual player and
        # get the actual value from the player either from a callback or by polling the player.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info(
            "Received VOLUME_SET command on player %s with level %s",
            self.display_name,
            volume_level,
        )
        self._attr_volume_level = volume_level  # volume level is between 0 and 100
        # publish the change through the state of the player this protocol is attached to
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME MUTE command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.VOLUME_MUTE
        # this method should send a volume mute command to the given player.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info(
            "Received VOLUME_MUTE command on player %s with muted %s", self.display_name, muted
        )
        self._attr_volume_muted = muted
        self.update_state()

    async def play(self) -> None:
        """Play command."""
        # MANDATORY
        # this method is mandatory and should be implemented.
        # this method should send a play/resume command to the given player.
        # normally this is the point where you would resume playback
        # on your actual player device.

        # In this demo implementation we just set the playback state to PLAYING
        # and optimistically set the playback state to PLAYING.
        # In a real implementation you actually send a command to the player
        # wait for the player to report a new state before updating the playback state.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received PLAY command on player %s", self.display_name)
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def stop(self) -> None:
        """Stop command."""
        # MANDATORY
        # this method is mandatory and should be implemented.
        # this method should send a stop command to the given player.
        # normally this is the point where you would stop playback
        # on your actual player device.

        # In this demo implementation we just set the playback state to IDLE
        # and optimistically set the playback state to IDLE.
        # In a real implementation you actually send a command to the player
        # wait for the player to report a new state before updating the playback state.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received STOP command on player %s", self.display_name)
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_active_source = None
        self._attr_current_media = None
        self.update_state()

    async def pause(self) -> None:
        """Pause command."""
        # OPTIONAL - required only if you specified PlayerFeature.PAUSE
        # this method should send a pause command to the given player.

        # In this demo implementation we just set the playback state to PAUSED
        # and optimistically set the playback state to PAUSED.
        # In a real implementation you actually send a command to the player
        # wait for the player to report a new state before updating the playback state.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received PAUSE command on player %s", self.display_name)
        self._attr_playback_state = PlaybackState.PAUSED
        self.update_state()

    async def next_track(self) -> None:
        """Next command."""
        # OPTIONAL - required only if you specified PlayerFeature.NEXT_PREVIOUS
        # this method should send a next track command to the given player.
        # Note that this is only needed/used if the player is playing a 3rd party
        # stream (e.g. Spotify, YouTube, etc.) and the player supports skipping to the next track.
        # When the player is playing MA content, this is already handled in the Queue controller.

    async def previous_track(self) -> None:
        """Previous command."""
        # OPTIONAL - required only if you specified PlayerFeature.NEXT_PREVIOUS
        # this method should send a previous track command to the given player.
        # Note that this is only needed/used if the player is playing a 3rd party
        # stream (e.g. Spotify, YouTube, etc.) and the player supports skipping to the next track.
        # When the player is playing MA content, this is already handled in the Queue controller.

    async def seek(self, position: int) -> None:
        """SEEK command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.SEEK
        # this method should send a seek command to the given player.
        # the position is the position in seconds to seek to in the current playing item.

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media command."""
        # MANDATORY
        # This method is mandatory and should be implemented.
        # This method should handle the play_media command for the given player.
        # It will be called when media needs to be played on the player.
        # The media object contains all the details needed to play the item.

        # In 99% of the cases this will be called by the Queue controller to play
        # a single item from the queue on the player and the uri within the media
        # object will then contain the URL to play that single queue item.

        # On track by track (PlaybackMethod.TRACK_BY_TRACK, offered unless the player leaves
        # it out of playback_methods) the queue controller calls this play_media method for
        # each item in the queue to play them one by one, each one once the player reported
        # that it stopped at the end of the one before.

        # On the continuous stream (PlaybackMethod.CONTINUOUS, also called 'flow mode') the
        # queue controller stitches together all songs in the queue into a single stream, for
        # true gapless playback, and sends that to the player.
        # In that case the URI (and metadata) received here is that of the 'flow mode' stream.

        # Examples of player providers that use flow mode for playback by default are AirPlay,
        # SnapCast and Fully Kiosk.

        # On a player that can do both, such as Google Cast, the user picks 'flow mode' with
        # the playback method setting ("Continuous stream").

        # On the player queue (PlaybackMethod.PLAYER_QUEUE, offered with PlayerFeature.ENQUEUE)
        # this method starts the first item and enqueue_next_media hands each next one to the
        # player ahead of time. Examples of player providers that natively support enqueuing
        # of items are Sonos, Squeezelite and Google Cast.

        # If a command (re)opens a connection or listener to the device, do that inside
        # system_auth_context(), or what the device sends later runs as the command's user.

        # In this demo implementation we just optimistically set the state.
        # In a real implementation you actually send a command to the player
        # wait for the player to report a new state before updating the playback state.
        url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        # If you tell the player how long the media is, take it from
        # served_duration(media, url) (music_assistant.helpers.player), not from
        # media.stream_duration: after a seek that is the seconds left in the track, which
        # is right for a single-item stream but too short for a flow stream.
        logger = self.provider.logger.getChild(self.protocol_id)
        logger.info("Received PLAY_MEDIA command on player %s with url %s", self.display_name, url)
        self._attr_current_media = media
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next (queue) item on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.ENQUEUE
        # This method is optional and should be implemented if you want to support
        # enqueuing of the next item on the player.
        # This will be called when the player reports it started buffering a queue item
        # and when the queue items updated.
        # A PlayerProvider implementation is in itself responsible for handling this
        # so that the queue items keep playing until its empty or the player stopped.

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """Handle (native) playback of an announcement on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.PLAY_ANNOUNCEMENT
        # This method is optional and should be implemented if the player supports
        # NATIVE playback of announcements (with ducking etc.).
        # The announcement object contains all the details needed to play the announcement.
        # The volume_level is optional and can be used to set the volume level for the announcement.
        # If you do not use the announcement playerfeature, the default behavior is to play the
        # announcement as a regular media item using the play_media method and the MA players controller
        # will take care of setting the volume level for the announcement and resuming etc.
        # Override the announcement_features property to declare how this player behaves during
        # an announcement (see AnnouncementFeature): add COORDINATES_START if it lines up its start
        # with the other members of a group announcement and plays the clip without leaving its
        # group, APPLIES_VOLUME if it mixes the clip and sets the level itself, and drop
        # SUPPORTS_VOLUME if its native route ignores the level (the announcement then uses the
        # builtin path once a level is requested).

    async def select_source(self, source: str) -> None:
        """Handle SELECT SOURCE command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.SELECT_SOURCE
        # This method is optional and should be implemented if the player supports
        # selecting a source (e.g. HDMI, AUX, etc.) on the player.
        # The source is the source ID to select on the player.
        # available sources are specified in the source_list property

    async def select_sound_mode(self, sound_mode: str) -> None:
        """Handle SELECT SOUND MODE command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.SELECT_SOUND_MODE.
        # This method is optional and should be implemented if the player supports
        # selecting a native sound mode (e.g. stereo, 5.1, classic...).
        # The sound_mode is the sound mode's id, and available sound modes
        # are specified in the sound_mode_list property.

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.SET_MEMBERS
        # This method is optional and should be implemented if the player supports
        # syncing/grouping with other players.
        # The ids are ids of protocol objects of this provider, and so are the ids you
        # report in group_members.
        # This demo keeps a simple in-memory member list: the leader tracks its
        # group_members and each member's synced_to is then derived automatically by
        # the base class from the leader's list. A real provider would also issue the
        # native sync command to the device here.
        members = dict.fromkeys(self._attr_group_members)
        for member_id in player_ids_to_add or []:
            members[member_id] = None
        for member_id in player_ids_to_remove or []:
            members.pop(member_id, None)
        other_member_ids = [pid for pid in members if pid != self.protocol_id]
        # the leader is always the first member while the group is non-empty
        self._attr_group_members = [self.protocol_id, *other_member_ids] if other_member_ids else []
        self.update_state()
        # refresh affected members so their derived synced_to / can_group_with recompute
        # (the ids passed to set_members are this provider's own ids, so look them up as protocols)
        for member_id in [*(player_ids_to_add or []), *(player_ids_to_remove or [])]:
            if (member := self.provider.get_protocol(member_id)) is not None:
                member.update_state()

    async def set_option(self, option_key: str, option_value: PlayerOptionValueType) -> None:
        """Handle SET_OPTION command on the player."""
        # OPTIONAL - required only if you specified PlayerFeature.OPTIONS.
        # PlayerOptions are native settings of the player adjustable on the fly,
        # e.g. a treble value, toggable settings etc. In the ui they are accessible
        # on the player menu, or via
        # player settings -> players -> <select player> -> player options.
        #
        # The options are mapped to respective Home Assistant entities, if the integration
        # is used. The mapping for non read-only option is:
        # PlayerOptionType.BOOLEAN (w and w/o options) -> SwitchEntity
        # PlayerOptionType.FLOAT or PlayerOptionType.INTEGER (w/o options) -> NumberEntity
        # PlayerOptionType.STRING (w/o options) -> TextEntity
        # PlayerOptionType.FLOAT/ INTEGER/ STRING with options -> SelectEntity.
        # Read-only options will be mapped to SensorEntities once a provider using them exists.
        #
        # The translation key of the respective option must be present in the HA integration,
        # otherwise, the option is ignored. Currently available keys are listed in the following
        # dictionaries right at the top of the respective entity type:
        #
        # PLAYER_OPTIONS_SWITCH in
        #   https://github.com/home-assistant/core/blob/dev/homeassistant/components/music_assistant/switch.py
        # PLAYER_OPTIONS_SELECT in
        #   https://github.com/home-assistant/core/blob/dev/homeassistant/components/music_assistant/select.py
        # PLAYER_OPTIONS_NUMBER in
        #   https://github.com/home-assistant/core/blob/dev/homeassistant/components/music_assistant/number.py
        # PLAYER_OPTIONS_TEXT in
        #   https://github.com/home-assistant/core/blob/dev/homeassistant/components/music_assistant/text.py
        #
        # Before creating a PR to HA core to support new translation keys, complete the review process in MA.
        # We are also happy to create the HA PR for you after the review process.
        # The MusicCast provider can serve as an example for player options.

    async def poll(self) -> None:
        """Poll player for state updates."""
        # OPTIONAL - This is called by the players controller if the 'needs_poll' property is True.
        # In a real implementation you read the state of the device here (power, volume,
        # playback state and, while it plays, its position in _attr_elapsed_time with
        # _attr_elapsed_time_last_updated = time.time()), set the _attr_* values that changed
        # and publish them. This demo device only changes by the commands it receives.
        self.update_state()

    async def on_attach(self, player: Player) -> None:
        """Handle logic when the protocol is attached to its player."""
        # OPTIONAL
        # this method is optional and should be implemented if you need to handle
        # any logic once the player the device belongs to is known (self.player).
        # Claim per-device resources here and release them in on_detach: the same object
        # can be detached and attached again, e.g. when the controller moves it to another
        # player or changes its role, so whatever on_detach ends, on_attach starts again.
        self.logger.info("%s attached to player %s", self.name, player.name)

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        # OPTIONAL
        # this method is optional and should be implemented if you need to handle
        # any logic when the protocol is detached: the device went away, the provider
        # unloads or the user disabled the player. Always call the base implementation.
        # This is where per-device cleanup goes, e.g. disconnecting from the device or
        # closing connections. self.player is already None when this runs.
        await super().on_detach()
        self.logger.info("%s detached", self.name)

    async def on_remove(self) -> None:
        """Handle logic when the protocol is removed for good."""
        # OPTIONAL
        # this method is optional and should be implemented if your provider keeps
        # something about the device outside of the protocol's own config, e.g. an entry
        # in a list of manually added devices that would otherwise bring it back.
        # The protocol is detached and its config is deleted by the time this is called.
        self.logger.info("%s removed", self.name)
