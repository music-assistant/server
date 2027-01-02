"""
The live external AudioSources playing on the players, one session per player at most.

A session holds what the source is, who owns it and what it reports about itself, from
the moment the source is selected on a player until the player is done with it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
from uuid import uuid4

from music_assistant_models.enums import RepeatMode

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.audio_processing import ActiveSourceAudioDetails
    from music_assistant_models.enums import ContentType
    from music_assistant_models.media_items import AudioSource
    from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

    from music_assistant.mass import MusicAssistant


@dataclass
class AudioSourceSession:
    """
    A live external AudioSource playing on a player.

    Carries what the source is, who owns it, and what it reports about itself,
    so none of it has to be read out of a queue item.

    ``streamdetails`` and ``stream_session_id`` are independent of the session's
    own existence: a paused external source keeps the player while its stream is
    torn down, so neither is cleared by a stream ending. Both are None until the
    first stream request, which is what makes ``stream_session_id`` the record of
    whether this selection was ever streamed. The ``playback_session_id``
    identifies the current selection through pauses and stream reconnects, and is
    refreshed when the source is explicitly reselected.
    """

    player_id: str
    source: AudioSource
    provider_instance_id: str
    # identifies the current selection in its stream URLs
    playback_session_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=time.time)
    streamdetails: StreamDetails | None = None
    active_source_audio: ActiveSourceAudioDetails | None = None
    stream_metadata: StreamMetadata | None = None
    stream_metadata_last_updated: float | None = None
    # an adopted placeholder stays replaceable by a later one, a report does not
    stream_metadata_reported: bool = False
    # the ordering the source reports for its own session; None = it has not said
    shuffle_enabled: bool | None = None
    repeat_mode: RepeatMode | None = None
    # token of the stream request currently holding the source's claim
    stream_session_id: str | None = None
    # the source paused this selection; selecting it again is how it plays on
    paused: bool = False

    @property
    def source_id(self) -> str:
        """
        Return the AudioSource.item_id this session plays.

        Provider-scoped rather than unique: plugins reuse ids like "main" or a
        player id across instances. Use ``source_uri`` wherever the identifier
        has to be unique server-wide, such as a player's active source.
        """
        return self.source.item_id

    @property
    def source_uri(self) -> str | None:
        """Return the server-wide unique uri of the AudioSource this session plays."""
        return self.source.uri

    @property
    def active_source(self) -> str:
        """Return what the player publishes as its active source while this session runs."""
        return self.source_uri or self.player_id

    def attach_streamdetails(self, streamdetails: StreamDetails) -> None:
        """
        Record the stream details resolved for this session's source.

        Adopts the metadata they carry unless the source has reported something
        itself: while a source is still selected on a player, what it reported is
        what the session reports, however long ago it said it. Until it says
        anything, the placeholder a provider sets in ``get_stream_details``
        stands in — for vban_receiver that is the only metadata there is, and a
        later placeholder replaces an earlier one so it still follows a reconnect
        that changed what it describes.

        :param streamdetails: The stream details resolved for this source.
        """
        self.streamdetails = streamdetails
        if streamdetails.stream_metadata is not None and not self.stream_metadata_reported:
            self.stream_metadata = streamdetails.stream_metadata
            self.stream_metadata_last_updated = time.time()


class AudioSourceSessions:
    """
    The live AudioSource sessions on the players, reached as ``mass.players.audio_sources``.

    Handles:
    - Tracking which external AudioSource is playing on which player
    - Committing a source's move between players once its stream is claimed
    - Receiving the live metadata the owning plugin pushes about the source
    - Showing what audio analysis recognised in the source while the plugin reports nothing

    A provider reads the session of its source with ``get`` and reports to it with
    ``update_metadata``, ``update_codec``, ``update_options`` and ``refresh``. The other methods
    are for the players and streams controllers.
    """

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the audio source sessions.

        :param mass: The MusicAssistant instance.
        """
        self.mass = mass
        # Live external AudioSource playing on a player, keyed on player_id
        self._source_sessions: dict[str, AudioSourceSession] = {}

    def __iter__(self) -> Iterator[AudioSourceSession]:
        """Iterate over the live sessions, one for every player playing a source."""
        return iter(self._source_sessions.values())

    def get(self, player_id: str) -> AudioSourceSession | None:
        """
        Return the live AudioSource session on the given player, if any.

        :param player_id: The player to inspect.
        """
        return self._source_sessions.get(player_id)

    def claim(
        self,
        session: AudioSourceSession,
        playback_session_id: str,
        stream_session_id: str,
    ) -> bool:
        """
        Register a stream request as the one serving a live source session.

        Called once the owning plugin has accepted the stream request, which is
        where a source moving between players commits: whichever other player
        still held it is evicted on the selection's first stream request, so a
        takeover that never gets one leaves it untouched on the player that has
        it. Returns False when the session is no longer the live one on its
        player, in which case the caller must not serve it.

        :param session: The session the stream request resolved.
        :param playback_session_id: The playback session the request set out to serve.
        :param stream_session_id: Token identifying this stream request.
        """
        if (
            self._source_sessions.get(session.player_id) is not session
            or session.playback_session_id != playback_session_id
        ):
            return False
        # a source plays on one player at a time, so it leaves whichever other player
        # was holding it: two players both reporting it would let a command on the one
        # that lost it drive the one that has it. Only the first request for this
        # selection evicts: a reconnect on the player already streaming the source
        # would otherwise take away a player it is being handed to, before that one
        # has had its chance to start.
        if session.stream_session_id is None:
            for other_id, other in list(self._source_sessions.items()):
                if (
                    other_id != session.player_id
                    and other.source_id == session.source_id
                    and other.provider_instance_id == session.provider_instance_id
                ):
                    self.mass.streams.audio_processing.clear_source(
                        other_id, other.playback_session_id
                    )
                    del self._source_sessions[other_id]
                    self.mass.players._drop_fake_pause(other_id)
                    self.mass.players.trigger_player_update(other_id)
        session.stream_session_id = stream_session_id
        return True

    def update_metadata(
        self,
        player_id: str,
        source_id: str,
        provider_instance_id: str,
        stream_metadata: StreamMetadata,
    ) -> None:
        """
        Push a live metadata update for the AudioSource playing on a player.

        Used by plugin providers exposing an AudioSource (e.g. AirPlay receiver,
        Spotify Connect) to surface live track-change info without restarting the
        stream. Accepted from the moment the source is selected, so a provider can
        report what it already knows before any stream exists.

        The update is rejected silently unless the source playing on the player is
        owned by ``provider_instance_id`` with ``item_id == source_id``.

        :param player_id: The player whose session should receive the update.
        :param source_id: The AudioSource.item_id emitting this metadata.
        :param provider_instance_id: The provider instance id emitting this metadata.
        :param stream_metadata: The new stream metadata to attach.
        """
        session = self._source_sessions.get(player_id)
        if (
            session is None
            or session.source_id != source_id
            or session.provider_instance_id != provider_instance_id
        ):
            self.mass.players.logger.debug(
                "Rejected source update for player %s from provider %s source %s "
                "(playing: provider %s source %s)",
                player_id,
                provider_instance_id,
                source_id,
                session.provider_instance_id if session else None,
                session.source_id if session else None,
            )
            return
        session.stream_metadata = stream_metadata
        session.stream_metadata_last_updated = time.time()
        session.stream_metadata_reported = True
        self.mass.players.trigger_player_update(player_id)

    def update_codec(
        self,
        player_id: str,
        source_id: str,
        provider_instance_id: str,
        codec: ContentType,
    ) -> None:
        """
        Show another codec for the live source playing on a player, without a new stream.

        For a source whose stream details carry a ``decoded_audio_format``: the stream keeps
        delivering that. Rejected silently unless the source playing on the player is owned by
        ``provider_instance_id`` with ``item_id == source_id``, and before its stream exists.

        :param player_id: The player whose session should receive the update.
        :param source_id: The AudioSource.item_id emitting this update.
        :param provider_instance_id: The provider instance id emitting this update.
        :param codec: The codec the source receives its audio in now.
        """
        session = self._source_sessions.get(player_id)
        if (
            session is None
            or session.source_id != source_id
            or session.provider_instance_id != provider_instance_id
            or session.streamdetails is None
        ):
            return
        session.streamdetails.audio_format = replace(
            session.streamdetails.audio_format,
            content_type=codec,
            codec_type=codec,
            # derived from the codec again
            output_format_str="",
        )
        self.mass.streams.audio_processing.refresh_source(player_id)

    def show_analysis_metadata(
        self,
        session: AudioSourceSession,
        playback_session_id: str,
        stream_session_id: str | None,
        stream_metadata: StreamMetadata,
    ) -> bool:
        """
        Show what audio analysis recognised in the live source a session plays.

        Returns whether it is shown: not once the source's plugin has reported metadata
        itself, nor for a stream that no longer serves the session.

        :param session: The session the analysed stream serves.
        :param playback_session_id: The session's playback session id when the analysed
            stream started.
        :param stream_session_id: The session's stream token when the analysed stream started.
        :param stream_metadata: What the analysis recognised.
        """
        if (
            self._source_sessions.get(session.player_id) is not session
            or session.playback_session_id != playback_session_id
            or session.stream_session_id != stream_session_id
            or session.stream_metadata_reported
        ):
            return False
        session.stream_metadata = stream_metadata
        session.stream_metadata_last_updated = time.time()
        self.mass.players.trigger_player_update(session.player_id)
        return True

    def withdraw_analysis_metadata(
        self, session: AudioSourceSession, stream_metadata: StreamMetadata
    ) -> None:
        """
        Withdraw metadata shown with show_analysis_metadata, if the session still shows it.

        The session falls back to the metadata of its stream details.

        :param session: The session the metadata was shown on.
        :param stream_metadata: The metadata that was shown.
        """
        if session.stream_metadata is not stream_metadata:
            return
        session.stream_metadata = (
            session.streamdetails.stream_metadata if session.streamdetails else None
        )
        session.stream_metadata_last_updated = time.time()
        if self._source_sessions.get(session.player_id) is session:
            self.mass.players.trigger_player_update(session.player_id)

    def refresh(self, player_id: str, source: AudioSource) -> None:
        """
        Replace the AudioSource a session is publishing with a rebuilt one.

        A plugin rebuilds its source whenever its capability flags change, and the
        controls the player publishes come from the object the session holds, so it
        has to be handed the new one for the change to reach a client. Rejected
        silently unless it is the same source, from the same provider, as the one
        playing.

        :param player_id: The player whose session should publish the new object.
        :param source: The rebuilt AudioSource.
        """
        session = self._source_sessions.get(player_id)
        if (
            session is None
            or session.source_id != source.item_id
            or session.provider_instance_id != source.provider
        ):
            return
        session.source = source
        self.mass.players.trigger_player_update(player_id)

    def update_options(
        self,
        player_id: str,
        source_id: str,
        provider_instance_id: str,
        *,
        shuffle_enabled: bool | None,
        repeat_mode: RepeatMode | None,
    ) -> None:
        """
        Record the ordering a live source reports for its own session.

        A None value leaves that option as it was, as does ``RepeatMode.UNKNOWN``:
        neither is the source saying anything. Rejected silently unless the source
        playing on the player is owned by ``provider_instance_id`` with
        ``item_id == source_id``.

        :param player_id: The player whose session should receive the update.
        :param source_id: The AudioSource.item_id emitting this update.
        :param provider_instance_id: The provider instance id emitting this update.
        :param shuffle_enabled: The session's shuffle state, or None to leave it.
        :param repeat_mode: The session's repeat mode, or None to leave it.
        """
        session = self._source_sessions.get(player_id)
        if (
            session is None
            or session.source_id != source_id
            or session.provider_instance_id != provider_instance_id
        ):
            self.mass.players.logger.debug(
                "Rejected source options for player %s from provider %s source %s",
                player_id,
                provider_instance_id,
                source_id,
            )
            return
        changed = False
        if shuffle_enabled is not None and session.shuffle_enabled != shuffle_enabled:
            session.shuffle_enabled = shuffle_enabled
            changed = True
        if repeat_mode not in (None, RepeatMode.UNKNOWN) and session.repeat_mode != repeat_mode:
            session.repeat_mode = repeat_mode
            changed = True
        if changed:
            self.mass.players.trigger_player_update(player_id)

    def start(
        self,
        player_id: str,
        source: AudioSource,
        provider_instance_id: str,
    ) -> AudioSourceSession:
        """
        Record that an AudioSource is now playing on the given player.

        Re-selecting the source already playing keeps its session and re-stamps
        the stream token, so a player that drops and reconnects keeps the metadata
        and stream details it had. The source object itself is always taken from
        this call: a plugin rebuilds it whenever its capability flags change, and
        the session has to report the current ones. Selecting a different source
        replaces the session: a player outputs one source at a time. A source
        playing on another player stays there for now: that player is only
        evicted when a stream request claims the new session, so a start that
        never gets that far leaves the source where it was.

        Not for providers: the players controller calls this when it starts a source
        on a player.

        :param player_id: The player the source plays on.
        :param source: The AudioSource that was selected.
        :param provider_instance_id: Instance id of the provider exposing it.
        """
        session = self._source_sessions.get(player_id)
        if (
            session is not None
            and session.source_id == source.item_id
            and session.provider_instance_id == provider_instance_id
        ):
            self.mass.streams.audio_processing.clear_source(
                player_id,
                session.playback_session_id,
                preserve_details=True,
            )
            session.source = source
            session.playback_session_id = uuid4().hex
            session.stream_session_id = None
            session.paused = False
            return session
        if session is not None:
            self.mass.streams.audio_processing.clear_source(player_id, session.playback_session_id)
        session = AudioSourceSession(
            player_id=player_id,
            source=source,
            provider_instance_id=provider_instance_id,
        )
        self._source_sessions[player_id] = session
        return session

    def end(self, player_id: str) -> AudioSourceSession | None:
        """
        Drop the AudioSource session on the given player and return it.

        Not tied to a stream: a paused source keeps the player while its stream is
        torn down, so this is only for the player being done with the source.

        Not for providers: the players controller calls this when it releases the
        source, and a provider gives its source up with ``mass.players.deselect_source``.

        :param player_id: The player whose session ended.
        :return: The session that was ended, or None if there was none.
        """
        session = self._source_sessions.get(player_id)
        if session is not None:
            self.mass.streams.audio_processing.clear_source(player_id, session.playback_session_id)
        return self._source_sessions.pop(player_id, None)
