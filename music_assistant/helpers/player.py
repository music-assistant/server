"""Helpers for player behavior."""

from __future__ import annotations

import time
from dataclasses import replace
from functools import lru_cache
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import EventType, MediaType, PlayerType

from music_assistant.constants import ATTR_SHOWN_AS, MASS_LOGO_ONLINE
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent
    from music_assistant_models.player import PlayerMedia, PlayerSource
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

_DEFAULT_ICONS_BY_PROVIDER = {
    "airplay": "airplay",
    "chromecast": "cast",
    "fully_kiosk": "tablet",
    "msx_bridge": "tv",
    "roku_media_assistant": "tv",
    "sonos": "sonos",
    "sonos_s1": "sonos",
    "wiim": "wiim",
}

_DEFAULT_ICONS_BY_PLAYER_TYPE = {
    PlayerType.CONTROLLER: "monitor",
    PlayerType.DISPLAY: "monitor",
    PlayerType.LIGHT: "sun",
    PlayerType.SOURCE: "vinyl",
    PlayerType.VISUALIZER: "monitor",
}

_DEFAULT_ICON_MATCHES = (
    ("homepod-mini", ("homepod",)),
    ("apple-tv", ("apple tv", "appletv")),
    (
        "google-nest",
        ("google home", "google nest", "nest audio", "nest hub", "nest mini"),
    ),
    ("voice-pe", ("home assistant voice", "voice pe", "voice preview edition")),
    ("sonos", ("sonos",)),
    ("wiim", ("wiim",)),
    ("soundbar", ("sound bar", "soundbar")),
    ("tv", (" tv", "smarttv", "television")),
    ("monitor", ("web browser",)),
    ("laptop", ("laptop", "notebook")),
    ("smartphone", ("iphone", "mobile application", "smartphone")),
    ("tablet", ("ipad", "tablet")),
    ("headphones", ("earbud", "headphone", "headset")),
    ("bluetooth", ("bluetooth",)),
    ("radio", ("radio",)),
    ("car", ("carplay",)),
)

# a position this many seconds behind where the count had got to is a count that started anew
_POSITION_RESTART_JUMP = 5


# asked for at every state update of a player, with the few values its device reports
@lru_cache(maxsize=512)
def get_default_player_icon(
    player_type: PlayerType,
    provider_domain: str | None,
    manufacturer: str | None,
    model: str | None,
) -> str:
    """
    Return the most appropriate default icon for a player.

    :param player_type: The player's functional type.
    :param provider_domain: The domain of the provider of the player's own protocol, None
        for a player without one.
    :param manufacturer: The device manufacturer reported by the provider.
    :param model: The device model reported by the provider.
    """
    if player_type in (PlayerType.GROUP, PlayerType.MULTI_CHANNEL):
        return "speakers"
    if player_type_icon := _DEFAULT_ICONS_BY_PLAYER_TYPE.get(player_type):
        return player_type_icon

    manufacturer_name = (manufacturer or "").casefold()
    model_name = (model or "").casefold()
    if manufacturer_name.startswith("apple") and model_name.startswith(("imac", "mac")):
        return "mac"

    device_description = f"{manufacturer_name} {model_name}"
    for icon, matches in _DEFAULT_ICON_MATCHES:
        if any(match in device_description for match in matches):
            return icon

    if provider_domain and (provider_icon := _DEFAULT_ICONS_BY_PROVIDER.get(provider_domain)):
        return provider_icon
    return "speaker"


def served_duration(media: PlayerMedia, stream_url: str) -> int | None:
    """
    Return the length in whole seconds to tell a player for the given stream, if known.

    After a seek, a stream of one item holds only the part that is left, but a flow stream
    carries on past it into the next track, so a flow gets the whole track's duration.

    :param media: The media the stream plays.
    :param stream_url: The URL the player gets the stream from.
    """
    duration = media.duration
    if "/flow/" not in stream_url:
        duration = media.stream_duration or duration
    # a media item without a length (an endless sound effect) carries 0
    return round(duration) if duration else None


def plays_as_flow(protocol_player: PlayerProtocol | None, media_type: MediaType) -> bool:
    """
    Return whether a queue plays as one continuous (flow) stream rather than one per item.

    The playback method setting of the protocol decides; a radio station or a live source
    never plays in flow mode.

    :param protocol_player: The protocol that plays the queue, None when none is known.
    :param media_type: The media type of what starts to play.
    """
    return (
        protocol_player is not None
        and protocol_player.flow_mode
        # flow_mode for live/infinite streams is pointless
        and media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
    )


def without_track_info(media: PlayerMedia) -> PlayerMedia:
    """
    Return the media as Music Assistant itself, with no track, artist, cover or length.

    For a player that plays the whole queue as one stream: what it is told at the start of that
    stream stays on its display for every track after it.

    :param media: The media of the queue item the stream starts at.
    """
    return replace(
        media,
        title="Music Assistant",
        artist=None,
        album=None,
        image_url=MASS_LOGO_ONLINE,
        duration=None,
        stream_duration=None,
    )


def get_available_player(mass: MusicAssistant, player_id: str) -> Player | None:
    """
    Return the player if it is available, else None (also for an unknown player).

    Available is what clients see as available: a player switched off at its power
    control counts as available, because playing to it powers it on.

    :param mass: The MusicAssistant instance.
    :param player_id: Id of the player to look up.
    """
    player = mass.players.get_player(player_id)
    if player is None or not player.available:
        return None
    return player


def can_start_playback(mass: MusicAssistant, player_id: str) -> bool:
    """
    Return whether a playback start on the player has a speaker to play on now.

    That is the player itself while it is available (see get_available_player). A group
    player plays on its members, so it needs one that is available and can render audio:
    a display or lighting member follows the group's playback but cannot play it.

    :param mass: The MusicAssistant instance.
    :param player_id: Id of the player to check.
    """
    if (player := get_available_player(mass, player_id)) is None:
        return False
    if player.type != PlayerType.GROUP:
        return True
    # the static members count too: a group can leave the ones that were off out of its
    # current members until it stops
    return any(
        (member := get_available_player(mass, member_id)) is not None
        and member.type in PLAYBACK_TARGET_TYPES
        for member_id in {*player.group_members, *player.static_group_members}
        if member_id != player.player_id
    )


def get_shown_as(queue_item: QueueItem | None) -> str | None:
    """
    Return the title a display shows instead of what the queue item is, if the item is hidden.

    :param queue_item: The queue item to show, if any.
    """
    return (
        cast("str | None", queue_item.extra_attributes.get(ATTR_SHOWN_AS)) if queue_item else None
    )


def get_active_queue_or_source(
    mass: MusicAssistant, player: Player
) -> PlayerQueue | PlayerSource | None:
    """
    Return the queue the playback owner of a player plays, or else the source it plays.

    :param mass: The MusicAssistant instance.
    :param player: The player, also one that hears its sync leader or group.
    :return: None when neither is known.
    """
    owner = mass.players.get_playback_owner(player)
    if queue := mass.players.get_active_queue(owner):
        return queue
    if owner.active_source in (
        owner.player_id,
        mass.player_queues.queue_id_for(owner.player_id),
    ):
        # the own queue of a player that is still registering
        return None
    return get_source_list_entry(mass, owner, owner.active_source)


def get_source_list_entry(
    mass: MusicAssistant, player: Player, source: str | None
) -> PlayerSource | None:
    """
    Return the entry of a player's source list for a source, such as its active source.

    A queue is listed under the id of its player, so the queue's own id finds that entry too.

    :param mass: The MusicAssistant instance.
    :param player: The player whose source list to search.
    :param source: The id of the source, None for no source.
    """
    if source is None:
        return None
    listed_ids = (source, mass.player_queues.player_id_for(source))
    return next((x for x in player.source_list if x.id in listed_ids), None)


class PlayerAvailabilityTracker:
    """Tell from player events when a player becomes available, see get_available_player."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the tracker; players that are available now are not reported.

        :param mass: The MusicAssistant instance.
        """
        self._mass = mass
        self._available = {
            player.player_id for player in mass.players.iter_players(return_unavailable=False)
        }

    def became_available(self, event: MassEvent) -> bool:
        """
        Return whether the event's player became available since the previous event passed.

        A player comes back by registering (PLAYER_ADDED) or by turning available while
        registered (PLAYER_UPDATED), so pass every PLAYER_ADDED, PLAYER_UPDATED and
        PLAYER_REMOVED event of the players to follow. A removed player counts as
        unavailable.

        :param event: A player event.
        """
        player_id = event.object_id
        if player_id is None:
            return False
        available = (
            event.event != EventType.PLAYER_REMOVED
            and get_available_player(self._mass, player_id) is not None
        )
        if not available:
            self._available.discard(player_id)
            return False
        if player_id in self._available:
            return False
        self._available.add(player_id)
        return True


class StreamPositionCounter:
    """
    Count on the position in a stream while its player starts its own count anew.

    A Sonos speaker starts its count at 0 again at every new title in a stream without an end.
    The counter returns each position as reported until it is started for such a stream.
    """

    def __init__(self) -> None:
        """Initialize the counter, stopped."""
        # the seconds played before the player's count last started anew, None while stopped
        self._offset: float | None = None
        # the position last reported while the player played on, with the time it was read at
        self._last_position: tuple[float, float] | None = None

    def start(self) -> None:
        """Count on from the start of a stream the player just loaded."""
        self._offset, self._last_position = 0.0, None

    def stop(self) -> None:
        """Return each position as reported from now on."""
        self._offset = None

    def interrupt(self) -> None:
        """Take note that the player does not play on, such as in a load, a pause or a stall."""
        self._last_position = None

    def count_on(self, position: float, *, is_playing: bool) -> float:
        """
        Return the position in the stream for the position its player reports now.

        :param position: The position the player reports, in seconds.
        :param is_playing: Whether the player reports that it plays.
        """
        if self._offset is None:
            return position
        if not is_playing:
            self.interrupt()
            return position + self._offset
        now = time.time()
        # only a jump back while the player plays on is a restart of its count
        if (last := self._last_position) is not None:
            counted_to = last[0] + now - last[1]
            if position < counted_to - _POSITION_RESTART_JUMP:
                self._offset += counted_to - position
        self._last_position = (position, now)
        return position + self._offset
