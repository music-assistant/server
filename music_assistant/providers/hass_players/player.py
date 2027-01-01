"""Home Assistant Player implementation."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

from hass_client.exceptions import FailedCommand
from music_assistant_models.enums import (
    ContentType,
    IdentifierType,
    ImageType,
    MediaType,
    PlaybackState,
    PlayerFeature,
)
from music_assistant_models.media_items import MediaItemImage

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    EXTERNAL_PAUSE_IDLE_TIMEOUT,
    MASS_LOGO_ONLINE,
    IcyMetadata,
    PlaybackQuality,
)
from music_assistant.helpers.datetime import from_iso_string
from music_assistant.helpers.player import served_duration
from music_assistant.models.player import (
    DeviceInfo,
    PlayerMedia,
    PlayerSource,
)
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.hass.constants import (
    OFF_STATES,
    UNAVAILABLE_STATES,
    MediaPlayerEntityFeature,
    StateMap,
    parse_supported_features,
)

from .constants import (
    CONF_ENTRY_WARN_HASS_INTEGRATION,
    NATIVE_SUPPORTED_HASS_INTEGRATIONS,
)
from .helpers import ESPHomeSupportedAudioFormat, native_player_macs, normalized_mac

if TYPE_CHECKING:
    from collections.abc import Collection

    from hass_client import HomeAssistantClient
    from hass_client.models import CompressedState
    from hass_client.models import Entity as HassEntity
    from hass_client.models import State as HassState
    from music_assistant_models.config_entries import ConfigEntry

    from .provider import HomeAssistantPlayerProvider


class HomeAssistantPlayer(PlayerProtocol):
    """Home Assistant Player implementation."""

    # the wrapped entity keeps reporting an abandoned external session as paused, and
    # Home Assistant pushes no event when it goes stale.
    _attr_external_pause_idle_timeout = EXTERNAL_PAUSE_IDLE_TIMEOUT

    def __init__(
        self,
        provider: PlayerProvider,
        hass: HomeAssistantClient,
        protocol_id: str,
        hass_state: HassState,
        dev_info: dict[str, Any],
        extra_player_data: dict[str, Any],
        entity_registry: dict[str, HassEntity],
    ) -> None:
        """Initialize the Home Assistant Player."""
        super().__init__(provider, protocol_id)
        self.hass = hass
        self.hass_state = hass_state
        self._entity_data = extra_player_data
        # Set base attributes from Home Assistant state
        self._attr_available = hass_state["state"] not in UNAVAILABLE_STATES
        self._attr_device_info = DeviceInfo(
            model=dev_info.get("model", ""),
            manufacturer=dev_info.get("manufacturer", ""),
            software_version=dev_info.get("software_version"),
        )
        if mac_address := dev_info.get("mac_address"):
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)
        # the entities of one device (the zones of a receiver) share its MAC address: the
        # registry id of the entity, which a rename of its entity id keeps, tells them apart
        if entity_registry_id := extra_player_data.get("entity_registry_id"):
            self._attr_device_info.add_identifier(IdentifierType.UUID, entity_registry_id)
        self._attr_playback_state = StateMap.get(hass_state["state"], PlaybackState.IDLE)
        # Work out supported features
        # no ENQUEUE: hass media players are a hot mess so play it safe and default to flow mode
        self._attr_supported_features = {PlayerFeature.PLAY_MEDIA}
        hass_supported_features = parse_supported_features(
            hass_state["attributes"].get("supported_features"), protocol_id, self.logger
        )
        if MediaPlayerEntityFeature.VOLUME_SET in hass_supported_features:
            self._attr_supported_features.add(PlayerFeature.VOLUME_SET)
        if MediaPlayerEntityFeature.VOLUME_MUTE in hass_supported_features:
            self._attr_supported_features.add(PlayerFeature.VOLUME_MUTE)
        if MediaPlayerEntityFeature.MEDIA_ANNOUNCE in hass_supported_features:
            self._attr_supported_features.add(PlayerFeature.PLAY_ANNOUNCEMENT)
        hass_domain = extra_player_data.get("hass_domain")
        if hass_domain and MediaPlayerEntityFeature.GROUPING in hass_supported_features:
            self._attr_supported_features.add(PlayerFeature.SET_MEMBERS)
            self._attr_can_group_with = {
                x["entity_id"]
                for x in entity_registry.values()
                if x["entity_id"].startswith("media_player") and x["platform"] == hass_domain
            }
        if (
            MediaPlayerEntityFeature.TURN_ON in hass_supported_features
            and MediaPlayerEntityFeature.TURN_OFF in hass_supported_features
        ):
            self._attr_supported_features.add(PlayerFeature.POWER)
            self._attr_powered = hass_state["state"] not in OFF_STATES

        self._entity_data["hass_supported_features"] = hass_supported_features
        self._hass_attributes: dict[str, Any] = {}
        self._ma_playback_active = False
        self._ma_playback_started = False
        self._reports_stream_url = False

        # Add External source to support next/prev commands when playing external content
        self._attr_source_list.append(
            PlayerSource(
                id="External",
                name="External Source",
                passive=True,
            )
        )
        # Set dynamic features (PAUSE, NEXT_PREVIOUS, SEEK) via shared helper
        self._update_hass_features(hass_supported_features)

        self._update_attributes(hass_state["attributes"])

    @property
    def announcement_features(self) -> set[AnnouncementFeature]:
        """Drop SUPPORTS_VOLUME for native announcements: the HA pipeline ignores the level."""
        if PlayerFeature.PLAY_ANNOUNCEMENT in self._attr_supported_features:
            return set()
        return {AnnouncementFeature.SUPPORTS_VOLUME}

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codec of an ESPHome media player in the formats it reports, else the default."""
        if (codec := self._esphome_codec()) is not None:
            # New ESPHome mediaplayer (used in Voice PE) uses FLAC 48khz/16 bits
            esphome_formats: list[ESPHomeSupportedAudioFormat] = self._entity_data[
                "esphome_supported_audio_formats"
            ]
            rates = sorted(
                {(fmt["sample_rate"], (fmt["sample_bytes"] or 2) * 8) for fmt in esphome_formats}
            )
            return playable_formats_for((codec,), rates)
        return super().playable_formats

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True for an ESPHome media player, whose formats are the ones it reports."""
        return self._esphome_codec() is not None

    @property
    def default_icy_metadata(self) -> IcyMetadata | None:
        """Return None for an ESPHome media player, which has no use for it."""
        return None if self._esphome_codec() is not None else super().default_icy_metadata

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        if (codec := self._esphome_codec()) is not None:
            return PlaybackQuality.from_codec(codec)
        return PlaybackQuality.COMPRESSED

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the player."""
        base_entries: list[ConfigEntry] = []
        # add alert if the player (type) is also supported by a native MA provider
        if (
            self._entity_data.get("hass_domain") in NATIVE_SUPPORTED_HASS_INTEGRATIONS
            or self._has_native_duplicate()
        ):
            base_entries.append(CONF_ENTRY_WARN_HASS_INTEGRATION)
        return base_entries

    async def play(self) -> None:
        """Handle PLAY command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="media_play",
            target={"entity_id": self.protocol_id},
        )

    async def pause(self) -> None:
        """Handle PAUSE command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="media_pause",
            target={"entity_id": self.protocol_id},
        )

    async def stop(self) -> None:
        """Send STOP command to player."""
        try:
            await self.hass.call_service(
                domain="media_player",
                service="media_stop",
                target={"entity_id": self.protocol_id},
            )
        except FailedCommand as exc:
            # some HA players do not support STOP
            if "does not support" not in str(exc):
                raise
            if PlayerFeature.PAUSE in self.supported_features:
                await self.pause()
        finally:
            self._ma_playback_active = False
            self._ma_playback_started = False
            self._attr_current_media = None
            self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="volume_set",
            target={"entity_id": self.protocol_id},
            service_data={"volume_level": volume_level / 100},
        )

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME MUTE command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="volume_mute",
            target={"entity_id": self.protocol_id},
            service_data={"is_volume_muted": muted},
        )

    async def power(self, powered: bool) -> None:
        """Handle POWER command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="turn_on" if powered else "turn_off",
            target={"entity_id": self.protocol_id},
        )

    async def next_track(self) -> None:
        """Handle NEXT_TRACK command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="media_next_track",
            target={"entity_id": self.protocol_id},
        )

    async def previous_track(self) -> None:
        """Handle PREVIOUS_TRACK command on the player."""
        await self.hass.call_service(
            domain="media_player",
            service="media_previous_track",
            target={"entity_id": self.protocol_id},
        )

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on given player."""
        url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)
        metadata: dict[str, Any] = {
            "title": media.title,
            "artist": media.artist,
            "metadataType": 3,
            "album": media.album,
            "albumName": media.album,
            "images": [{"url": media.image_url}] if media.image_url else None,
            "imageUrl": media.image_url,
            "duration": served_duration(media, url),
        }
        if self._entity_data.get("hass_domain") == "dlna_dmr":
            # the HA DLNA integration reads the album art from this key, not the cast keys
            metadata["album_art_uri"] = media.image_url or MASS_LOGO_ONLINE
        extra_data: dict[str, Any] = {
            # passing metadata to the player
            # so far only supported by google cast and DLNA, but maybe others can follow.
            # unset values are left out, the HA DLNA integration would send them as "None"
            "metadata": {key: value for key, value in metadata.items() if value is not None},
        }
        if self._entity_data.get("hass_domain") == "esphome":
            # tell esphome mediaproxy to bypass the proxy,
            # as MA already delivers an optimized stream
            extra_data["bypass_proxy"] = True

        # stop the player if it is already playing
        if self._attr_playback_state == PlaybackState.PLAYING:
            await self.stop()

        await self.hass.call_service(
            domain="media_player",
            service="play_media",
            target={"entity_id": self.protocol_id},
            service_data={
                "media_content_id": url,
                "media_content_type": "music",
                "enqueue": "replace",
                "extra": extra_data,
            },
        )

        # Optimistically update state
        self._ma_playback_active = True
        # the entity may still be reporting the previous session, so our stream only
        # counts as started once it is seen playing
        self._ma_playback_started = False
        # a source the entity played before is over, and it may never report an
        # attribute change to tell us so
        self._attr_active_source = None
        if self._reports_stream_url:
            # A partial update before our URL arrives must not revive the previous source.
            self._hass_attributes.pop("media_content_id", None)
        self._attr_current_media = media
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """Handle (provider native) playback of an announcement on given player."""
        self.logger.info(
            "Playing announcement %s on %s",
            announcement.uri,
            self.display_name,
        )
        if volume_level is not None:
            self.logger.warning(
                "Announcement volume level is not supported for player %s",
                self.display_name,
            )
        hass_prov = cast("HomeAssistantPlayerProvider", self.provider).hass_prov
        await hass_prov.play_announcement_on_entity(self.protocol_id, announcement)
        self.logger.debug(
            "Playing announcement on %s completed",
            self.display_name,
        )

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        Group or ungroup the given child player(s) to/from this player.
        Will only be called if the PlayerFeature.SET_MEMBERS is supported.

        :param player_ids_to_add: List of player_id's to add to the group.
        :param player_ids_to_remove: List of player_id's to remove from the group.
        """
        for player_id_to_remove in player_ids_to_remove or []:
            await self.hass.call_service(
                domain="media_player",
                service="unjoin",
                target={"entity_id": player_id_to_remove},
            )
        if player_ids_to_add:
            await self.hass.call_service(
                domain="media_player",
                service="join",
                service_data={"group_members": player_ids_to_add},
                target={"entity_id": self.protocol_id},
            )

    async def on_remove(self) -> None:
        """Take the entity out of the entities this provider is set up with."""
        cast("HomeAssistantPlayerProvider", self.provider).forget_entity(self.protocol_id)

    def update_from_compressed_state(
        self, state: CompressedState, removed_attributes: Collection[str] = ()
    ) -> None:
        """
        Handle updating the player with updated info in a HA CompressedState.

        :param state: The new or changed parts of the entity's state.
        :param removed_attributes: The names of the attributes the entity no longer has.
        """
        if "s" in state:
            self._attr_playback_state = StateMap.get(state["s"], PlaybackState.IDLE)
            self._attr_available = state["s"] not in UNAVAILABLE_STATES
            if PlayerFeature.POWER in self.supported_features:
                self._attr_powered = state["s"] not in OFF_STATES
            self._track_ma_playback(state["s"])
        for key in removed_attributes:
            # external playback is only recognized with both of these known, and an
            # entity may stop reporting one of them while it plays on
            if key not in ("media_content_id", "media_title"):
                self._hass_attributes.pop(key, None)
        # a removal alone must not judge our own session by values from before it
        if "a" in state or (removed_attributes and self._attr_active_source):
            self._update_attributes(state.get("a", {}))
        self.update_state()

    def _update_hass_features(self, hass_supported_features: MediaPlayerEntityFeature) -> None:
        """Update player and External source features based on HA supported features."""
        # Update player supported features for PAUSE and NEXT_PREVIOUS
        if MediaPlayerEntityFeature.PAUSE in hass_supported_features:
            self._attr_supported_features.add(PlayerFeature.PAUSE)
        elif self._attr_playback_state != PlaybackState.PAUSED:
            # some entities (e.g. a DLNA renderer) stop offering pause while they are
            # paused; keep the pause they offered before, so a play unpauses them
            self._attr_supported_features.discard(PlayerFeature.PAUSE)

        has_next_prev = (
            MediaPlayerEntityFeature.NEXT_TRACK in hass_supported_features
            or MediaPlayerEntityFeature.PREVIOUS_TRACK in hass_supported_features
        )
        if has_next_prev:
            self._attr_supported_features.add(PlayerFeature.NEXT_PREVIOUS)
        else:
            self._attr_supported_features.discard(PlayerFeature.NEXT_PREVIOUS)

        # Update the External source capabilities
        for source in self._attr_source_list:
            if source.id == "External":
                source.can_play_pause = PlayerFeature.PAUSE in self._attr_supported_features
                source.can_next_previous = has_next_prev
                source.can_seek = MediaPlayerEntityFeature.SEEK in hass_supported_features
                break

    def _update_attributes(self, attributes: dict[str, Any]) -> None:
        """Update Player attributes from HA state attributes."""
        self._hass_attributes.update(attributes)

        # process optional attributes - these may not be present in all states
        for key, value in attributes.items():
            if key == "friendly_name":
                self._attr_name = value
            elif key == "media_position":
                self._attr_elapsed_time = value
            elif key == "media_position_updated_at":
                self._attr_elapsed_time_last_updated = from_iso_string(value).timestamp()
            elif key == "volume_level":
                self._attr_volume_level = round(value * 100)
            elif key == "is_volume_muted":
                self._attr_volume_muted = value
            elif key == "group_members":
                group_members: list[str] = (
                    [
                        # ignore integrations that incorrectly set the group members attribute
                        # such as linkplay
                        x
                        for x in value
                        if x.startswith("media_player.")
                    ]
                    if value
                    else []
                )
                if group_members and group_members[0] == self.protocol_id:
                    # first in the list is the group leader
                    self._attr_group_members = group_members
                elif group_members and group_members[0] != self.protocol_id:
                    # this player is not the group leader
                    self._attr_group_members.clear()
                else:
                    self._attr_group_members.clear()
            elif key == "supported_features":
                # Update supported features dynamically via shared helper
                hass_supported_features = parse_supported_features(
                    value, self.protocol_id, self.logger
                )
                self._entity_data["hass_supported_features"] = hass_supported_features
                self._update_hass_features(hass_supported_features)

        if self._announcement_in_progress:
            # the media attributes describe the announcement instead of the source that
            # is restored afterwards, so they tell us nothing about who owns playback.
            # Drop the announcement's id so a later partial update can not judge by it.
            self._hass_attributes.pop("media_content_id", None)
            return

        # Check for external playback (not from Music Assistant).
        # Not every integration echoes the stream URL we handed it back in
        # media_content_id; some report device or cloud provided metadata instead. Only
        # entities that were seen echoing it can be judged by it - for the others the
        # play command we issued is what tells the two sources apart. Without either
        # signal the source stays as it was.
        media_content_id = self._hass_attributes.get("media_content_id")
        if not isinstance(media_content_id, str):
            # some integrations (e.g. Kodi) report a library id here, which is never our URL
            media_content_id = ""
        if media_content_id.startswith(self.mass.streams.base_url):
            self._reports_stream_url = True
            is_ma_playback = True
        else:
            is_ma_playback = not self._reports_stream_url and self._ma_playback_active
        media_title = self._hass_attributes.get("media_title")

        if is_ma_playback:
            # MA playback - the queue controller resolves the active source and
            # provides the actual current_media.
            self._attr_active_source = None
        elif (
            media_content_id
            and media_title
            and self.playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        ):
            # External playback detected - set current_media from HA attributes
            if "media_position" not in self._hass_attributes:
                self._attr_elapsed_time = None
            if "media_position_updated_at" not in self._hass_attributes:
                self._attr_elapsed_time_last_updated = None
            ha_content_type = self._hass_attributes.get("media_content_type", "")
            media_type = MediaType.RADIO if ha_content_type == "radio" else MediaType.UNKNOWN
            self._attr_current_media = PlayerMedia(
                uri=media_content_id,
                media_type=media_type,
                title=media_title,
                artist=self._hass_attributes.get("media_artist"),
                album=self._hass_attributes.get("media_album_name"),
                image_url=self._get_image_url(self._hass_attributes),
                duration=int(self._hass_attributes.get("media_duration", 0) or 0) or None,
            )
            self._attr_active_source = "External"

        elif self.playback_state == PlaybackState.IDLE:
            # Clear external media if it was set
            if self._attr_active_source and self._attr_active_source not in (
                self.protocol_id,
                None,
            ):
                self._attr_current_media = None
                self._attr_active_source = None

    def _track_ma_playback(self, hass_state: str) -> None:
        """
        Follow the entity's state to tell whether the stream MA handed it is still playing.

        :param hass_state: The raw state as reported by the entity.
        """
        if self._announcement_in_progress:
            # an announcement takes the entity over, its states say nothing about our stream
            return
        if self._attr_playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            self._ma_playback_started = True
        elif hass_state not in UNAVAILABLE_STATES and self._ma_playback_started:
            # the entity played our stream and stopped again, so the session ended with it
            self._ma_playback_active = False
            self._ma_playback_started = False

    def _get_image_url(self, attributes: dict[str, Any]) -> str | None:
        """Get the image URL from the attributes."""
        if entity_picture := attributes.get("entity_picture"):
            entity_picture = str(entity_picture)
            if entity_picture.startswith("http"):
                return entity_picture

            # Access via provider -> hass_prov
            prov = cast("HomeAssistantPlayerProvider", self.provider)

            # Use proxy for internal HA images
            # We create a MediaItemImage with the hass provider as source
            # This will trigger resolve_image on the hass provider when requested
            image = MediaItemImage(
                type=ImageType.THUMB,
                path=entity_picture,
                provider=prov.hass_prov.instance_id,
                remotely_accessible=False,
            )
            return self.mass.metadata.get_image_url(image)
        return None

    @property
    def _announcement_in_progress(self) -> bool:
        """Whether the core plays an announcement on the player of this entity."""
        return self.player is not None and bool(
            self.player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        )

    def _has_native_duplicate(self) -> bool:
        """Whether this device is also registered as a native Music Assistant player."""
        if not (mac := self.device_info.identifiers.get(IdentifierType.MAC_ADDRESS)):
            return False
        return normalized_mac(mac) in native_player_macs(self.mass)

    def _esphome_codec(self) -> ContentType | None:
        """Return the codec the ESPHome media player plays, None for any other player."""
        supported_formats: list[ESPHomeSupportedAudioFormat] | None = self._entity_data.get(
            "esphome_supported_audio_formats"
        )
        if not supported_formats:
            return None
        # prefer the media pipeline (purpose 0), but allow fallback to the announcements
        # pipeline if no media pipeline is available
        return ContentType.try_parse(min(supported_formats, key=lambda x: x["purpose"])["format"])
