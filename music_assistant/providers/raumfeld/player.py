"""Teufel Raumfeld Player (one per Raumfeld room)."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import re
import time
from typing import TYPE_CHECKING, cast

from async_upnp_client.exceptions import UpnpActionError, UpnpError
from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import (
    ContentType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    RepeatMode,
)
from music_assistant_models.errors import (
    MusicAssistantError,
    PlayerCommandFailed,
    ResourceBusyError,
)
from music_assistant_models.player import DeviceInfo, PlayerMedia, PlayerSource

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    CONF_SAMPLE_RATES,
    EXTERNAL_PAUSE_IDLE_TIMEOUT,
    IcyMetadata,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.helpers.upnp import create_didl_metadata
from music_assistant.models.player_protocol import (
    PlayableFormat,
    PlaybackQuirk,
    PlayerProtocol,
    playable_formats_for,
)

from .constants import (
    CONF_RESTART_ON_JOIN,
    HOST_ERRORS,
    JOIN_SETTLE_INTERVAL,
    JOIN_SETTLE_TIME,
    PLAYER_CONFIG_ENTRIES,
    SOURCE_LINE_IN,
)
from .helpers import (
    container_object_id,
    external_source,
    library_uri,
    parse_didl_metadata,
    parse_duration,
    parse_play_mode,
    play_mode_for,
    query_last_change,
    room_player_type,
)
from .upnp import SERVICE_AV_TRANSPORT, SERVICE_RENDERING_CONTROL, get_action

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable
    from typing import Any, Concatenate

    from async_upnp_client.client import UpnpAction
    from music_assistant_models.config_entries import ConfigEntry
    from music_assistant_models.player_queue import PlayerQueue

    from .provider import RaumfeldPlayerProvider

# Poll interval (seconds) for the fast window right after a play/resume command, so MA sees
# the device actually start playing (Raumfeld renderers buffer before they start), and - with
# flow mode off - in the final seconds of a track, so its end is caught promptly.
FAST_POLL_INTERVAL = 1
# Relaxed interval while playing steadily, and the slow interval while idle, to keep the
# request rate on the Raumfeld host low.
PLAYING_POLL_INTERVAL = 5
IDLE_POLL_INTERVAL = 15
# The same, for a room whose events come in: every change of what it plays, whether it
# plays, its volume and its power is read at once (see state_event), and the position,
# which no event is sent for, runs on in Music Assistant between reads.
PLAYING_EVENTS_POLL_INTERVAL = 15
IDLE_EVENTS_POLL_INTERVAL = 60
# How long (seconds) after an event to read the room's state: a change comes in as a few
# events within a fraction of a second (measured), which one read takes in.
EVENT_POLL_DELAY = 0.3
# How long (seconds) after a play/resume command to keep polling fast, so MA catches
# the device actually starting playback (Raumfeld renderers buffer before they start).
STARTUP_POLL_WINDOW = 20
# How long (seconds) after a play command to wait before telling the zone which track of
# the flow stream plays, so it has taken the stream it was given first.
FLOW_ANNOUNCE_SETTLE_TIME = 5
# How far ahead (seconds) of the end of a track in the flow stream to time the announcement
# of the next one; a poll inside this window sets the timer again with the latest position.
FLOW_ANNOUNCE_LOOKAHEAD = 30
# How long (seconds) after the timer announced the next track the queue may still report
# the track that ended; MA moves the queue on when a poll reports the zone past it.
FLOW_QUEUE_LAG = 12
# Only re-anchor MA's elapsed-time clock when the reported flow position diverges from
# the expected (extrapolated) position by more than this many seconds. Keeps the
# progress bar smooth despite the device's 1-second position granularity while a real
# divergence (a seek, a stall) is still corrected promptly.
POSITION_DRIFT_THRESHOLD = 1.0
# The settings below only matter with flow mode switched off, where each queue item is
# played as its own stream. Queued on the player, the provider starts the next one itself.
# How close (seconds) to the track's end counts as "near the end": both switches to the
# fast poll and gates auto-advance, so a mid-track buffer stall can't pass for a finish.
NEAR_END_WINDOW = 10
# How far (seconds) the zone's reported position sits behind the audio actually playing,
# measured as the zone clock at the moment the room's renderer flips PLAYING -> STOPPED at
# the real end of a track (+1.00 / +0.74 / +1.00 over three tracks). Used to time the end
# watch below: a track's audio ends this much before the zone's clock says it does.
POSITION_REPORT_LAG = 1.0
# When a stream ends the renderer holds on to its audio hardware for one second (its own log:
# "Renderer abandons AudioHardware (delay: 1 seconds)"); a next stream arriving within that
# second is played straight away, one arriving later finds the output muted, and that mute
# is only lifted once the track is already playing - swallowing its first moments. MA's
# 1-second poll alone misses that window, so from the moment a track is due to end, read
# the transport every ADVANCE_WATCH_INTERVAL seconds (~40ms a read) and start the next track
# as soon as it reports stopped. Reading it rather than acting on the predicted time alone
# cannot cut a track short when its metadata duration is off.
ADVANCE_WATCH_INTERVAL = 0.25
ADVANCE_WATCH_ATTEMPTS = 12
# When a room has no addressable zone (e.g. it just detached during a group leadership
# handover), how many times to (re)create one, and how long (seconds) to wait each time for
# the host to publish a zone change before looking again.
# The host lists a new zone after about a second and publishes its renderer, which playback
# is addressed to, up to three seconds after that (measured: 1.1 - 4.3 s in total).
ZONE_CREATE_ATTEMPTS = 3
ZONE_WAIT_TIMEOUT = 6.0
ZONE_WAIT_INTERVAL = 0.1

# After leaving standby, how long (seconds) to wait for a room to report awake before
# playing, so the first play command is not dropped while the renderer powers on.
WAKE_TIMEOUT = 5.0
WAKE_POLL_INTERVAL = 0.3

# The power state the host reports for a room that was switched off. A room in
# AUTOMATIC_STANDBY merely went idle and wakes by itself for playback, so it counts as on:
# every idle room ends up there, and reporting those as off would have MA ungroup them.
POWER_STATE_OFF = "MANUAL_STANDBY"
# How long (seconds) after a power command the host's reported power state is ignored, as
# it follows the command with a delay and would briefly report the old state back.
POWER_SETTLE_TIME = 5.0


# Features that only apply while something other than Music Assistant is playing, and then
# only as far as the host lists the matching transport action for that source.
# The scheme of the uri reported for an external source's current media. It names the item
# the host has loaded, never the address the host streams it from.
EXTERNAL_URI_SCHEME = "raumfeld://"

# How long (seconds) a handover of this room's queue to the rooms that play on may take. A
# stop that arrives in that time is MA ending the queue here, not a request to stop the
# Spotify Connect session that took the room.
QUEUE_HANDOVER_TIMEOUT = 30.0

# The AVTransport error for a transition the transport cannot make from its current state,
# which is what a Stop on a zone that already stopped answers.
TRANSITION_NOT_AVAILABLE = 701

EXTERNAL_SOURCE_FEATURES = {
    PlayerFeature.PAUSE,
    PlayerFeature.NEXT_PREVIOUS,
    PlayerFeature.SEEK,
}


def _changes_playback[**P, R](
    func: Callable[Concatenate[RaumfeldPlayer, P], Coroutine[Any, Any, R]],
) -> Callable[Concatenate[RaumfeldPlayer, P], Coroutine[Any, Any, R]]:
    """Mark a command that changes what plays, so polls do not apply readings from before it."""

    @functools.wraps(func)
    async def wrapper(player: RaumfeldPlayer, /, *args: P.args, **kwargs: P.kwargs) -> R:
        player._playback_changes += 1
        player._playback_generation += 1
        # an announcement still on its way describes the playback this command changes
        task = player.mass.get_task(player._announce_task_id) if player._flow_url else None
        if task is not None and not task.done():
            task.cancel()
            player._announced_item_id = None
        try:
            return await func(player, *args, **kwargs)
        finally:
            player._playback_changes -= 1
            # a poll that overlapped the command read the state from before it ended
            player._playback_generation += 1

    return wrapper


def _map_transport_state(state: str | None) -> PlaybackState:
    """Map a UPnP ``CurrentTransportState`` value to a Music Assistant PlaybackState."""
    value = (state or "").upper()
    if value in ("PLAYING", "TRANSITIONING"):
        return PlaybackState.PLAYING
    if value in ("PAUSED_PLAYBACK", "PAUSED_RECORDING"):
        return PlaybackState.PAUSED
    return PlaybackState.IDLE


def _near_track_end(pos: dict[str, str]) -> bool:
    """Return whether the playing track is within NEAR_END_WINDOW of its end."""
    elapsed = parse_duration(pos.get("RelTime"))
    if elapsed is None:
        return False
    duration = parse_duration(pos.get("TrackDuration"))
    # an unknown duration cannot rule the end out, so it must not block the advance
    return not duration or elapsed >= duration - NEAR_END_WINDOW


def _newest_generations(rooms: Iterable[tuple[str, int]]) -> dict[str, int]:
    """
    Return each room with the newest playback generation it is listed with.

    :param rooms: Pairs of a room's protocol id and the generation of a stream it joined.
    """
    # a room that joined more than once counts with the newest stream it joined
    newest: dict[str, int] = {}
    for pid, generation in rooms:
        newest[pid] = max(generation, newest.get(pid, generation))
    return newest


class RaumfeldPlayer(PlayerProtocol):
    """A single Raumfeld room, exposed to Music Assistant as a player."""

    _attr_type = PlayerType.PLAYER
    # the host reports what is playing accurately, so a source Music Assistant has no name
    # of its own for counts as a takeover too
    _attr_trusts_reported_source = True
    # a source the host keeps loaded after a stop is reported as paused (see
    # _update_zone_source); give up on it when nobody resumes it
    _attr_external_pause_idle_timeout = EXTERNAL_PAUSE_IDLE_TIMEOUT
    # set before the player is fully constructed, as the base class reads the features
    _external_source: PlayerSource | None = None
    # the transport actions the host allows for the external source
    _external_actions: frozenset[str] | set[str] = frozenset()
    # shuffle and repeat share one play mode, so a change reads the other and sends both;
    # held across that, so two changes at once do not undo each other
    _play_mode_lock: asyncio.Lock | None = None
    # bumped when a command that changes what plays starts and when it ends, and the
    # number of such commands running, so a poll can tell its readings no longer apply
    _playback_generation = 0
    # In flow mode: the queue's stream the zone plays, and the queue item last announced to
    # the zone, so the Raumfeld app follows each track of the one continuous stream.
    _flow_url: str | None = None
    _announced_item_id: str | None = None
    # the queue position of the item last announced, and when it was announced
    _announced_index: int | None = None
    _announced_at = 0.0
    # the queue item whose end the timer announced the next track at
    _passed_item_id: str | None = None
    _playback_changes = 0
    # join checks still waiting for their rooms to be hooked in, and rooms that are hooked
    # in and wait for the restart of a join check that still waits, with the playback
    # generation of the stream each one joined (see _check_join); replaced, never changed
    _joins_settling = 0
    _rooms_to_restart_for: tuple[tuple[str, int], ...] = ()
    # the rooms among those that could not hook into the stream they joined
    _rooms_stuck: tuple[tuple[str, int], ...] = ()
    # until when a stop is taken as MA ending this room's queue during a handover
    _handover_until = 0.0
    # what a zone source was playing when it was stopped, to start it again later:
    # (current media uri, transport uri, its metadata, track number, position)
    _resume_context: tuple[str, str, str, int, str | None] | None = None
    # whether the volume and mute of the room's own renderer come in as events
    _rendering_events: bool = False
    # whether the transport of the room's own renderer (Spotify Connect) comes in as events
    _room_transport_events: bool = False
    # the description URL of the zone whose events come in, if the room is in one
    _zone_events: str | None = None
    # held by a poll, so a poll an event asked for does not run alongside the regular one
    _poll_lock: asyncio.Lock | None = None
    # a poll an event asked for runs, and another event came in during it
    _event_poll_running = False
    _event_poll_again = False
    # the source that was active when the resume context was read
    _resume_source: str | None = None
    # the (sample_rate, bit_depth) pairs offered when the running stream started: MA picks
    # its format from these, and does not say which one it picked
    _stream_rates: list[tuple[int, int]] | None = None

    def __init__(
        self,
        provider: RaumfeldPlayerProvider,
        protocol_id: str,
        room: str,
    ) -> None:
        """Init the player for the given Raumfeld room."""
        super().__init__(provider, protocol_id)
        self.room = room
        self._attr_name = room
        self._attr_available = True
        self._attr_needs_poll = True
        self._attr_poll_interval = FAST_POLL_INTERVAL
        # timestamp of the last play/resume command, used to poll fast during startup
        self._play_started_at = 0.0
        # With flow mode off: the next queue item MA handed over (enqueue_next_media), whether
        # the playing track should advance to it when it finishes, and the playing state and
        # near-end flag seen on the previous poll (to recognise a track that has finished).
        self._next_media: PlayerMedia | None = None
        self._advance_armed = False
        self._prev_playing = False
        self._near_end = False
        # The source of playback Music Assistant did not start (Spotify Connect, the
        # Raumfeld app), and whether the room's own renderer plays it rather than its zone:
        # Spotify Connect in single-room mode takes the room out of every zone.
        self._external_source: PlayerSource | None = None
        self._static_sources: list[PlayerSource] = []
        # source id -> (object id, container) of the station buttons offered as sources
        self._library_sources: dict[str, tuple[str, bool]] = {}
        self._external_via_room = False
        # (device description URL, service, action name) -> the action, see _call_action
        self._upnp_actions: dict[tuple[str, str, str], UpnpAction] = {}
        # timestamp of the last power command, see POWER_SETTLE_TIME
        self._power_changed_at = 0.0
        self._advance_task_id = f"raumfeld_advance_{protocol_id}"
        self._attr_device_info = DeviceInfo(
            model=provider.room_model(room) or "Raumfeld",
            manufacturer="Teufel",
            software_version=provider.room_software_version(room),
        )
        self._attr_type, self._attr_channel_layout = room_player_type(
            provider.room_speaker_count(room)
        )
        # Expose the room's media-renderer UUID (and IP) so Music Assistant links this
        # native player to the same renderer's DLNA/Chromecast/Sendspin representation
        # instead of showing them as duplicate players.
        renderer_uuid, renderer_ip = provider.resolve_room_renderer(room)
        # (stream url, title) of this room's analog Line-In input, if it has one
        self._line_in: tuple[str, str] | None = provider.line_in(renderer_uuid)
        if renderer_uuid:
            self._attr_device_info.add_identifier(IdentifierType.UUID, renderer_uuid)
        # The IP is also needed for the room whose renderer runs on the host: its Chromecast
        # and Sendspin outputs share no UUID with the renderer, so without it they would
        # become players of their own.
        # The host's other renderers on that IP are its virtual zone renderers, which the
        # DLNA provider ignores, so they can no longer be linked to this room.
        if renderer_ip:
            self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, renderer_ip)
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.SET_MEMBERS,
            # ENQUEUE offers the playback method that hands over each queue item on its own:
            # the provider then starts it when the current one ends. With the continuous
            # stream (the default) MA never enqueues, so this changes nothing there.
            PlayerFeature.ENQUEUE,
            # NOTE: we deliberately do NOT advertise PlayerFeature.PAUSE. Raumfeld
            # renderers drop the HTTP connection on a UPnP Pause and re-fetch the stream
            # from the start on Play, so an in-place pause/resume restarts the track.
            # Without PAUSE, MA treats pause as stop and, on resume, re-streams the track
            # from the stored position (resume_pos) - which resumes where the user paused.
        }
        self._update_power()
        # Raumfeld rooms can be (sync-)grouped with any other room of this provider.
        self._attr_can_group_with = {provider.instance_id}
        # expose the room's analog input as a selectable source when it has one
        if self._line_in is not None:
            self._attr_supported_features.add(PlayerFeature.SELECT_SOURCE)
            self._static_sources = self._line_in_sources()
            self._attr_source_list = list(self._static_sources)

    @property
    def raumfeld(self) -> RaumfeldPlayerProvider:
        """Return the owning provider (typed)."""
        return cast("RaumfeldPlayerProvider", self.provider)

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        if self._presented_external() is None:
            # the controls of an external source go with it, also when MA stopped presenting
            # it on its own (its idle timeout)
            return self._attr_supported_features - EXTERNAL_SOURCE_FEATURES
        return self._attr_supported_features

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of a room in how it wants its audio delivered."""
        # with flow mode off, a room gets a track in WAV or MP3 as a file
        return {PlaybackQuirk.FETCHES_FILES}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return the continuous stream, the playback method that plays gapless on Raumfeld."""
        # The zone renderer has no SetNextAVTransportURI, so a stream per queue item tears the
        # transport down at every track boundary: a short gap. One continuous stream, relayed
        # by the host to every room in the zone, is gapless - in groups too. With each item as
        # its own stream there is a gap between tracks, but the Raumfeld app then shows each
        # track's own elapsed time and duration.
        return PlaybackMethod.CONTINUOUS

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        # The base default is the highest level the player offers, which is uncompressed
        # audio. Raumfeld plays the queue as one continuous flow stream by default (see
        # default_playback_method), so a WAV stream carries its format only in the single
        # header at the very start of the whole queue. A room joining a running zone hooks
        # into the host's relay mid-stream, never sees that header, and plays the headerless
        # PCM as noise - and does not recover until the flow restarts. With flow mode off the
        # damage is limited (each track is its own file with its own header, so a joiner
        # recovers at the next track), but flow is the default. FLAC frames are
        # self-describing, so a joiner locks on cleanly regardless - hence lossless
        # compressed, not uncompressed.
        return PlaybackQuality.LOSSLESS_COMPRESSED

    @property
    def default_icy_metadata(self) -> IcyMetadata:
        """Return basic: the Raumfeld app follows the titles in the continuous stream."""
        # The stream never changes - it is one flow for the whole queue - so the ICY
        # StreamTitle, which the host parses out of the relayed stream, is how the Raumfeld
        # app follows the title of each track. "basic" rather than "full": the cover link
        # "full" adds (StreamURL) is not used by the Raumfeld app, and "full" writes the
        # stream in large blocks that a zone can run dry on at a track change.
        return IcyMetadata.BASIC

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return the player-specific config entries (sample-rate / bit-depth options)."""
        return [*PLAYER_CONFIG_ENTRIES]

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await super().on_detach()
        self.mass.cancel_timer(self._announce_timer_id)
        self.mass.cancel_task(self._announce_task_id)
        self.mass.cancel_timer(self._event_poll_timer_id)
        # the timer is held by mass, not by this player, so it would otherwise fire after
        # it is gone, against a dropped player
        self._clear_next()

    @property
    def needs_poll(self) -> bool:
        """Return if the player needs to be polled: only while its room is there."""
        # a room the host no longer lists (a speaker in deep standby, or a lost connection)
        # has nothing to read, and every read of it fails; it is polled again once back
        return self._attr_needs_poll and self._attr_available

    def on_player_media_updated(self) -> None:
        """Announce a new track of the flow stream to the zone, once MA reaches it."""
        self._maybe_announce_flow_item()

    def set_available(self, available: bool) -> None:
        """
        Set the availability of this player.

        :param available: Whether the player is currently reachable/usable.
        """
        self._attr_available = available
        if not available:
            # it is no longer polled, so nothing would end the playback it last reported;
            # a poll still waiting for an answer must not bring that back
            self._playback_generation += 1
            self._attr_playback_state = PlaybackState.IDLE
        self.update_state()

    def set_room(self, room: str) -> None:
        """
        Follow a Raumfeld room rename: update the name used for host calls and display.

        :param room: The room's current name as reported by the host.
        """
        # the protocol id is tied to the hardware, but the host is addressed by room name, so
        # the stored name must track a rename or play/stop/volume would target a stale name
        if room == self.room:
            return
        self.room = room
        self._attr_name = room
        self.update_state()

    def set_software_version(self, version: str | None) -> None:
        """
        Show the software version of this room's speaker, keeping the known one if unread.

        :param version: The version the speaker reports, or ``None`` if it was not read.
        """
        if version is None or version == self._attr_device_info.software_version:
            return
        self._attr_device_info.software_version = version
        self.update_state()

    def set_model(self, model: str | None) -> None:
        """
        Show the model of the speaker the room plays through, keeping the known one if unread.

        :param model: The model name the speaker reports, or ``None`` if it was not read.
        """
        if model is None or model == self._attr_device_info.model:
            return
        self._attr_device_info.model = model
        self.update_state()

    def set_speaker_count(self, speakers: int) -> None:
        """
        Follow the speakers of the room: a room of several is one multi-channel player.

        :param speakers: The number of speakers the host lists in the room now.
        """
        player_type = room_player_type(speakers)
        if player_type == (self._attr_type, self._attr_channel_layout):
            return
        self._attr_type, self._attr_channel_layout = player_type
        self.update_state()

    async def set_renderer(self, renderer_uuid: str | None, renderer_ip: str | None) -> None:
        """
        Report the renderer the room plays through, as the host lists it now.

        :param renderer_uuid: The UUID of the room's renderer, or ``None`` to keep the known one.
        :param renderer_ip: The IP address of the room's renderer, or ``None`` to keep the known one.
        """
        identifiers = self._attr_device_info.identifiers
        changed = False
        for identifier_type, value in (
            (IdentifierType.UUID, renderer_uuid),
            (IdentifierType.IP_ADDRESS, renderer_ip),
        ):
            if value and identifiers.get(identifier_type) != value:
                self._attr_device_info.add_identifier(identifier_type, value)
                changed = True
        if changed:
            # publishes the identity of the room under its renderer's new address
            await self.mass.players.register(self)

    def set_line_in(self, line_in: tuple[str, str] | None) -> None:
        """
        Offer the Line-In of the speaker the room plays through, or none if it has none.

        :param line_in: The ``(stream url, title)`` of the speaker's Line-In, or ``None``.
        """
        if line_in == self._line_in:
            return
        self._line_in = line_in
        buttons = [source for source in self._static_sources if source.id != SOURCE_LINE_IN]
        self._offer_sources([*self._line_in_sources(), *buttons])
        self.update_state()

    def set_station_buttons(self, buttons: list[tuple[int, str, str, bool]]) -> None:
        """
        Offer this speaker's station buttons as sources.

        :param buttons: The station buttons: ``(button, object id, title, container)``.
        """
        library: dict[str, tuple[str, bool]] = {}
        sources = [source for source in self._static_sources if source.id == SOURCE_LINE_IN]
        for button, object_id, title, container in buttons:
            source_id = f"station_button_{button}"
            library[source_id] = (object_id, container)
            sources.append(PlayerSource(id=source_id, name=f"Button {button}: {title}"))
        if library == self._library_sources and [(s.id, s.name) for s in sources] == [
            (s.id, s.name) for s in self._static_sources
        ]:
            return
        self._library_sources = library
        self._offer_sources(sources)
        self.update_state()

    def set_group_members(self, member_ids: list[str]) -> None:
        """
        Set this player's sync-group members (leader first), or ``[]`` when solo.

        :param member_ids: Protocol ids of the rooms in the group, this room (the leader) first.
        """
        # keep the order MA already has for the same rooms, and stay quiet when nothing changed
        if set(member_ids) == set(self._attr_group_members) and (
            not member_ids or member_ids[0] == self.protocol_id
        ):
            return
        added = set(member_ids) - set(self._attr_group_members)
        self._attr_group_members = member_ids
        self.update_state()
        if added and self.leads_group:
            # rooms grouped in the Raumfeld app join the running stream just the same; the
            # check looks at playback once a play in progress has finished
            self.mass.create_task(self._check_join(sorted(added)))

    @property
    def leads_group(self) -> bool:
        """Return whether this player currently leads a sync group in Music Assistant."""
        return len(self._attr_group_members) > 1 and self._attr_group_members[0] == self.protocol_id

    @property
    def plays_own_queue(self) -> bool:
        """Return whether this player is playing a queue Music Assistant started on it."""
        return self._queue_is_source() and self._attr_playback_state == PlaybackState.PLAYING

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the formats of a group this room leads, or those its own setting narrows."""
        if not self.leads_group:
            return super().playable_formats
        # The host relays the leader's stream to every room of the zone as it is, without
        # converting it for a room that cannot play it (measured), so a group plays only
        # the rates each of its rooms plays.
        rates = set(self._configured_sample_rates())
        for pid in self._attr_group_members[1:]:
            if isinstance(member := self.provider.get_protocol(pid), RaumfeldPlayer):
                rates &= set(member._configured_sample_rates())
        return playable_formats_for(
            (ContentType.WAV, ContentType.FLAC, ContentType.MP3), sorted(rates) or [(44100, 16)]
        )

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True for a room that leads a group, which plays the rates of all its rooms."""
        return self.leads_group

    async def power(self, powered: bool) -> None:
        """Send POWER command: wake the room, or switch it off (manual standby)."""
        self._power_changed_at = time.time()
        if powered:
            await self._wake_rooms([self.room], strict=True)
        else:
            try:
                await self.raumfeld.enter_standby(self.room)
            except HOST_ERRORS as err:
                raise PlayerCommandFailed(f"Failed to power off {self.room}: {err!r}") from err
        self._attr_powered = powered
        self.update_state()

    @_changes_playback
    async def play(self) -> None:
        """Send PLAY/resume command."""
        self._drop_ended_external()
        if self._external_source is not None:
            # resume what the host or the speaker itself was playing, where it paused
            await self._external_command("Play", Speed="1")
            # the position was frozen at the pause; it runs on from now, not from then
            self._attr_elapsed_time_last_updated = time.time()
            self._attr_playback_state = PlaybackState.PLAYING
            self.update_state()
            return
        self._mark_play_started()
        try:
            zone = await self._ensure_playable_zone()
            await self._wake_rooms(zone)
            await self._zone_command(zone, "Play", Speed="1")
        except HOST_ERRORS as err:
            raise PlayerCommandFailed(f"Failed to resume {self.room}: {err!r}") from err

    @_changes_playback
    async def stop(self) -> None:
        """Send STOP command."""
        # a queue handed over takes its next item along: nothing may start here after it
        self._clear_next()
        if time.time() < self._handover_until:
            # MA ends this room's queue while handing it over; the room itself left the
            # group's zone (to Spotify Connect, say), and what it plays now must go on
            self._handover_until = 0.0
            return
        # we treat pause as stop; freeze the extrapolated position into the anchor so the
        # paused progress bar stays where playback was, instead of snapping back to the
        # last (behind) poll anchor
        self._freeze_elapsed()
        self._drop_ended_external()
        # a Raumfeld line-in keeps playing through a normal transport stop, so when we are
        # leaving the line-in hard-stop the room(s) by putting them into (manual) standby
        hard_stop = self._attr_active_source == SOURCE_LINE_IN
        # only a room that is part of an active zone has something to stop; a
        # standby/unassigned room has no zone the host can address
        if self._external_via_room:
            # Spotify Connect plays on the room's own renderer, outside any zone
            await self._external_command("Stop")
        elif (zone := self._active_zone()) is not None:
            if self.raumfeld.zone_location(zone) is None:
                # the rooms of the zone changed a moment ago (a group dissolved, say): the
                # host publishes the zone's renderer again a few seconds after that
                await self._wait_for_zone([self.room], addressable=True)
                zone = self._active_zone() or zone
            if self._presented_external() is not None:
                # MA may replay this source later (after an announcement, say), when the
                # zone has something else loaded
                self._resume_context = await self._read_resume_context(zone)
                self._resume_source = self._attr_active_source
            try:
                await self._zone_command(zone, "Stop")
                if hard_stop:
                    for room in zone:
                        await self.raumfeld.enter_standby(room)
            except HOST_ERRORS as err:
                # do not report IDLE while the renderer may still be playing
                raise PlayerCommandFailed(f"Failed to stop {self.room}: {err!r}") from err
        # Spotify Connect ends its session on a stop
        if self._external_via_room:
            self._clear_external()
        if self._external_source is None:
            self._attr_active_source = None
        else:
            # poll again shortly, so the loaded source shows as resumable without delay
            self._attr_poll_interval = FAST_POLL_INTERVAL
        # Idle for now, also for a source the zone keeps loaded: MA waits for an idle room
        # before it switches sources or announces. The next poll reports a loaded source
        # as paused again, so it can be resumed.
        self._attr_playback_state = PlaybackState.IDLE
        self.update_state()

    @_changes_playback
    async def pause(self) -> None:
        """Send PAUSE command (only offered while an external source is playing)."""
        await self._external_command("Pause")
        self._freeze_elapsed()
        self._attr_playback_state = PlaybackState.PAUSED
        self.update_state()

    async def next_track(self) -> None:
        """Send NEXT TRACK command (only offered while an external source is playing)."""
        await self._external_command("Next")

    async def previous_track(self) -> None:
        """Send PREVIOUS TRACK command (only offered while an external source is playing)."""
        await self._external_command("Previous")

    async def set_shuffle(self, shuffle_enabled: bool) -> None:
        """
        Handle SET SHUFFLE for the external source.

        :param shuffle_enabled: Whether the source should play its content shuffled.
        """
        async with self._play_mode_guard():
            repeat = self._external_repeat_mode()
            if shuffle_enabled and repeat == RepeatMode.ONE:
                # no mode shuffles and repeats one track; the Raumfeld app repeats all then
                repeat = RepeatMode.ALL
            await self._set_play_mode(shuffle_enabled, repeat)

    async def set_repeat(self, repeat_mode: RepeatMode) -> None:
        """
        Handle SET REPEAT for the external source.

        :param repeat_mode: The repeat mode the source should apply.
        """
        if repeat_mode == RepeatMode.ONE and "RepeatTrack" not in self._external_actions:
            # Spotify Connect repeats no single track here; MA's repeat button steps from
            # all to one to off, so it moves on to off rather than stopping at all
            repeat_mode = RepeatMode.OFF
        async with self._play_mode_guard():
            source = self._external_source
            shuffle = bool(source and source.shuffle_enabled) and repeat_mode != RepeatMode.ONE
            await self._set_play_mode(shuffle, repeat_mode)

    @_changes_playback
    async def seek(self, position: int) -> None:
        """Send SEEK command (only offered while an external source is playing)."""
        position = max(position, 0)
        hours, remainder = divmod(position, 3600)
        target = f"{hours:02d}:{remainder // 60:02d}:{remainder % 60:02d}"
        await self._external_command("Seek", Unit="ABS_TIME", Target=target)
        self._attr_elapsed_time = float(position)
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    @_changes_playback
    async def play_media(self, media: PlayerMedia) -> None:
        """
        Handle PLAY MEDIA: point the room's zone at the MA stream URL.

        In flow mode (the default) this is the whole queue as one continuous stream and MA
        advances the queue inside it, so this runs on the first play and again whenever MA
        restarts the flow (a seek, for example). With flow mode off it is one
        queue item. Queued on the player, the provider starts the next one itself when this
        one finishes; track by track, the queue does.
        """
        self._drop_ended_external()
        if media.uri.startswith(EXTERNAL_URI_SCHEME):
            # MA resumes "the current media", which here is an item of the host's own
            if self._external_source is not None:
                # still loaded on the zone
                await self.play()
                return
            context = self._resume_context
            if context is not None and context[0] == media.uri:
                # the zone has something else loaded by now (an announcement)
                await self._restore_zone_source(context)
                return
            # Nothing left to start again. Spotify Connect is the case: any other playback
            # on the room, an announcement included, takes it out of single-room mode and
            # ends the session, which only the Spotify app can start again.
            self.logger.debug("Nothing to resume on %s for %s", self.room, media.uri)
            self._attr_playback_state = PlaybackState.IDLE
            self.update_state()
            return
        self._mark_play_started()
        # a new item supersedes the queued next one; queued on the player, MA enqueues the
        # next after it again
        self._clear_next()
        self._clear_external()
        self._advance_armed = not self.flow_mode
        # MA picks the format from the rates offered now, except for audio another player
        # already encoded (a Universal Group's stream, an announcement), which comes as it is
        self._stream_rates = (
            None
            if media.media_type in (MediaType.FLOW_STREAM, MediaType.ANNOUNCEMENT)
            else self.get_supported_sample_rates()
        )
        url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        didl_metadata = create_didl_metadata(
            media, url, self.mass.streams.stream_url_serves_as_file(url)
        )
        self._flow_url = url if self._is_queue_flow(url) else None
        self._announced_item_id = None
        self._announced_index = None
        self._passed_item_id = None
        self.mass.cancel_timer(self._announce_timer_id)
        self.mass.cancel_task(self._announce_task_id)
        try:
            zone = await self._ensure_playable_zone()
            # wake any room in (manual) standby first: a manually-standby renderer does not
            # auto-power-on for playback and the host answers "Please turn on a device"
            await self._wake_rooms(zone)
            # re-pointing a zone that is still playing (a seek, a track picked by the user, or
            # MA restarting the flow) needs a clean stop first; a stopped zone takes the new
            # stream directly.
            if self._attr_playback_state == PlaybackState.PLAYING:
                await self._stop_before_switching(zone)
            await self._zone_command(
                zone, "SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=didl_metadata
            )
            await self._zone_command(zone, "Play", Speed="1")
        except HOST_ERRORS as err:
            raise PlayerCommandFailed(f"Failed to start playback on {self.room}: {err!r}") from err
        if self._stream_rates is not None:
            # the renderer fetched the stream while this ran, and MA picked its format from
            # the rates offered at that moment; a group change meanwhile can have widened them
            self._stream_rates = sorted(
                set(self._stream_rates) | set(self.get_supported_sample_rates())
            )
        # optimistic state update; poll() will reconcile with the device
        self.set_current_media(uri=url, clear_all=True)
        self._attr_active_source = self._queue_id
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    @_changes_playback
    async def select_source(self, source: str) -> None:
        """Handle SELECT_SOURCE: play the Line-In or one of the station buttons."""
        if source in self._library_sources:
            context = self._resume_context
            if context is not None and self._resume_source == source and self._announcing():
                # MA selects the button again after an announcement: go on where it was
                await self._restore_zone_source(context)
                return
            # the button may have been given another item since the buttons were last read
            await self.raumfeld.refresh_station_buttons(self)
            if (library_item := self._library_sources.get(source)) is None:
                raise PlayerCommandFailed(f"{source} has nothing assigned on {self.room} any more")
            await self._play_library_item(source, *library_item)
            return
        if source != SOURCE_LINE_IN or self._line_in is None:
            raise PlayerCommandFailed(f"Unknown source '{source}' for {self.room}")
        url, _title = self._line_in
        self._mark_play_started()
        self._clear_next()  # a live input never ends, so never auto-advance
        didl_metadata = create_didl_metadata(PlayerMedia(uri=url, title="Line-in"), url)
        try:
            zone = await self._ensure_playable_zone()
            await self._wake_rooms(zone)
            await self._stop_before_switching(zone)
            await self._zone_command(
                zone, "SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=didl_metadata
            )
            await self._zone_command(zone, "Play", Speed="1")
        except HOST_ERRORS as err:
            raise PlayerCommandFailed(f"Failed to select Line-In on {self.room}: {err!r}") from err
        self._attr_active_source = SOURCE_LINE_IN
        self.set_current_media(uri=url, clear_all=True, title="Line-in")
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next queue item (flow mode off only)."""
        # the zone renderer cannot take a next item itself, so keep it and start it from
        # poll() / the end watch when the current track finishes
        self._next_media = media

    def on_file_requested_again(self) -> None:
        """Read the room's state back after its zone resumed or seeked by itself."""
        # the zone sends no event for its position, which would leave the old one on
        # display until the next regular poll
        self.state_event()

    async def volume_set(self, volume_level: int) -> None:
        """Send VOLUME_SET command (Raumfeld volume is 0-100, same as MA)."""
        if (location := self.raumfeld.room_renderer_location(self.room)) is None:
            raise PlayerCommandFailed(
                f"Failed to set volume on {self.room}: its renderer is unknown"
            )
        try:
            await self._call_action(
                location,
                SERVICE_RENDERING_CONTROL,
                "SetVolume",
                Channel="Master",
                DesiredVolume=volume_level,
            )
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(f"Failed to set volume on {self.room}: {err!r}") from err
        self._attr_volume_level = volume_level
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Send VOLUME_MUTE command to this room's renderer."""
        # Mute the room's own renderer rather than its zone: the zone mutes every room in
        # the group at once, and a room that plays nothing is in no zone at all.
        if (location := self.raumfeld.room_renderer_location(self.room)) is None:
            raise PlayerCommandFailed(f"Failed to mute {self.room}: its renderer is unknown")
        try:
            await self._call_action(
                location, SERVICE_RENDERING_CONTROL, "SetMute", Channel="Master", DesiredMute=muted
            )
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(f"Failed to mute {self.room}: {err!r}") from err
        self._attr_volume_muted = muted
        self.update_state()

    def set_zone_events(self, location: str | None) -> None:
        """
        Set the zone whose events come in, so it is read on its events and seldom otherwise.

        :param location: The description URL of the room's zone renderer, or ``None``.
        """
        self._zone_events = location

    def zone_event(self, location: str) -> None:
        """
        Read the room's zone soon, after it reported a change.

        :param location: The description URL of the zone renderer that sent the event.
        """
        self._zone_events = location
        self.state_event()

    def state_event(self) -> None:
        """Read the room's state soon, after a sign that it changed."""
        self.mass.call_later(
            EVENT_POLL_DELAY, self._start_event_poll, task_id=self._event_poll_timer_id
        )

    def set_rendering_events(self, followed: bool) -> None:
        """
        Set whether the volume and mute of the room's own renderer come in as events.

        :param followed: Whether they do; if not, they are read on every poll.
        """
        self._rendering_events = followed

    def set_room_transport_events(self, followed: bool) -> None:
        """
        Set whether the transport of the room's own renderer comes in as events.

        :param followed: Whether it does; if not, Spotify Connect on the room is read often.
        """
        self._room_transport_events = followed

    def apply_rendering_event(self, changes: dict[str, str]) -> None:
        """
        Take over a volume or mute change the room's own renderer reported.

        :param changes: The state variables the renderer's event changed.
        """
        updated = False
        if (volume := changes.get("Volume")) is not None and volume.isdigit():
            self._attr_volume_level = int(volume)
            updated = True
        if (muted := changes.get("Mute")) is not None:
            self._attr_volume_muted = muted.lower() in ("1", "true")
            updated = True
        if updated:
            self.update_state()

    # grouping -----------------------------------------------------------------

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS: translate MA group changes into Raumfeld zone changes."""
        with self.raumfeld.changing_group():
            # this player is the group leader and owns the zone: add/drop each member's room
            try:
                if player_ids_to_add:
                    add_rooms = [
                        room
                        for pid in player_ids_to_add
                        if (room := self._protocol_id_to_room(pid)) is not None
                    ]
                    await self._add_rooms_to_zone(add_rooms)
                    # the host pulls an added room into the running stream by itself, but
                    # not one that is in standby
                    if self._attr_playback_state == PlaybackState.PLAYING:
                        await self._wake_rooms(add_rooms)
                # only a room in this leader's zone is this leader's to take out
                zone = self._active_zone() or [self.room]
                if drop_rooms := [
                    room
                    for pid in player_ids_to_remove or []
                    if (room := self._protocol_id_to_room(pid)) is not None and room in zone
                ]:
                    await self._drop_rooms_from_zone(drop_rooms)
            except HOST_ERRORS as err:
                raise PlayerCommandFailed(
                    f"Failed to change Raumfeld group for {self.room}: {err!r}"
                ) from err

            # MA side: maintain the leader's member list (source of truth for MA).
            members = dict.fromkeys(self._attr_group_members)
            for pid in player_ids_to_add or []:
                members[pid] = None
            for pid in player_ids_to_remove or []:
                members.pop(pid, None)
            other_member_ids = [pid for pid in members if pid != self.protocol_id]
            self._attr_group_members = (
                [self.protocol_id, *other_member_ids] if other_member_ids else []
            )
            self.update_state()
        for pid in [*(player_ids_to_add or []), *(player_ids_to_remove or [])]:
            if (member := self.provider.get_protocol(pid)) is not None:
                member.update_state()
        if player_ids_to_add and self.plays_own_queue:
            # on its own, so waiting for the host to hook the rooms in holds up nothing
            self.mass.create_task(self._check_join(list(player_ids_to_add)))

    async def leave_group_if_dropped(self) -> bool | None:
        """
        Leave the group this room leads, if the host took the room out of the group's zone.

        Return whether this room's queue is being handed over to the rooms that play on, or
        ``None`` while it cannot be told yet whether this room was taken out.
        """
        if self._attr_playback_state != PlaybackState.PLAYING:
            return False
        if not (member_zones := self._zones_without_leader()):
            return False
        # The host shows this room taken out of the group's zone the same way as the other
        # rooms taken out of it: each part gets a zone of its own. The part that was taken
        # out stops, so only playback tells them apart.
        generation = self._playback_generation
        own_zone = self.raumfeld.get_zone_for_room(self.room)
        members_play = [await self._zone_plays_queue(zone) for zone in member_zones]
        # this room may play something else by now, which does not keep the queue here
        own_plays = False if own_zone is None else await self._zone_plays_queue(own_zone)
        if None in members_play or own_plays is None:
            return None
        # the reads took a while: act only on the playback and layout they were taken for
        if (
            not self._reading_is_current(generation)
            or self.raumfeld.group_change_settling
            or self._zones_without_leader() != member_zones
            or self.raumfeld.get_zone_for_room(self.room) != own_zone
        ):
            return None
        playing_on = [zone for zone, plays in zip(member_zones, members_play, strict=True) if plays]
        if own_plays or len(playing_on) != 1:
            return False
        self.logger.debug("%s was taken out of the zone its group plays in", self.room)
        # the queue goes to the rooms that play on, not to ones that left the zone before
        self.set_group_members(
            [
                self.protocol_id,
                *(
                    pid
                    for pid in self._attr_group_members[1:]
                    if self._protocol_id_to_room(pid) in playing_on[0]
                ),
            ]
        )
        return self._leave_group()

    @property
    def playback_generation(self) -> int:
        """Return a count that moves on with every playback command on this room."""
        return self._playback_generation

    def playback_unchanged_since(self, generation: int) -> bool:
        """
        Return whether no playback command ran, or runs, since a generation was read.

        :param generation: The value ``playback_generation`` had then.
        """
        return self._reading_is_current(generation)

    def drop_next_item(self) -> None:
        """Drop this room's queued next item and its end watch, as a room joining a group."""
        if self._advance_armed or self._next_media is not None:
            self._clear_next()

    async def plays_queue_in(self, zone: list[str]) -> bool | None:
        """
        Return whether a zone plays this room's queue, or ``None`` while that cannot be told.

        :param zone: The rooms of the zone to read.
        """
        return await self._zone_plays_queue(zone)

    async def poll(self) -> None:
        """Poll the Raumfeld host for this room's current state."""
        if self._poll_guard().locked():
            # a poll an event asked for reads the state right now
            return
        async with self._poll_guard():
            await self._poll_state()

    def _line_in_sources(self) -> list[PlayerSource]:
        """Return the Line-In as a source, or nothing if the room has none."""
        if self._line_in is None:
            return []
        return [
            PlayerSource(
                id=SOURCE_LINE_IN,
                name="Line-in",
                passive=False,
                is_input=True,
                can_play_pause=False,
                can_next_previous=False,
                can_seek=False,
            )
        ]

    def _offer_sources(self, sources: list[PlayerSource]) -> None:
        """
        Offer the Line-In and station buttons given as this room's sources.

        :param sources: The Line-In (if any) and the station buttons.
        """
        self._static_sources = sources
        if sources:
            self._attr_supported_features.add(PlayerFeature.SELECT_SOURCE)
        else:
            self._attr_supported_features.discard(PlayerFeature.SELECT_SOURCE)
        # a button that is playing stays listed once, with the controls it plays with
        if (external := self._external_source) is None:
            self._attr_source_list = sources
        elif any(s.id == external.id for s in sources):
            self._attr_source_list = [external if s.id == external.id else s for s in sources]
        else:
            # its button is gone, so it can no longer be selected
            external = self._external_source = dataclasses.replace(external, passive=True)
            self._attr_source_list = [*sources, external]

    async def _poll_state(self) -> None:
        """Read this room's current state and apply it."""
        was_powered = self._attr_powered
        self._update_power()
        if (
            was_powered
            and self._attr_powered is False
            and self.leads_group
            and self._attr_playback_state == PlaybackState.PLAYING
        ):
            # Switched off outside MA (the Raumfeld app does that to a room it takes out of
            # a group) while leading a group that plays: the other rooms play on in the zone.
            # MA hands the queue to one of them once it sees the room off; leaving the zone
            # to them first saves taking each out of it and making them a new one.
            await self._leave_zone()
        if self._plays_spotify_connect() and self._leave_group():
            # the handover reads this room's queue as it is now; Spotify Connect is taken
            # over on the next poll
            self.update_state()
            return
        if self._held_for_watcher():
            # This room or the others were taken out of the group's zone. The zone watcher
            # tells which, and hands the queue over if it was this room; reading this room's
            # zone meanwhile would end the queue it plays.
            self.update_state()
            return
        # a grouped follower shares the zone's transport/position with its leader, so it
        # polls only its own (per-room) volume and mirrors the leader's state: without that a
        # stopped group would leave the follower reading as playing until it is ungrouped
        if self.synced_to and self.synced_to != self.protocol_id:
            generation = self._playback_generation
            await self._update_volume()
            if not self._reading_is_current(generation):
                self.update_state()
                return
            leader = self.provider.get_protocol(self.synced_to)
            self._attr_playback_state = leader.playback_state if leader else PlaybackState.IDLE
            # the leader has this room read after each read of the zone it made on an event
            evented = self._rendering_events and self._zone_events is not None
            if self._attr_playback_state == PlaybackState.PLAYING:
                self._attr_poll_interval = (
                    PLAYING_EVENTS_POLL_INTERVAL if evented else PLAYING_POLL_INTERVAL
                )
            else:
                self._attr_poll_interval = (
                    IDLE_EVENTS_POLL_INTERVAL if evented else IDLE_POLL_INTERVAL
                )
            self.update_state()
            return

        # A room that is playing nothing belongs to no zone, and transport/position can
        # only be read from a zone - asking anyway costs two round-trips per poll and
        # leaves the host resolving a missing zone. Read just the volume instead.
        if (zone := self._active_zone()) is None:
            # ... unless Spotify Connect plays on the room itself, outside any zone
            if self._plays_spotify_connect():
                await self._poll_room_playback()
                return
            await self._update_volume()
            self._clear_external()
            self._attr_playback_state = PlaybackState.IDLE
            # the host reports a new power state or Spotify session at once (state_event)
            self._attr_poll_interval = (
                IDLE_EVENTS_POLL_INTERVAL if self._rendering_events else IDLE_POLL_INTERVAL
            )
            self.update_state()
            return

        await self._poll_zone(zone)

    async def _poll_zone(self, zone: list[str]) -> None:
        """Read this room's volume and its zone's transport and position, and apply them."""
        # read volume (per room), transport and position (per zone) concurrently so a poll
        # cycle costs one round-trip of wall time instead of three, keeping state snappy.
        # State always comes from the zone: the room's own renderer reports no TrackURI and
        # a meaningless RelTime, so it can only be asked *whether* it plays, not what.
        generation = self._playback_generation
        _, transport, position = await asyncio.gather(
            self._update_volume(),
            self._read_transport(zone),
            self._read_position(zone),
        )
        if not self._reading_is_current(generation):
            # a play or stop command ran meanwhile; the next poll reads what it brought
            self.update_state()
            return
        if self._follows_or_held():
            # the room joined another room's group during the reads, or its group's zone
            # split: the readings are not this room's queue's to act on
            self.update_state()
            return
        if self._active_zone() != zone:
            # the room is in another zone by now, so the readings describe one it left
            self.update_state()
            return

        playing = False
        ended = False
        transitioning = False
        if transport is not None:
            raw_state = (transport.get("CurrentTransportState") or "").upper()
            transitioning = raw_state == "TRANSITIONING"
            # the zone passes through TRANSITIONING for about half a second when it starts
            # and when it stops (measured), so that says nothing about where it is heading
            if raw_state != "TRANSITIONING":
                self._attr_playback_state = _map_transport_state(raw_state)
            playing = self._attr_playback_state == PlaybackState.PLAYING
            ended = raw_state in ("STOPPED", "NO_MEDIA_PRESENT")

        # while switching items the zone briefly reports no item at all (measured), which
        # must not end the source that is playing and show MA's own queue in between
        if position is not None and not transitioning:
            await self._update_zone_source(position, zone, generation)
            if not self._reading_is_current(generation):
                # a play or stop command ran while the source was being read
                self.update_state()
                return
            self._apply_position(position, playing)
            if playing:
                self._near_end = _near_track_end(position)

        # With flow mode off each item is its own stream and nothing advances the queue on
        # the device. Queued on the player, start the next item here - from the end watch,
        # which catches the stop within a fraction of a second, or this poll as the
        # fallback. Track by track nothing is queued: the queue starts the next item once
        # the room reports the stop. (With flow mode on, MA advances the queue inside the
        # flow and none of this is armed.)
        if self._advance_armed:
            if playing:
                self._schedule_end_watch(position)
            if transport is not None:
                self._maybe_advance(playing, ended)

        # poll fast right after a play command so MA sees playback actually start, and in
        # the final seconds of a track played as its own stream, so its end is seen at once;
        # a relaxed rate while it plays on, the slow rate when idle
        recently_started = (time.time() - self._play_started_at) < STARTUP_POLL_WINDOW
        evented = (
            self._rendering_events
            and self._zone_events is not None
            and self._zone_events == self.raumfeld.zone_location(zone)
        )
        if recently_started or (self._advance_armed and playing and self._near_end):
            self._attr_poll_interval = FAST_POLL_INTERVAL
        elif playing:
            self._attr_poll_interval = (
                PLAYING_EVENTS_POLL_INTERVAL if evented else PLAYING_POLL_INTERVAL
            )
        else:
            self._attr_poll_interval = IDLE_EVENTS_POLL_INTERVAL if evented else IDLE_POLL_INTERVAL

        self.update_state()
        if playing:
            # after update_state, so the queue's position includes this reading; also
            # catches the first track, which plays before the zone is settled
            self._maybe_announce_flow_item()

    def _apply_position(self, pos: dict[str, str], playing: bool) -> None:
        """Report the device position to MA (in flow mode: the position within the flow)."""
        raw_elapsed = parse_duration(pos.get("RelTime"))
        if raw_elapsed is not None and not playing and self._external_source is not None:
            # a source paused from its own app: show where it stopped
            self._attr_elapsed_time = float(raw_elapsed)
            self._attr_elapsed_time_last_updated = time.time()
        if raw_elapsed is None or not playing:
            return
        # In flow mode the zone clock runs on across the whole queue (ICY changes only the
        # title, measured), which already is the cumulative stream-time MA maps back to the
        # queue item that is playing; a new play command restarts both sides together.
        elapsed = float(raw_elapsed)
        # The device reports whole seconds, so re-anchor MA's smooth clock only when it
        # really diverges (a seek, a stall) and otherwise let it extrapolate.
        now = time.time()
        if self._attr_elapsed_time is not None and self._attr_elapsed_time_last_updated is not None:
            expected = self._attr_elapsed_time + (now - self._attr_elapsed_time_last_updated)
            if abs(elapsed - expected) <= POSITION_DRIFT_THRESHOLD:
                return
        self._attr_elapsed_time = float(elapsed)
        self._attr_elapsed_time_last_updated = now

    def _update_power(self) -> None:
        """Follow the power state the host reports, once a power command has settled."""
        if time.time() - self._power_changed_at < POWER_SETTLE_TIME:
            return
        try:
            state = self.raumfeld.host.power_state(self.room)
        except HOST_ERRORS as err:
            self.logger.debug("Failed to read power state for %s: %r", self.room, err)
            return
        # a room without a power state (Gen 1 speakers with only a physical switch) cannot
        # be switched on or off remotely, so it gets no power control
        if not state:
            self._attr_supported_features.discard(PlayerFeature.POWER)
            return
        self._attr_supported_features.add(PlayerFeature.POWER)
        self._attr_powered = state != POWER_STATE_OFF

    async def _update_volume(self) -> None:
        """Read this room's volume and mute state, keeping the last value of one not read."""
        if self._rendering_events:
            # they come in as events, see apply_rendering_event
            return
        volume, muted = await asyncio.gather(self._read_volume(), self._read_mute())
        if volume is not None:
            self._attr_volume_level = volume
        if muted is not None:
            self._attr_volume_muted = muted

    def _plays_spotify_connect(self) -> bool:
        """Return whether Spotify Connect is playing on this room's own renderer."""
        # Spotify Connect takes the room out of every zone, so a room in a zone does not play
        # it, whatever the host still reports for the room's renderer
        if self._active_zone() is not None:
            return False
        try:
            return bool(self.raumfeld.host.plays_spotify_connect(self.room))
        except HOST_ERRORS:
            return False

    async def _poll_room_playback(self) -> None:
        """Read what the room's own renderer plays (Spotify Connect), outside any zone."""
        if self.player is not None and self.player.linked_foreign_protocol() is not None:
            # the host keeps a room flagged for Spotify Connect after its session ended, and
            # the renderer then reports the app cast to the speaker past the host
            self._clear_external()
            self._attr_playback_state = PlaybackState.IDLE
            await self._update_volume()
            self._update_poll_interval()
            self.update_state()
            return
        location = self.raumfeld.room_renderer_location(self.room)
        control_url = self.raumfeld.room_transport_url(self.room)
        if location is None or control_url is None:
            await self._update_volume()
            self.update_state()
            return
        generation = self._playback_generation
        _, state, position = await asyncio.gather(
            self._update_volume(),
            self._read_room_state(control_url),
            self._call_transport(location, "GetPositionInfo"),
        )
        if not self._reading_is_current(generation):
            # a play or stop command ran meanwhile; the next poll reads what it brought
            self.update_state()
            return
        if state:
            self._attr_playback_state = _map_transport_state(state.get("TransportState"))
        active = self._attr_playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        if state and active:
            meta = parse_didl_metadata(state.get("AVTransportURIMetaData"))
            self._set_external(
                meta,
                state.get("CurrentTransportActions"),
                parse_duration(state.get("CurrentTrackDuration")),
                via_room=True,
                play_mode=state.get("CurrentPlayMode"),
            )
        elif not active:
            self._clear_external()
        if position:
            self._apply_position(position, self._attr_playback_state == PlaybackState.PLAYING)
        self._update_poll_interval()
        self.update_state()

    async def _read_room_state(self, control_url: str) -> dict[str, str] | None:
        """Read the room renderer's transport state, or ``None`` if it could not be read."""
        try:
            return await query_last_change(self.mass.http_session, control_url) or None
        except HOST_ERRORS as err:
            self.logger.debug("Failed to read transport state of %s: %r", self.room, err)
            return None

    async def _update_zone_source(
        self, pos: dict[str, str], zone: list[str], generation: int
    ) -> None:
        """
        Follow what the zone plays when Music Assistant did not start it.

        :param pos: The zone's position info.
        :param zone: The rooms of the zone.
        :param generation: The playback generation the position was read in.
        """
        device_uri = pos.get("TrackURI", "") or ""
        active = self._attr_playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        if self._line_in is not None and device_uri == self._line_in[0]:
            # this room's Line-In, a source of its own, also when the Raumfeld app started it
            self._drop_flow()
            self._clear_external()
            if active:
                self._attr_active_source = SOURCE_LINE_IN
                self.set_current_media(uri=device_uri, clear_all=True, title="Line-in")
            return
        if not device_uri or device_uri.startswith(self.mass.streams.base_url):
            # nothing loaded, or our own stream (owned by MA's queue controller, which holds
            # the queue_item_id progress tracking needs)
            self._clear_external()
            return
        # also while stopped: the zone keeps the item loaded and can start it again
        actions = await self._read_zone_actions(zone)
        play_mode = await self._read_zone_play_mode(zone) if actions else None
        # the track metadata names the playing track, not the album or playlist a button
        # started, so those are recognised by what the zone has loaded
        loaded_container = (
            await self._read_loaded_container(zone)
            if any(container for _, container in self._library_sources.values())
            else None
        )
        if not self._reading_is_current(generation):
            # a play or stop command ran while reading, which this reading predates
            return
        self._set_external(
            parse_didl_metadata(pos.get("TrackMetaData")),
            actions,
            parse_duration(pos.get("TrackDuration")),
            via_room=False,
            loaded_container=loaded_container,
            play_mode=play_mode,
        )
        source = self._external_source
        if (
            source
            and source.can_play_pause
            and self._attr_playback_state == PlaybackState.IDLE
            and not self._announcing()
        ):
            # MA only offers to resume a source that is paused
            self._attr_playback_state = PlaybackState.PAUSED

    async def _read_loaded_container(self, zone: list[str]) -> str | None:
        """Return the library container the zone has loaded, or ``None``."""
        if (location := self.raumfeld.zone_location(zone)) is None:
            return None
        response = await self._call_transport(location, "GetMediaInfo")
        return container_object_id((response or {}).get("CurrentURI"))

    async def _read_zone_actions(self, zone: list[str]) -> str | None:
        """Read the transport actions the zone allows right now, or ``None``."""
        if (location := self.raumfeld.zone_location(zone)) is None:
            return None
        response = await self._call_transport(location, "GetCurrentTransportActions")
        actions: str | None = (response or {}).get("Actions")
        return actions

    async def _read_zone_play_mode(self, zone: list[str]) -> str | None:
        """Read the zone's play mode (shuffle and repeat), or ``None``."""
        if (location := self.raumfeld.zone_location(zone)) is None:
            return None
        response = await self._call_transport(location, "GetTransportSettings")
        return (response or {}).get("PlayMode")

    async def _call_transport(self, location: str, action_name: str) -> dict[str, str] | None:
        """
        Read from a renderer's AVTransport service, returning ``None`` if that failed.

        :param location: The device description URL of the renderer to call.
        :param action_name: The AVTransport action to call.
        """
        try:
            return await self._transport_action(location, action_name)
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("%s failed on %s: %r", action_name, location, err)
            return None

    async def _transport_action(
        self, location: str, action_name: str, **arguments: str
    ) -> dict[str, str]:
        """
        Call an AVTransport action on a renderer and return its response.

        :param location: The device description URL of the renderer to call.
        :param action_name: The AVTransport action to call.
        :param arguments: The action's arguments, besides the instance id.
        """
        response = await self._call_action(location, SERVICE_AV_TRANSPORT, action_name, **arguments)
        return cast("dict[str, str]", response)

    async def _call_action(
        self, location: str, service: str, action_name: str, **arguments: Any
    ) -> dict[str, Any]:
        """
        Call an action of a renderer's service and return its response.

        :param location: The device description URL of the renderer to call.
        :param service: The service type that has the action.
        :param action_name: The action to call.
        :param arguments: The action's arguments, besides the instance id.
        """
        # Building the action reads the device description and every service description,
        # several requests each time, so it is kept: a station switch or a poll's volume
        # read then costs one request per action. A renderer that reconnects comes back on
        # another port, so another URL.
        key = (location, service, action_name)
        if (action := self._upnp_actions.get(key)) is None:
            action = await get_action(self.mass.http_session, location, service, action_name)
            # a reconnected renderer or a new zone leaves its old URL behind, never called again
            in_use = self._renderer_locations() | {location}
            self._upnp_actions = {
                cached: kept for cached, kept in self._upnp_actions.items() if cached[0] in in_use
            }
            self._upnp_actions[key] = action
        try:
            response = await action.async_call(InstanceID=0, **arguments)
        except UpnpActionError:
            raise  # the renderer answered, so the action still fits it
        except (*HOST_ERRORS, UpnpError):
            self._upnp_actions.pop(key, None)
            raise
        return cast("dict[str, Any]", response)

    def _renderer_locations(self) -> set[str]:
        """Return the device description URLs of the room's renderer and of its zone."""
        locations = {self.raumfeld.room_renderer_location(self.room)}
        if (zone := self.raumfeld.get_zone_for_room(self.room)) is not None:
            locations.add(self.raumfeld.zone_location(zone))
        return {location for location in locations if location}

    def _set_external(
        self,
        meta: dict[str, str | None],
        actions: str | None,
        duration: int | None,
        via_room: bool,
        loaded_container: str | None = None,
        play_mode: str | None = None,
    ) -> None:
        """
        Report an external source as active, with the controls the host allows for it.

        :param meta: The parsed DIDL metadata of the playing item.
        :param actions: The comma separated transport actions the host allows, if known.
        :param duration: The duration of the playing item in seconds, if it has one.
        :param via_room: Whether the room's own renderer plays it rather than its zone.
        :param loaded_container: The library album or playlist the zone has loaded, if any.
        :param play_mode: The renderer's play mode (shuffle and repeat), if known.
        """
        if self._advance_armed or self._next_media is not None:
            # a queue item MA handed over must not start when this source's track ends
            self._clear_next()
        self._drop_flow()
        allowed = {action.strip() for action in (actions or "").split(",")}
        source_id, name = external_source(meta["section"])
        passive = True
        # a station button, pressed here or on the speaker, plays its own library item:
        # report that button rather than the service behind it
        buttons = [
            library_id
            for library_id, (object_id, container) in self._library_sources.items()
            if object_id == (loaded_container if container else meta["item_id"])
        ]
        if buttons:
            # buttons can share an item; the one chosen last stays the one shown
            source_id = (
                self._attr_active_source if self._attr_active_source in buttons else buttons[0]
            )
            name = next(s.name for s in self._static_sources if s.id == source_id)
            passive = False
        source = PlayerSource(
            id=source_id,
            name=name,
            passive=passive,
            can_play_pause=bool(allowed & {"Pause", "Play"}),
            # one capability covers both commands, so the host has to allow both
            can_next_previous={"Next", "Previous"} <= allowed,
            can_seek="Seek" in allowed,
            can_shuffle="Shuffle" in allowed,
            can_repeat=bool(allowed & {"Repeat", "RepeatTrack"}),
        )
        if source.can_shuffle or source.can_repeat:
            source.shuffle_enabled, source.repeat_mode = parse_play_mode(play_mode)
        self._external_actions = allowed
        self._external_source = source
        self._external_via_room = via_room
        self._attr_active_source = source.id
        others = [s for s in self._static_sources if s.id != source.id]
        self._attr_source_list = (
            [*others, source]
            if passive
            else [source if s.id == source.id else s for s in self._static_sources]
        )
        self._attr_supported_features -= EXTERNAL_SOURCE_FEATURES
        if source.can_play_pause:
            self._attr_supported_features.add(PlayerFeature.PAUSE)
        if source.can_next_previous:
            self._attr_supported_features.add(PlayerFeature.NEXT_PREVIOUS)
        if source.can_seek:
            self._attr_supported_features.add(PlayerFeature.SEEK)
        # the uri names the item, never the address the host streams it from
        self.set_current_media(
            uri=f"{EXTERNAL_URI_SCHEME}{meta['item_id'] or source.id}",
            clear_all=True,
            title=meta["title"],
            artist=meta["artist"],
            album=meta["album"],
            image_url=meta["image_url"],
            duration=duration or None,
        )

    def _announcing(self) -> bool:
        """Return whether Music Assistant is playing an announcement on this player."""
        return self.player is not None and bool(
            self.player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        )

    def _reading_is_current(self, generation: int) -> bool:
        """
        Return whether a poll's readings still describe what plays.

        :param generation: The playback generation the poll started its reads in.
        """
        return generation == self._playback_generation and not self._playback_changes

    def _presented_external(self) -> PlayerSource | None:
        """Return the external source, unless Music Assistant no longer presents it."""
        source = self._external_source
        if source is None or self._attr_active_source != source.id:
            return None
        return source

    def _drop_ended_external(self) -> None:
        """Forget an external source Music Assistant gave up on (its idle timeout)."""
        # the core then clears the active source, but not what this player keeps about it,
        # which would otherwise still route play/stop to the renderer
        if self._external_source is not None and self._presented_external() is None:
            self._clear_external()

    def _leave_group(self) -> bool:
        """
        Leave the sync group, after the host took this room out of its zone.

        Return whether this room's queue is being handed over to the rooms that play on.
        """
        # Spotify Connect does that, and the room then no longer shares the group's session,
        # whether it followed or led it
        if not self.synced_to or self.synced_to == self.protocol_id:
            if not self._attr_group_members:
                return False
            if time.time() < self._handover_until:
                return True
            player = self.player
            queue = self.mass.players.get_active_queue(player) if player is not None else None
            # a paused queue is handed over too, as MA does when a leader leaves its group:
            # the rooms that remain keep it, with its position, to resume later
            if (
                player is not None
                and queue is not None
                and queue.queue_id == self.mass.player_queues.queue_id_for(player.player_id)
                and queue.state != PlaybackState.IDLE
            ):
                # The other rooms play on in a zone of their own, from this room's queue.
                # Hand that queue to one of them the way MA does when a leader leaves its
                # group, so they show and control what they play.
                self._handover_until = time.time() + QUEUE_HANDOVER_TIMEOUT
                self._clear_next()
                self.mass.create_task(self.mass.players.cmd_ungroup(player.player_id))
                return True
            remaining = [pid for pid in self._attr_group_members if pid != self.protocol_id]
            self.set_group_members([])
            # the other rooms keep sharing a zone on the host, so they stay a group here,
            # led by one of them
            if len(remaining) > 1:
                new_leader = self.provider.get_protocol(remaining[0])
                if isinstance(new_leader, RaumfeldPlayer):
                    new_leader.set_group_members(remaining)
            return False
        leader = self.provider.get_protocol(self.synced_to)
        if isinstance(leader, RaumfeldPlayer):
            remaining = [pid for pid in leader.group_members if pid != self.protocol_id]
            leader.set_group_members(remaining if len(remaining) > 1 else [])
        return False

    def _configured_sample_rates(self) -> list[tuple[int, int]]:
        """Return the (sample_rate, bit_depth) pairs this room's own setting allows."""
        rates: list[tuple[int, int]] = []
        for value in cast("list[str]", self.config.get_value(CONF_SAMPLE_RATES) or []):
            sample_rate, _, bit_depth = value.partition(MULTI_VALUE_SPLITTER)
            if sample_rate.isdigit() and bit_depth.isdigit():
                rates.append((int(sample_rate), int(bit_depth)))
        return rates or [(44100, 16)]

    async def _check_join(self, joined: list[str]) -> None:
        """
        Restart the stream for rooms that joined, once they play, if it has to or is asked to.

        A room that cannot hook into the running stream gets the restart in any case.

        :param joined: The protocol ids of the rooms that joined.
        """
        if self._stream_rates is None:
            return
        # the stream the rooms joined; a restart or seek meanwhile replaces it
        generation = self._playback_generation
        # counted per check, not per room: a room can leave and join again while an earlier
        # check still waits for it
        self._joins_settling += 1
        try:
            # a restart while the host still hooks the rooms in drops them for a while
            stuck = await self._wait_for_rooms_playing(joined)
        finally:
            self._joins_settling -= 1
        self._rooms_to_restart_for += tuple((pid, generation) for pid in joined)
        self._rooms_stuck += tuple((pid, generation) for pid in joined if pid in stuck)
        if self._joins_settling:
            # rooms of another join are still being hooked in; that join's check restarts
            # once they play, for these rooms as well
            return
        rooms_joined, self._rooms_to_restart_for = self._rooms_to_restart_for, ()
        rooms_stuck, self._rooms_stuck = self._rooms_stuck, ()
        await self._restart_for_group_rates(
            joined=_newest_generations(rooms_joined), stuck=_newest_generations(rooms_stuck)
        )

    async def _wait_for_rooms_playing(self, protocol_ids: list[str]) -> set[str]:
        """
        Wait until the given rooms' own renderers play, for at most JOIN_SETTLE_TIME.

        The wait ends early when a room shows it cannot hook into the running stream.
        Return the protocol ids of the rooms that showed that or did not play in time.

        :param protocol_ids: The protocol ids of the rooms to wait for.
        """
        rooms_by_url = {
            url: pid
            for pid in protocol_ids
            if isinstance(room := self.provider.get_protocol(pid), RaumfeldPlayer)
            and (url := self.raumfeld.room_transport_url(room.room)) is not None
        }
        waiting = set(rooms_by_url)
        stuck: set[str] = set()
        if not waiting:
            return stuck
        try:
            # one budget for all of it, so slow reads cannot stretch it
            async with asyncio.timeout(JOIN_SETTLE_TIME):
                while waiting:
                    await asyncio.sleep(JOIN_SETTLE_INTERVAL)
                    for url in list(waiting):
                        state = await self._read_room_state(url) or {}
                        transport_state = (state.get("TransportState") or "").upper()
                        # only PLAYING itself: a room still TRANSITIONING is being hooked in
                        if transport_state == "PLAYING":
                            waiting.discard(url)
                            continue
                        # A room that cannot keep up with the running stream drops it and
                        # tries again, over and over, and never plays (seen on 1st generation
                        # speakers at 96 kHz). Only a restart gets it in, so waiting longer
                        # only prolongs the gap. An idle room reports NO_MEDIA_PRESENT too,
                        # but with status OK.
                        transport_status = (state.get("TransportStatus") or "").lower()
                        if transport_state == "NO_MEDIA_PRESENT" and "underrun" in transport_status:
                            self.logger.debug(
                                "A room that joined %s cannot hook into its stream (%s)",
                                self.room,
                                state.get("TransportStatus"),
                            )
                            # the other rooms that joined may still be hooking in
                            waiting.discard(url)
                            stuck.add(rooms_by_url[url])
        except TimeoutError:
            # A room that cannot keep up keeps trying, and between its tries it reports
            # TRANSITIONING for seconds (measured on a 2nd generation Stereo M at 192 kHz:
            # first underrun 5.7 s after the join), while a room that hooks in plays within
            # a few seconds. A room still not playing now is taken as one that cannot.
            self.logger.debug("Rooms that joined %s did not report playing in time", self.room)
            stuck.update(rooms_by_url[url] for url in waiting)
        return stuck

    async def _restart_for_group_rates(
        self, joined: dict[str, int] | None = None, stuck: dict[str, int] | None = None
    ) -> None:
        """
        Restart this room's queue where it is, if a room that joined cannot play its stream.

        :param joined: The protocol ids of the rooms that joined, with the playback generation
            of the stream each one joined, if known.
        :param stuck: The rooms among ``joined`` that could not hook into that stream.
        """
        # the host pulls a joining room into the running stream as it is; a room that
        # cannot play its format drops out after a moment (measured). The stream can be at
        # any format the group offered when it started, so a group that no longer offers
        # one of those starts it again, at a format every room plays.
        # A check started by a join in the Raumfeld app runs on its own, so it waits for a
        # play, seek or stop in progress and looks at the playback that leaves.
        # a Sync Group this room renders for owns the queue, so its lock goes first
        if (player := self.player) is None:
            return
        try:
            async with self.mass.players.get_group_and_player_lock(player.player_id):
                if joined is not None and self._joins_settling:
                    # a room joined while this waited for the lock and is still being hooked
                    # in; that join's check restarts once it plays, for these rooms as well
                    self._rooms_to_restart_for += tuple(joined.items())
                    self._rooms_stuck += tuple((stuck or {}).items())
                    return
                if not (self.leads_group and self.plays_own_queue):
                    return
                if self._stream_rates is None:
                    return
                rates_fit = set(self._stream_rates) <= set(self.get_supported_sample_rates())
                # a room that joins hooks in a little behind the others; a restart aligns them.
                # Without that setting only a room that could not hook in at all needs one.
                restarts_on_join = self._group_restarts_on_join()
                if rates_fit and not restarts_on_join and not stuck:
                    return
                if rates_fit and joined is not None:
                    # only a room still in the group that joined the stream playing now lags:
                    # one that joined a stream started again since (another join's restart,
                    # a seek) joined that one with all the others at once
                    lagging = [
                        pid
                        for pid, generation in (joined if restarts_on_join else stuck or {}).items()
                        if generation == self._playback_generation
                        and pid in self._attr_group_members
                    ]
                    if not lagging:
                        return
                # the queue that plays here: the room's own, or that of a Sync Group it renders
                queue = self.mass.players.get_active_queue(player)
                if queue is None or queue.current_item is None:
                    return
                self.logger.debug(
                    "A room joined %s%s; restarting",
                    self.room,
                    "" if rates_fit else ", and may not play the format of its stream",
                )
                try:
                    # a restart is no command that starts a Sync Group it renders, nor one that
                    # takes another player's stream
                    with self.mass.players.without_member_power_on():
                        if queue.current_item.duration:
                            await self.mass.player_queues.seek(
                                queue.queue_id, int(queue.corrected_elapsed_time)
                            )
                        else:
                            # a live stream (radio) has no position to seek to, so it starts
                            # again live
                            await self.mass.player_queues.resume(queue.queue_id, fade_in=False)
                except MusicAssistantError as err:
                    self.logger.debug(
                        "Failed to restart %s at a format its group plays: %r", self.room, err
                    )
        except ResourceBusyError:
            # another playback action held the player all that time; it decides what plays
            self.logger.debug("Gave up checking %s after a join: the player stays busy", self.room)

    def _group_restarts_on_join(self) -> bool:
        """Return whether a room of this group asks for a restart when a room joins."""
        # set on the room that lags (it is that room's speaker the user hears behind) or on
        # the leader, whose stream is the one that restarts
        for pid in self._attr_group_members or [self.protocol_id]:
            room = self if pid == self.protocol_id else self.provider.get_protocol(pid)
            if (
                isinstance(room, RaumfeldPlayer)
                and room.config.get_value(CONF_RESTART_ON_JOIN, False) is True
            ):
                return True
        return False

    def _zones_without_leader(self) -> list[list[str]]:
        """Return the zones this leading room's members are in, other than its own."""
        if not self.leads_group:
            return []
        own_zone = self.raumfeld.get_zone_for_room(self.room) or [self.room]
        zones: list[list[str]] = []
        for pid in self._attr_group_members[1:]:
            # a member still in this room's zone does not tell where the queue plays on: a
            # group can split with some members staying, and the others playing on
            if (room := self._protocol_id_to_room(pid)) is None or room in own_zone:
                continue
            if (zone := self.raumfeld.get_zone_for_room(room)) is not None and zone not in zones:
                zones.append(zone)
        return zones

    async def _leave_zone(self) -> None:
        """Take this room out of its zone on the host, leaving the other rooms in it."""
        try:
            await self.raumfeld.drop_room(self.room)
        except HOST_ERRORS as err:
            self.logger.debug("Failed to take %s out of its zone: %r", self.room, err)
            return
        # MA's handover acts on the rooms' zones right after this, so wait (bounded) until
        # the host's zone list shows the room out
        started = time.time()
        while (zone := self.raumfeld.get_zone_for_room(self.room)) and len(zone) > 1:
            if time.time() - started >= ZONE_WAIT_TIMEOUT:
                self.logger.debug("%s still listed in zone %s", self.room, zone)
                return
            await asyncio.sleep(ZONE_WAIT_INTERVAL)
        self.logger.debug("%s left its zone after %.1fs", self.room, time.time() - started)

    def _follows_or_held(self) -> bool:
        """
        Return whether this room's own next item must not start now.

        A room that joined another room's group follows that room's queue, so the next item
        of its own queue is dropped; a leader whose group left its zone waits for the zone
        watcher.
        """
        if self.synced_to and self.synced_to != self.protocol_id:
            self._clear_next()
            return True
        return self._held_for_watcher()

    def _held_for_watcher(self) -> bool:
        """Return whether this playing leader's group left its zone, for the watcher to sort out."""
        return self._attr_playback_state == PlaybackState.PLAYING and bool(
            self._zones_without_leader()
        )

    async def _zone_plays_queue(self, zone: list[str]) -> bool | None:
        """Return whether the zone plays this room's queue, or ``None`` while that cannot be told."""
        if not (plays := await self._zone_plays(zone)):
            return plays
        if (position := await self._read_position(zone)) is None:
            return None
        # a queue's stream is served at <base url>/flow|single/<session>/<queue id>/...
        base_url = self.mass.streams.base_url
        uri = position.get("TrackURI") or ""
        parts = uri.removeprefix(f"{base_url}/").split("/") if uri.startswith(base_url) else []
        return len(parts) > 2 and parts[0] in ("flow", "single") and parts[2] == self._queue_id

    async def _zone_plays(self, zone: list[str]) -> bool | None:
        """Return whether the zone is playing, or ``None`` while that cannot be told."""
        if (transport := await self._read_transport(zone)) is None:
            return None
        state = (transport.get("CurrentTransportState") or "").upper()
        # it passes through TRANSITIONING on a start as well as on a stop (see _poll_zone)
        return None if state == "TRANSITIONING" else state == "PLAYING"

    def _clear_external(self) -> None:
        """Drop the external source, and the controls that only applied to it."""
        if self._external_source is None:
            return
        media = self._attr_current_media
        if media is not None and media.uri.startswith(EXTERNAL_URI_SCHEME):
            # it names an item the host had loaded, which MA cannot play itself
            self._attr_current_media = None
        if self._attr_active_source == self._external_source.id:
            self._attr_active_source = None
        self._external_source = None
        self._external_actions = frozenset()
        self._external_via_room = False
        self._attr_source_list = list(self._static_sources)
        self._attr_supported_features -= EXTERNAL_SOURCE_FEATURES

    async def _play_library_item(self, source_id: str, object_id: str, container: bool) -> None:
        """
        Have the room's zone play an item of the host's own library.

        :param source_id: The source the item is offered as.
        :param object_id: The library object (a station button's item).
        :param container: Whether the object is a container (an album, a playlist).
        """
        self._mark_play_started()
        self._clear_next()
        if (media_server_udn := self.raumfeld.host.media_server_udn) is None:
            raise PlayerCommandFailed(
                f"Failed to start {object_id} on {self.room}: the host lists no media server"
            )
        uri = library_uri(media_server_udn, object_id, container)
        try:
            # the host wants the item's own description along with the reference
            metadata = await self.raumfeld.browse_library(object_id, children=False)
            if not metadata:
                raise PlayerCommandFailed(f"{object_id} is not available on the Raumfeld host")
            zone = await self._ensure_playable_zone()
            await self._wake_rooms(zone)
            await self._stop_before_switching(zone)
            await self._zone_command(
                zone, "SetAVTransportURI", CurrentURI=uri, CurrentURIMetaData=metadata
            )
            await self._zone_command(zone, "Play", Speed="1")
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(
                f"Failed to start {object_id} on {self.room}: {err!r}"
            ) from err
        # show the chosen button right away; the next polls report it with what it plays
        name = next((x.name for x in self._static_sources if x.id == source_id), source_id)
        self._attr_active_source = source_id
        self.set_current_media(
            uri=f"{EXTERNAL_URI_SCHEME}{object_id}", clear_all=True, title=name.partition(": ")[2]
        )
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def _zone_command(self, zone: list[str], action_name: str, **arguments: str) -> None:
        """Send a transport command to the zone's renderer, raising when it is not carried out."""
        if (location := self.raumfeld.zone_location(zone)) is None:
            raise PlayerCommandFailed(
                f"{action_name} failed on {self.room}: the host has not published its zone"
            )
        try:
            await self._transport_action(location, action_name, **arguments)
        except UpnpActionError as err:
            if action_name == "Stop" and err.error_code == TRANSITION_NOT_AVAILABLE:
                return  # already stopped
            raise PlayerCommandFailed(f"{action_name} failed on {self.room}: {err!r}") from err
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(f"{action_name} failed on {self.room}: {err!r}") from err

    def _is_queue_flow(self, url: str) -> bool:
        """Return whether the url is this room's queue played as one continuous flow stream."""
        base_url = self.mass.streams.base_url
        parts = url.removeprefix(f"{base_url}/").split("/") if url.startswith(base_url) else []
        return len(parts) > 2 and parts[0] == "flow" and parts[2] == self._queue_id

    def _maybe_announce_flow_item(self) -> None:
        """Announce the flow stream's current track to the zone, if it has not been yet."""
        if (
            self._flow_url is None
            or not self._queue_is_source()
            or self._attr_playback_state != PlaybackState.PLAYING
            # the zone is still starting the stream it was just given
            or time.time() - self._play_started_at < FLOW_ANNOUNCE_SETTLE_TIME
        ):
            return
        if (queue_id := self._queue_id) is None or (
            queue := self.mass.player_queues.get(queue_id)
        ) is None:
            return
        current = queue.current_item
        # The queue moves on only after the timer announced the next track. It catches up
        # within a poll or two; a queue still on the ended track after that really plays it
        # (a repeat the timer could not know of), so it is announced again.
        lagging = (
            current is not None
            and current.queue_item_id == self._passed_item_id
            and time.time() - self._announced_at < FLOW_QUEUE_LAG
        )
        if current is not None and not lagging:
            self._passed_item_id = None
            self._start_flow_announcement(current.queue_item_id)
        self._schedule_next_announcement(queue)

    def _drop_flow(self) -> None:
        """Stop announcing the queue's flow, once another source took over from it."""
        if self._flow_url is None:
            return
        self._flow_url = None
        self.mass.cancel_timer(self._announce_timer_id)
        self.mass.cancel_task(self._announce_task_id)

    @property
    def _announce_timer_id(self) -> str:
        """Return the id of the timer that announces the flow stream's next track."""
        return f"raumfeld_announce_next_{self.protocol_id}"

    @property
    def _announce_task_id(self) -> str:
        """Return the id of the task that sends an announcement to the zone."""
        return f"raumfeld_announce_{self.protocol_id}"

    def _schedule_next_announcement(self, queue: PlayerQueue) -> None:
        """
        Announce the flow stream's next track at the moment the zone reaches it.

        :param queue: The room's queue, playing as a flow stream.
        """
        # MA moves the queue on only when a poll reports the zone past the boundary, up to
        # a poll interval late; the time left of the current track tells when it comes
        # a timer set from an earlier reading must not outlive it: the clock can move back
        self.mass.cancel_timer(self._announce_timer_id)
        current, upcoming = queue.current_item, queue.next_item
        if current is None or upcoming is None or not current.duration:
            return
        if queue.crossfade_enabled or queue.smart_fades_active:
            # a fade moves the boundary away from the end of the track; MA moving the
            # player's media on announces the next one instead
            return
        # the queue's position is in media time; at another playback speed (an audiobook)
        # the wall-clock time left differs
        speed = queue.playback_speed or 1.0
        remaining = (current.duration - queue.corrected_elapsed_time) / speed
        if 0 < remaining <= FLOW_ANNOUNCE_LOOKAHEAD:
            self.mass.call_later(
                remaining,
                self._announce_upcoming,
                upcoming.queue_item_id,
                current.queue_item_id,
                task_id=self._announce_timer_id,
            )

    def _announce_upcoming(self, queue_item_id: str, passed_item_id: str) -> None:
        """
        Announce the flow stream's next track, as the zone reaches it.

        :param queue_item_id: The queue item the zone reaches now.
        :param passed_item_id: The queue item that has just ended.
        """
        self._passed_item_id = passed_item_id
        # timed from the track that ended, so also the first track after a repeated queue
        self._start_flow_announcement(queue_item_id, forward_only=False)

    def _start_flow_announcement(self, queue_item_id: str, forward_only: bool = True) -> None:
        """
        Announce a track of the flow stream to the zone, unless it was already.

        :param queue_item_id: The queue item that plays now.
        :param forward_only: Whether an earlier track than the one just announced is refused.
        """
        if (
            self._flow_url is None
            or queue_item_id == self._announced_item_id
            # a station button or another source took over from the queue
            or (queue_id := self._queue_id) is None
            or self._attr_active_source != queue_id
            # a command that changes what plays is under way; the next reading tells
            or self._playback_changes
            # the room joined another room's zone, which announces its own queue
            or (self.synced_to is not None and self.synced_to != self.protocol_id)
            or self._attr_playback_state != PlaybackState.PLAYING
        ):
            return
        index = self.mass.player_queues.index_by_id(queue_id, queue_item_id)
        if (
            forward_only
            and index is not None
            and self._announced_index is not None
            and index == self._announced_index - 1
            and time.time() - self._announced_at < FLOW_ANNOUNCE_SETTLE_TIME
            and not self._wraps_repeated_queue(index)
        ):
            # Right after a track that ends at once (playback resumed close to its end) the
            # queue goes back and forth between it and the next for a moment; the flow only
            # goes back with a new play command, or wraps at the end of a repeated queue.
            return
        self._announced_item_id = queue_item_id
        self._announced_index = index
        self._announced_at = time.time()
        self.mass.create_task(
            self._announce_flow_item(self._flow_url, queue_item_id, self._playback_generation),
            task_id=self._announce_task_id,
            abort_existing=True,
        )

    def _wraps_repeated_queue(self, index: int) -> bool:
        """
        Return whether going to this index is the wrap of a repeated queue after its last track.

        :param index: The queue index that plays now.
        """
        queue_id = self._queue_id
        queue = self.mass.player_queues.get(queue_id) if queue_id is not None else None
        return (
            queue is not None
            and queue.repeat_mode == RepeatMode.ALL
            and index == 0
            and self._announced_index == queue.items - 1
        )

    async def _announce_flow_item(self, url: str, queue_item_id: str, generation: int) -> None:
        """
        Tell the zone which track of the flow stream plays now, without disturbing playback.

        :param url: The flow stream the zone plays.
        :param queue_item_id: The queue item that plays now.
        :param generation: The playback generation the announcement was started in.
        """
        # In flow mode the zone streams the whole queue as one item, so it - and with it the
        # Raumfeld app - knows only the description it got when the flow started; ICY brings
        # the title along but nothing else. BendAVTransportURI updates what the zone reports
        # without it fetching the uri (measured: the transport stays PLAYING, its clock runs
        # on and no request follows), so giving it the same flow url leaves the audio alone.
        if (zone := self._active_zone()) is None:
            return
        if (queue_id := self._queue_id) is None or (
            item := self.mass.player_queues.get_item(queue_id, queue_item_id)
        ) is None:
            return
        media = await self.mass.player_queues.player_media_from_queue_item(item)
        if not self._reading_is_current(generation) or url != self._flow_url:
            # a play or stop command replaced the flow meanwhile
            return
        if not await self._zone_plays_queue(zone):
            # Zones merged in the Raumfeld app: until the groups are followed, the active zone
            # can be one that plays another room's queue. Or it is paused, or can't be read.
            if self._announced_item_id == queue_item_id:
                # a later reading tries again: the zone may play the queue again by then
                self._announced_item_id = None
            return
        try:
            await self._zone_command(
                zone,
                "BendAVTransportURI",
                CurrentURI=url,
                CurrentURIMetaData=create_didl_metadata(
                    media, url, self.mass.streams.stream_url_serves_as_file(url)
                ),
            )
        except PlayerCommandFailed as err:
            self.logger.debug("Could not announce %s to %s: %s", media.title, self.room, err)
            return
        self.logger.debug("Announced %s to the zone of %s", media.title, self.room)

    async def _stop_before_switching(self, zone: list[str]) -> None:
        """Stop the zone before it is pointed at another stream, if that works."""
        # only for a clean switch: the new stream is set and started either way, and that
        # is what reports a failure
        try:
            await self._zone_command(zone, "Stop")
        except PlayerCommandFailed as err:
            self.logger.debug("Could not stop %s before switching streams: %s", self.room, err)

    async def _read_resume_context(
        self, zone: list[str]
    ) -> tuple[str, str, str, int, str | None] | None:
        """
        Read what the zone plays, to start it again later, or ``None``.

        :param zone: The rooms of the zone.
        """
        media = self._attr_current_media
        if media is None or (location := self.raumfeld.zone_location(zone)) is None:
            return None
        media_info = await self._call_transport(location, "GetMediaInfo") or {}
        position = await self._call_transport(location, "GetPositionInfo") or {}
        transport_uri = media_info.get("CurrentURI")
        if not isinstance(transport_uri, str) or not transport_uri:
            return None
        track = position.get("Track")
        rel_time = position.get("RelTime")
        return (
            media.uri,
            transport_uri,
            str(media_info.get("CurrentURIMetaData") or ""),
            int(track) if isinstance(track, (int, str)) and str(track).isdigit() else 1,
            # a live stream (radio) has no length and nothing to seek back to
            rel_time
            if isinstance(rel_time, str) and parse_duration(position.get("TrackDuration"))
            else None,
        )

    async def _restore_zone_source(self, context: tuple[str, str, str, int, str | None]) -> None:
        """
        Start a zone source again from what it played when it was stopped.

        :param context: The resume context read when the source was stopped.
        """
        _media_uri, transport_uri, metadata, track, rel_time = context
        self._resume_context = None
        self._mark_play_started()
        # a container (an album, a playlist) starts at the track it was on
        if transport_uri.startswith("dlna-playcontainer://"):
            if "fii=" in transport_uri:
                transport_uri = re.sub(r"fii=\d+", f"fii={track - 1}", transport_uri)
            else:
                transport_uri += f"&fii={track - 1}"
        try:
            zone = await self._ensure_playable_zone()
            await self._wake_rooms(zone)
            location = self.raumfeld.zone_location(zone)
            if location is None:
                raise PlayerCommandFailed(f"Failed to resume {self.room}: no zone renderer")
            await self._transport_action(
                location, "SetAVTransportURI", CurrentURI=transport_uri, CurrentURIMetaData=metadata
            )
            await self._transport_action(location, "Play", Speed="1")
            if rel_time:
                await self._transport_action(location, "Seek", Unit="ABS_TIME", Target=rel_time)
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(f"Failed to resume {self.room}: {err!r}") from err
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def _external_command(self, action_name: str, **arguments: str) -> None:
        """
        Send a transport command to whichever renderer plays the external source.

        :param action_name: The AVTransport action to call.
        :param arguments: The action's arguments, besides the instance id.
        """
        # Spotify Connect plays on the room's own renderer, everything else on its zone
        if self._external_via_room:
            location = self.raumfeld.room_renderer_location(self.room)
        elif (zone := self._active_zone()) is not None:
            location = self.raumfeld.zone_location(zone)
        else:
            location = None
        if location is None:
            raise PlayerCommandFailed(f"{action_name} failed on {self.room}: nothing is playing")
        try:
            await self._transport_action(location, action_name, **arguments)
        except (*HOST_ERRORS, UpnpError) as err:
            raise PlayerCommandFailed(f"{action_name} failed on {self.room}: {err!r}") from err
        # poll fast for a while so the new state and track show up promptly
        self._play_started_at = time.time()

    @_changes_playback
    async def _set_play_mode(self, shuffle: bool, repeat: RepeatMode) -> None:
        """
        Set the external source's play mode and show it right away.

        :param shuffle: Whether to play shuffled.
        :param repeat: The repeat mode.
        """
        if self._presented_external() is None:
            # Music Assistant's own playback took over while this waited for the lock
            raise PlayerCommandFailed(f"{self.room} no longer plays the source to change")
        await self._external_command("SetPlayMode", NewPlayMode=play_mode_for(shuffle, repeat))
        if (source := self._external_source) is not None:
            source.shuffle_enabled, source.repeat_mode = shuffle, repeat
        self.update_state()

    def _poll_guard(self) -> asyncio.Lock:
        """Return the lock a poll holds while it reads and applies the room's state."""
        if self._poll_lock is None:
            self._poll_lock = asyncio.Lock()
        return self._poll_lock

    @property
    def _event_poll_timer_id(self) -> str:
        """Return the id of the timer that reads the room after an event."""
        return f"raumfeld_event_poll_{self.protocol_id}"

    def _start_event_poll(self) -> None:
        """Read the room's state now, or again once a read that is running is done."""
        if self._event_poll_running:
            # that read may have been made before this change
            self._event_poll_again = True
            return
        self.mass.create_task(self._event_poll())

    async def _event_poll(self) -> None:
        """Read the room's state, as often as events came in meanwhile."""
        self._event_poll_running = True
        try:
            while True:
                self._event_poll_again = False
                if self._attr_available:
                    async with self._poll_guard():
                        await self._poll_state()
                    self._read_followers()
                if not self._event_poll_again:
                    return
        finally:
            self._event_poll_running = False

    def _read_followers(self) -> None:
        """Have the rooms that follow this one in its group take over what it just read."""
        if not self.leads_group:
            return
        for member_id in self._attr_group_members[1:]:
            member = self.provider.get_protocol(member_id)
            if isinstance(member, RaumfeldPlayer):
                member._start_event_poll()

    def _play_mode_guard(self) -> asyncio.Lock:
        """Return the lock a shuffle or repeat change holds while it combines the two."""
        if self._play_mode_lock is None:
            self._play_mode_lock = asyncio.Lock()
        return self._play_mode_lock

    def _external_repeat_mode(self) -> RepeatMode:
        """Return the external source's repeat mode, off when it is not known."""
        source = self._external_source
        if source is None or source.repeat_mode in (None, RepeatMode.UNKNOWN):
            return RepeatMode.OFF
        return source.repeat_mode

    def _update_poll_interval(self) -> None:
        """Poll at the playing rate while something plays, and slowly otherwise."""
        evented = self._room_transport_events and self._rendering_events
        if (time.time() - self._play_started_at) < STARTUP_POLL_WINDOW:
            self._attr_poll_interval = FAST_POLL_INTERVAL
        elif self._attr_playback_state == PlaybackState.PLAYING:
            self._attr_poll_interval = (
                PLAYING_EVENTS_POLL_INTERVAL if evented else PLAYING_POLL_INTERVAL
            )
        else:
            self._attr_poll_interval = IDLE_EVENTS_POLL_INTERVAL if evented else IDLE_POLL_INTERVAL

    async def _read_volume(self) -> int | None:
        """Read this room's volume (0-100), or ``None`` if it could not be read."""
        if (location := self.raumfeld.room_renderer_location(self.room)) is None:
            return None
        try:
            response = await self._call_action(
                location, SERVICE_RENDERING_CONTROL, "GetVolume", Channel="Master"
            )
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to read volume for %s: %r", self.room, err)
            return None
        volume = response.get("CurrentVolume")
        return int(volume) if volume is not None else None

    async def _read_mute(self) -> bool | None:
        """Read this room's mute state, or ``None`` if it could not be read."""
        if (location := self.raumfeld.room_renderer_location(self.room)) is None:
            return None
        try:
            response = await self._call_action(
                location, SERVICE_RENDERING_CONTROL, "GetMute", Channel="Master"
            )
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to read mute state for %s: %r", self.room, err)
            return None
        muted = response.get("CurrentMute")
        return bool(muted) if muted is not None else None

    async def _read_transport(self, zone: list[str]) -> dict[str, str] | None:
        """Read the zone's GetTransportInfo response, or ``None`` if it could not be read."""
        # an unanswered read has to stay distinguishable from a real one: as an empty dict
        # it would report a playing zone as idle for a poll
        if (location := self.raumfeld.zone_location(zone)) is None:
            return None
        return await self._call_transport(location, "GetTransportInfo")

    async def _read_position(self, zone: list[str]) -> dict[str, str] | None:
        """Read the zone's GetPositionInfo response, or ``None`` if it could not be read."""
        if (location := self.raumfeld.zone_location(zone)) is None:
            return None
        return await self._call_transport(location, "GetPositionInfo")

    def _maybe_advance(self, playing: bool, ended: bool) -> None:
        """Play the next queue item when the current track has actually finished."""
        # advance only on a real stop (STOPPED/NO_MEDIA, not a pause) near the track's end,
        # so pausing from the Raumfeld app or a mid-track buffer stall never skips.
        # _mark_play_started resets _prev_playing/_near_end, so the not-yet-playing startup
        # gap can't look like an ended track.
        if self._prev_playing and ended and self._near_end:
            if self._next_media is not None:
                self._advance_to_next()
            else:
                self._advance_armed = False
        self._prev_playing = playing

    def _advance_to_next(self) -> None:
        """Start the queued next item, from whichever path spotted the track ending."""
        next_media, self._next_media = self._next_media, None
        if next_media is None:
            return
        # Claim it before the play command is even created. The end watch and poll() both
        # reach this, and a poll landing in between would otherwise see a finished track
        # with nothing queued and disarm the advance the new track still needs.
        self._prev_playing = False
        self.mass.create_task(self._play_next(next_media))

    async def _play_next(self, media: PlayerMedia) -> None:
        """
        Start the queued next item under the playback lock, as Music Assistant's commands do.

        :param media: The next queue item.
        """
        # a group rate check waits for this play to finish, so it sees the stream it started
        generation = self._playback_generation
        if (player := self.player) is None:
            return
        try:
            async with self.mass.players.get_group_and_player_lock(player.player_id):
                if generation != self._playback_generation or not self._advance_armed:
                    # a play, seek or restart ran while this waited and replaced what ends
                    # here, or the room became a follower and its next item was dropped
                    return
                await self.play_media(media)
        except ResourceBusyError:
            # another playback action held the player all that time; it decides what plays
            self.logger.debug(
                "Gave up starting the next item on %s: the player stays busy", self.room
            )

    def _schedule_end_watch(self, pos: dict[str, str] | None) -> None:
        """Arrange to look for the end of the current track at the moment it is due."""
        if self._next_media is None:
            return
        raw_elapsed = parse_duration((pos or {}).get("RelTime"))
        duration = parse_duration((pos or {}).get("TrackDuration"))
        if raw_elapsed is None or not duration:
            return
        remaining = duration - (raw_elapsed + POSITION_REPORT_LAG)
        # Only arm it ahead of the end. Past that the watch is already running its bounded
        # round of checks, and re-arming it from here would reset that count on every poll
        # and leave a track that outlives its metadata duration being checked forever.
        if remaining <= 0:
            return
        # re-scheduled on every poll, so it follows the device's clock rather than drifting
        self.mass.call_later(remaining, self._watch_for_track_end, 0, task_id=self._advance_task_id)

    async def _watch_for_track_end(self, attempt: int) -> None:
        """Advance as soon as the device reports the track stopped, or give up trying."""
        if not self._advance_armed or self._next_media is None:
            return
        # a leader whose group left its zone is the zone watcher's to sort out (see poll)
        if self._follows_or_held() or (zone := self._active_zone()) is None:
            return
        info = await self._read_transport(zone)
        if self._follows_or_held():
            return
        if (info or {}).get("CurrentTransportState", "").upper() in ("STOPPED", "NO_MEDIA_PRESENT"):
            self._advance_to_next()
            return
        # still playing: the track runs longer than its metadata says, so keep looking for
        # a while and otherwise leave it to poll(), which catches the stop either way
        if attempt + 1 < ADVANCE_WATCH_ATTEMPTS:
            self.mass.call_later(
                ADVANCE_WATCH_INTERVAL,
                self._watch_for_track_end,
                attempt + 1,
                task_id=self._advance_task_id,
            )

    def _clear_next(self) -> None:
        """Disarm the auto-advance and drop the queued next item and its end watch."""
        self._advance_armed = False
        self._next_media = None
        self.mass.cancel_timer(self._advance_task_id)

    def _freeze_elapsed(self) -> None:
        """Advance the elapsed-time anchor to now so a pause keeps the shown position."""
        # only a playing position has moved on since its anchor; a paused one has not
        if (
            self._attr_playback_state == PlaybackState.PLAYING
            and self._attr_elapsed_time is not None
            and self._attr_elapsed_time_last_updated is not None
        ):
            now = time.time()
            self._attr_elapsed_time += now - self._attr_elapsed_time_last_updated
            self._attr_elapsed_time_last_updated = now

    def _mark_play_started(self) -> None:
        """Record a play/resume command and switch to fast polling."""
        self._play_started_at = time.time()
        self._attr_poll_interval = FAST_POLL_INTERVAL
        # a fresh play/resume: the not-yet-playing startup gap must not look like the
        # previous track ending, so restart end detection from "was not playing"
        self._prev_playing = False
        self._near_end = False
        # reset the position: on resume MA adds a seek offset, so a stale pre-pause
        # position here would be double-counted until the next poll re-anchors to the real
        # position
        self._attr_elapsed_time = 0.0
        self._attr_elapsed_time_last_updated = time.time()

    async def _wake_rooms(self, zone: list[str], strict: bool = False) -> None:
        """
        Bring the zone's rooms out of standby and wait until they report awake.

        :param zone: The rooms to wake.
        :param strict: Fail when a room does not wake up. Without it a failure is only
            logged, which suits playback: that goes on to address the zone either way.
        """
        host = self.raumfeld.host
        woke = False
        for room in zone:
            # rooms in MANUAL_STANDBY do not auto-power-on for playback (unlike
            # AUTOMATIC_STANDBY); leaving standby is a no-op for an already-awake room
            try:
                state = host.power_state(room)
                if state is None and strict:
                    # the host does not know the room (renamed, or gone), so there is
                    # nothing to confirm it against
                    raise PlayerCommandFailed(
                        f"Failed to wake {room}: the host reports no power state for it"
                    )
                if "STANDBY" in (state or ""):
                    await self.raumfeld.leave_standby(room)
                    woke = True
            except HOST_ERRORS as err:
                if strict:
                    raise PlayerCommandFailed(f"Failed to wake {room}: {err!r}") from err
                self.logger.debug("Failed to wake room %s: %r", room, err)
        if not woke:
            return
        # a renderer that just left standby drops the first play command while it powers
        # on, so wait (bounded) for the woken rooms to report awake before playing
        deadline = time.time() + WAKE_TIMEOUT
        while time.time() < deadline:
            try:
                states = [host.power_state(room) for room in zone]
                # a room the host stops reporting counts as awake only when lenient
                if all("STANDBY" not in state if state else not strict for state in states):
                    return
            except HOST_ERRORS as err:
                self.logger.debug("Failed to read power state while waking: %r", err)
            await asyncio.sleep(WAKE_POLL_INTERVAL)
        if strict:
            raise PlayerCommandFailed(f"{', '.join(zone)} did not leave standby")

    def _active_zone(self) -> list[str] | None:
        """Return this room's zone if the host can address it, else ``None``."""
        # get_zone_for_room only lists active zones; double-check the host can still
        # resolve it to a zone UDN, so callers never address an unknown zone
        zone = self.raumfeld.get_zone_for_room(self.room)
        if zone and self.raumfeld.host.zone_udn(zone) is not None:
            return zone
        return None

    async def _ensure_playable_zone(self) -> list[str]:
        """Return an addressable Raumfeld zone for this room, creating one if needed."""
        # a room that is idle/standby (e.g. just left a group) is in no zone, so create a
        # single-room one. During a group handover the room is still detaching, so retry
        # while the state settles.
        for _ in range(ZONE_CREATE_ATTEMPTS):
            if self._active_zone() is None:
                await self._create_zone([self.room])
            if (
                await self._wait_for_zone([self.room], addressable=True)
                and (zone := self._active_zone()) is not None
            ):
                return zone
        raise PlayerCommandFailed(
            f"The Raumfeld host has no zone for {self.room}; check that the room is online"
        )

    async def _add_rooms_to_zone(self, rooms: list[str]) -> None:
        """Add the given rooms to this leader's zone, waiting until they have joined."""
        wanted = [self.room, *rooms]
        # the host's add-room call does not wait, so during rapid regrouping (a room moving
        # straight from one group to another) it can race and leave the room unassigned;
        # verify the room really landed in the zone and retry while the state settles
        for _ in range(ZONE_CREATE_ATTEMPTS):
            if (zone := self._active_zone()) is None:
                # no zone yet: have the host make it with all rooms at once, rather than
                # one for this room alone that the others then have to be moved into
                await self._create_zone(wanted)
                continue
            missing = [room for room in rooms if room not in zone]
            if not missing:
                return
            for room in missing:
                await self.raumfeld.add_room_to_zone(room, zone)
            await self._wait_for_zone(wanted, addressable=False)
        zone = self._active_zone()
        if missing := [room for room in rooms if zone is None or room not in zone]:
            raise PlayerCommandFailed(
                f"The Raumfeld host did not add {', '.join(missing)} to the zone of {self.room}"
            )

    async def _drop_rooms_from_zone(self, rooms: list[str]) -> None:
        """Take the given rooms out of this leader's zone, waiting until the host lists them out."""
        for room in rooms:
            await self.raumfeld.drop_room(room)
        # the host's drop call does not wait either: a command right after it (the queue handed
        # to a room just taken out, say) would still find the old zone, and fail on it
        started = time.time()
        while (zone := self._active_zone()) is not None and (
            remaining := [room for room in rooms if room in zone]
        ):
            if time.time() - started >= ZONE_WAIT_TIMEOUT:
                raise PlayerCommandFailed(
                    f"The Raumfeld host did not take {', '.join(remaining)} out of the zone of "
                    f"{self.room}"
                )
            await asyncio.sleep(ZONE_WAIT_INTERVAL)

    async def _create_zone(self, rooms: list[str]) -> None:
        """
        Have the host put the rooms in a zone of their own, and wait until it lists it.

        :param rooms: The rooms of the new zone.
        """
        await self.raumfeld.create_zone(rooms)
        await self._wait_for_zone(rooms, addressable=False)

    async def _wait_for_zone(self, rooms: list[str], addressable: bool) -> bool:
        """
        Wait (bounded) until the host lists a zone holding the rooms.

        :param rooms: The rooms that have to be in this room's zone.
        :param addressable: Whether to wait for the zone's renderer to be published as
            well, which playback needs and a group change does not.
        """
        started = time.time()
        while True:
            zone = self._active_zone()
            if (
                zone is not None
                and all(room in zone for room in rooms)
                and (not addressable or self.raumfeld.zone_location(zone) is not None)
            ):
                self.logger.debug(
                    "Zone %s ready after %.1fs (addressable: %s)",
                    zone,
                    time.time() - started,
                    addressable,
                )
                return True
            if time.time() - started >= ZONE_WAIT_TIMEOUT:
                self.logger.debug("Zone for %s not ready after %.1fs", rooms, ZONE_WAIT_TIMEOUT)
                return False
            await asyncio.sleep(ZONE_WAIT_INTERVAL)

    def _protocol_id_to_room(self, protocol_id: str) -> str | None:
        """Resolve a protocol id of this provider back to its Raumfeld room name."""
        protocol = self.provider.get_protocol(protocol_id)
        return protocol.room if isinstance(protocol, RaumfeldPlayer) else None

    @property
    def _queue_id(self) -> str | None:
        """Return the id of the queue of the player this room is attached to."""
        return (
            self.mass.player_queues.queue_id_for(self.player.player_id)
            if self.player is not None
            else None
        )

    def _queue_is_source(self) -> bool:
        """Return whether the active source is the queue of this room's player."""
        return self._attr_active_source is not None and self._attr_active_source == self._queue_id
