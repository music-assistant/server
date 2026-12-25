"""
Speaker calibration of the Sendspin provider.

Holds the calibration track, which is an AudioSource of the provider, and the API
commands that run a calibration session. See CALIBRATION.md for the design.
"""

from __future__ import annotations

import asyncio
import json
from itertools import cycle
from typing import TYPE_CHECKING

from music_assistant_models.auth import Scope
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import (
    ActionUnavailable,
    PlayerUnavailableError,
    ResourceBusyError,
)
from music_assistant_models.media_items import AudioSource, ProviderMapping
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.streams.audio import AUDIO_SOURCE_CHUNK_SECONDS

from .calibration_chirp import BIT_DEPTH, CHANNELS, SAMPLE_RATE, build_chirp_period
from .calibration_session import (
    CalibrationPlayer,
    CalibrationResult,
    CalibrationSession,
    CalibrationSessionState,
    StaticDelaySnapshot,
    can_take_commands,
    is_busy,
    is_eligible,
    is_silent,
    put_static_delay_back,
    resolve_sendspin_protocol,
    resolve_static_delays,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator, Callable, Mapping

    from music_assistant.mass import MusicAssistant

    from .provider import SendspinProvider


# can not clash with a line-in, which carries the id of its client
CALIBRATION_SOURCE_ID = "__calibration__"
# what the track is called where a player shows what it plays
CALIBRATION_SOURCE_NAME = "Sendspin Sync calibration"

# A session holds speakers muted and regrouped, so it ends when nothing has driven
# it for this long.
SESSION_TIMEOUT_SECONDS = 180

# Key of the static delays a session took off and has not put back yet, among the
# stored values of the Sendspin provider.
CONF_OWED_STATIC_DELAYS = "calibration_owed_static_delays"


class SendspinCalibration:
    """The calibration track and the calibration sessions of the Sendspin provider."""

    # The player the exclusive track is selected on, and the stream it plays on. Set in
    # on_source_selected, not in get_stream_details, which runs once per session.
    _in_use_by_queue: str | None = None
    _active_session_id: str | None = None

    _audio_format: AudioFormat
    _audio_source: AudioSource
    _period_chunks: list[bytes]

    def __init__(self, provider: SendspinProvider) -> None:
        """
        Initialize the calibration of the given provider.

        :param provider: The Sendspin provider the speakers are calibrated through.
        """
        self.provider = provider
        self._unregister_handles: list[Callable[[], None]] = []
        self._session: CalibrationSession | None = None
        self._session_lock = asyncio.Lock()

    @property
    def mass(self) -> MusicAssistant:
        """Return the MusicAssistant instance of the provider."""
        return self.provider.mass

    @property
    def logger(self) -> logging.Logger:
        """Return the logger of the provider."""
        return self.provider.logger

    @property
    def audio_source(self) -> AudioSource:
        """Return the calibration track, as the AudioSource a session plays."""
        return self._audio_source

    async def setup(self) -> None:
        """Generate the calibration track, as the provider initializes."""
        self._audio_format = AudioFormat(
            content_type=ContentType.PCM_S16LE,
            sample_rate=SAMPLE_RATE,
            bit_depth=BIT_DEPTH,
            channels=CHANNELS,
        )
        self._audio_source = AudioSource(
            item_id=CALIBRATION_SOURCE_ID,
            provider=self.provider.instance_id,
            name=CALIBRATION_SOURCE_NAME,
            provider_mappings={
                ProviderMapping(
                    item_id=CALIBRATION_SOURCE_ID,
                    provider_domain=self.provider.domain,
                    provider_instance=self.provider.instance_id,
                    audio_format=self._audio_format,
                )
            },
            # pausing would corrupt the phase the measurement reads, and seeking
            # is meaningless on an endless source
            can_play_pause=False,
            can_seek=False,
            can_next_previous=False,
            exclusive=True,
            allow_external_trigger=False,
            # only a session starts the track: one started on another player would
            # take the stream away from the session
            can_initiate=False,
        )
        # One period, generated once and replayed verbatim so the chirp spacing can
        # not drift. Off the event loop: synthesis is a tight per-frame loop.
        period = await asyncio.to_thread(build_chirp_period)
        chunk_size = int(SAMPLE_RATE * AUDIO_SOURCE_CHUNK_SECONDS) * CHANNELS * (BIT_DEPTH // 8)
        self._period_chunks = [
            period[offset : offset + chunk_size] for offset in range(0, len(period), chunk_size)
        ]

    async def start(self) -> None:
        """Put back what an earlier run still owes and offer the commands, as the provider loads."""
        # ahead of the commands, so no session can start over delays still owed
        await self._put_owed_static_delays_back()
        api_handlers = (
            (
                "sendspin/calibration/eligible_players",
                self.get_eligible_players,
                Scope.PLAYERS_READ,
            ),
            ("sendspin/calibration/session", self.get_session, Scope.PLAYERS_READ),
            # CONFIG_PLAYERS_WRITE for everything that drives a session: starting and
            # stopping one write the static delays to the player config
            (
                "sendspin/calibration/start_session",
                self.start_session,
                Scope.CONFIG_PLAYERS_WRITE,
            ),
            ("sendspin/calibration/solo_player", self.solo_player, Scope.CONFIG_PLAYERS_WRITE),
            ("sendspin/calibration/keep_alive", self.keep_alive, Scope.CONFIG_PLAYERS_WRITE),
            (
                "sendspin/calibration/apply_measurements",
                self.apply_measurements,
                Scope.CONFIG_PLAYERS_WRITE,
            ),
            ("sendspin/calibration/stop_session", self.stop_session, Scope.CONFIG_PLAYERS_WRITE),
        )
        for command, handler, required_scope in api_handlers:
            self._unregister_handles.append(
                self.mass.register_api_command(command, handler, required_scope=required_scope)
            )

    async def close(self) -> None:
        """Withdraw the commands and give back a running session's speakers, as the provider unloads."""
        for unregister in self._unregister_handles:
            unregister()
        self._unregister_handles.clear()
        # call_later timers are not swept by mass.stop(), so the pending timeout is
        # cancelled explicitly before the session it would have torn down is stopped
        self._cancel_session_timeout()
        async with self._session_lock:
            if self._session is not None:
                await self._session.stop()
                self._session = None

    def get_stream_details(self) -> StreamDetails:
        """Return the StreamDetails of the calibration track."""
        return StreamDetails(
            provider=self.provider.instance_id,
            item_id=CALIBRATION_SOURCE_ID,
            audio_format=self._audio_format,
            media_type=MediaType.AUDIO_SOURCE,
            stream_type=StreamType.CUSTOM,
            stream_metadata=StreamMetadata(title=CALIBRATION_SOURCE_NAME),
            needs_pacing=True,
        )

    async def get_audio_stream(self) -> AsyncGenerator[bytes]:
        """Yield the calibration track as raw PCM, looping the precomputed period."""
        consumer_queue = self._in_use_by_queue
        captured_session_id = self._active_session_id
        chunks = cycle(self._period_chunks)
        try:
            # the streams controller paces this source, so the loop does not
            while (
                self._in_use_by_queue == consumer_queue
                and self._active_session_id == captured_session_id
            ):
                yield next(chunks)
            self.logger.debug(
                "Stopping calibration stream for queue %s: this session no longer owns the source",
                consumer_queue,
            )
        finally:
            if (
                self._in_use_by_queue == consumer_queue
                and self._active_session_id == captured_session_id
            ):
                self._in_use_by_queue = None

    def on_source_selected(self, owner_player_id: str, stream_session_id: str) -> None:
        """
        Take note of the player the calibration track was selected on.

        :param owner_player_id: The player the track is selected on.
        :param stream_session_id: The stream the selection belongs to.
        """
        self._in_use_by_queue = owner_player_id
        self._active_session_id = stream_session_id

    def on_source_unselected(self, owner_player_id: str, stream_session_id: str) -> None:
        """
        Release the calibration track once its stream is torn down.

        :param owner_player_id: The player the track was selected on.
        :param stream_session_id: The stream that was torn down.
        """
        if self._active_session_id != stream_session_id:
            return
        self._active_session_id = None
        if self._in_use_by_queue == owner_player_id:
            self._in_use_by_queue = None
        # a session can not outlive the stream it measures against, also when that
        # ended without the session asking for it
        session = self._session
        if (
            session is not None
            and owner_player_id == session.anchor_player_id
            and not session.stopped
        ):
            self.logger.debug("Calibration stream ended externally, stopping the session")
            self.mass.create_task(self._stop_session(session), task_id=self._session_teardown_id)

    async def get_eligible_players(self) -> list[CalibrationPlayer]:
        """
        Return the players a calibration session can be run against.

        A speaker whose client does not accept a static delay is offered too, with
        ``adjustable`` false.
        """
        offered: list[CalibrationPlayer] = []
        # all_players, so a user is only offered the speakers they are allowed to see.
        # Of any provider: a speaker that plays over Sendspin can belong to another one.
        for player in self.mass.players.all_players(return_unavailable=False):
            protocol = resolve_sendspin_protocol(player)
            if (
                protocol is None
                or not is_eligible(self.mass, player)
                or not can_take_commands(self.provider, player)
            ):
                continue
            offered.append(
                CalibrationPlayer(
                    player_id=player.player_id,
                    name=player.state.name,
                    busy=is_busy(player),
                    adjustable=self.provider.supports_player_static_delay(protocol.protocol_id),
                    silent=is_silent(player),
                )
            )
        return offered

    async def get_session(self) -> CalibrationSessionState | None:
        """Return the state of the running calibration session, or None if there is none."""
        if self._session is None:
            return None
        return self._session.state

    async def start_session(
        self, player_ids: list[str], force: bool = False
    ) -> CalibrationSessionState:
        """
        Start a calibration session over the given players.

        Every speaker is silenced and measured from a static delay of zero, and
        ``solo_player`` makes one audible. The session ends by itself when no command
        has driven it for a while.

        :param player_ids: The speakers to calibrate, in the order given, as
            ``eligible_players`` offers them.
        :param force: Take over players that are busy playing the user's own content.
        :raises ResourceBusyError: If a calibration session is already running.
        :raises InvalidDataError: If no players were given, or the same player twice.
        :raises PlayerUnavailableError: If a given player is unknown or unavailable.
        :raises UnsupportedFeaturedException: If a given player does not render over
            Sendspin, or has neither a mute nor a volume control.
        :raises ActionUnavailable: If a player is already muted or turned all the way
            down, is playing and ``force`` was not set, or could not be silenced.
        :return: The state of the started session.
        """
        async with self._session_lock:
            if self._session is not None:
                raise ResourceBusyError(
                    "A calibration session is already running",
                    translation_key="calibration_session_already_running",
                    translation_owner=self.provider.translation_owner,
                )
            session = await CalibrationSession.create(
                self.provider,
                player_ids=player_ids,
                force=force,
                on_owed_delays_changed=self._store_owed_static_delays,
            )
            # before the stream starts: on_source_unselected can only tear down a
            # session it can see
            self._session = session
            self._arm_session_timeout()
            try:
                await session.begin(self.audio_source)
            except BaseException:
                # also a cancellation: the session stays registered until it is torn
                # down, so an unload that follows can finish a stop that was cut short
                self._cancel_session_timeout()
                await session.stop()
                self._session = None
                raise
            return session.state

    async def solo_player(self, player_id: str) -> CalibrationSessionState:
        """
        Make one speaker of the running session audible and keep the others silent.

        :param player_id: The session member to isolate.
        :raises ActionUnavailable: If no calibration session is running, or another
            speaker could not be silenced.
        :raises InvalidDataError: If the given player is not part of the session.
        :raises PlayerUnavailableError: If the speaker is no longer available.
        :return: The state of the session.
        """
        async with self._session_lock:
            if self._session is None:
                raise ActionUnavailable(
                    "No calibration session is running",
                    translation_key="calibration_no_session",
                    translation_owner=self.provider.translation_owner,
                )
            # ahead of the solo: one that fails part-way leaves a session that is still
            # being driven, by a client that is told what went wrong
            self._arm_session_timeout()
            await self._session.solo(player_id)
            return self._session.state

    async def keep_alive(self) -> CalibrationSessionState:
        """
        Keep the running session from timing out, without changing anything else.

        :raises ActionUnavailable: If no calibration session is running.
        :return: The state of the session.
        """
        if self._session is None or self._session.stopped:
            raise ActionUnavailable(
                "No calibration session is running",
                translation_key="calibration_no_session",
                translation_owner=self.provider.translation_owner,
            )
        self._arm_session_timeout()
        return self._session.state

    async def apply_measurements(self, offsets_ms: dict[str, float]) -> CalibrationResult:
        """
        Turn the measured arrival offsets into static delays and apply the ones MA can write.

        Every member of the session must be measured. The session keeps running, so the
        result can be measured again. A write that fails raises, and the delays written
        before it stay in place.

        :param offsets_ms: Measured arrival offset per player id, in milliseconds. Only
            the differences between them matter.
        :raises ActionUnavailable: If no calibration session is running.
        :raises InvalidDataError: If the measurements do not cover exactly the session's
            members, a value is not finite, or one implies a delay Sendspin can not carry.
        :raises PlayerUnavailableError: If a member of the session has meanwhile gone.
        :raises UnsupportedFeaturedException: If a member stopped accepting a static
            delay between being checked and being used.
        :return: The resolved static delay per player, see :class:`CalibrationResult`.
        """
        async with self._session_lock:
            if self._session is None:
                raise ActionUnavailable(
                    "No calibration session is running",
                    translation_key="calibration_no_session",
                    translation_owner=self.provider.translation_owner,
                )
            sendspin = self.provider
            delay_targets = self._delay_targets(sendspin, self._session.player_ids)
            # 0 for a speaker MA can not write to: what its firmware applies is already
            # inside the arrival that was measured
            current_delays_ms = {
                player_id: sendspin.get_player_static_delay(target) if target else 0
                for player_id, target in delay_targets.items()
            }
            delays_ms = resolve_static_delays(
                offsets_ms, current_delays_ms, self.provider.translation_owner
            )
            result = CalibrationResult(applied={}, previous={}, manual={})
            for player_id, delay_ms in delays_ms.items():
                target = delay_targets[player_id]
                if target is None:
                    result.manual[player_id] = delay_ms
                    continue
                await sendspin.set_player_static_delay(target, delay_ms)
                # after the write: only a correction that landed replaces the restore
                self._session.keep_applied_static_delay(player_id)
                result.applied[player_id] = delay_ms
                # a member that only started accepting a delay mid-session had nothing
                # taken off, so what it carried going into this apply is what it had
                before_ms = self._session.static_delay_before(player_id)
                result.previous[player_id] = (
                    current_delays_ms[player_id] if before_ms is None else before_ms
                )
            self._arm_session_timeout()
            return result

    async def stop_session(self) -> None:
        """
        Stop the running calibration session and restore every speaker it took over.

        Does nothing when no session is running.
        """
        await self._stop_session()

    def _delay_targets(
        self, sendspin: SendspinProvider, player_ids: list[str]
    ) -> dict[str, str | None]:
        """
        Return the Sendspin protocol each session member's static delay is written to.

        :param sendspin: The Sendspin provider to ask.
        :param player_ids: The session members to resolve.
        :raises PlayerUnavailableError: If a member, or its Sendspin output, has
            meanwhile gone.
        :raises ActionUnavailable: If another protocol carries the output of a member
            than the one it was measured over.
        :return: The protocol id per member, None for a member MA can not write a delay to.
        """
        assert self._session is not None
        targets: dict[str, str | None] = {}
        for player_id in player_ids:
            player = self.mass.players.get_player(player_id)
            protocol = (
                resolve_sendspin_protocol(player)
                if player is not None and can_take_commands(sendspin, player)
                else None
            )
            if protocol is None:
                name = player.state.name if player is not None else player_id
                raise PlayerUnavailableError(
                    f"Player {name} is not available",
                    translation_key="calibration_player_unavailable",
                    translation_args=[name],
                    translation_owner=self.provider.translation_owner,
                )
            if not sendspin.supports_player_static_delay(protocol.protocol_id):
                targets[player_id] = None
                continue
            carrier_id = sendspin.get_player_static_delay_carrier(protocol.protocol_id)
            if not self._session.is_measured_over(player_id, carrier_id):
                raise ActionUnavailable(
                    f"Player {player_id} plays through another protocol than it was measured over",
                    translation_key="calibration_player_output_changed",
                    translation_args=[player.state.name if player else player_id],
                    translation_owner=self.provider.translation_owner,
                )
            targets[player_id] = protocol.protocol_id
        if fixed := [player_id for player_id, target in targets.items() if target is None]:
            # the only trace of a speaker that is reported back to adjust by hand
            self.logger.debug("Calibration can not write a static delay to: %s", ", ".join(fixed))
        return targets

    def _arm_session_timeout(self) -> None:
        """(Re)start the inactivity timeout that tears a forgotten session down."""
        self.mass.call_later(
            SESSION_TIMEOUT_SECONDS,
            self._handle_session_timeout,
            task_id=self._session_timeout_id,
        )

    def _cancel_session_timeout(self) -> None:
        """Cancel a pending session timeout."""
        self.mass.cancel_timer(self._session_timeout_id)

    async def _handle_session_timeout(self) -> None:
        """Tear down a session that has not been driven for a while."""
        if (session := self._session) is None:
            return
        self.logger.warning(
            "Calibration session timed out after %s seconds without activity, restoring players",
            SESSION_TIMEOUT_SECONDS,
        )
        await self._stop_session(session)

    async def _stop_session(self, session: CalibrationSession | None = None) -> None:
        """
        Stop and clear the running session, if any.

        :param session: The session to stop, None for whichever one is running. A
            teardown that was queued for one session waits for the lock, and may not
            stop the session that was started in the meantime.
        """
        async with self._session_lock:
            if self._session is None or session not in (None, self._session):
                return
            self._cancel_session_timeout()
            await self._session.stop()
            self._session = None

    def _store_owed_static_delays(self, owed: Mapping[str, StaticDelaySnapshot]) -> None:
        """
        Store the static delays the running session still has to put back.

        :param owed: The delay taken off each member, by member id.
        """
        entries = [
            [snapshot.sendspin_protocol_id, snapshot.delay_ms, snapshot.carrier_id]
            for snapshot in owed.values()
        ]
        try:
            # at once: a server that goes down before the next save would lose them
            self.mass.config.set_raw_provider_config_value(
                self.provider.instance_id,
                CONF_OWED_STATIC_DELAYS,
                json.dumps(entries),
                immediate=True,
            )
        except KeyError:
            # the provider is being removed, and its stored config went first
            self.logger.debug("No stored config left to keep the owed static delays in")

    async def _put_owed_static_delays_back(self) -> None:
        """Put back the static delays a session that never got to stop left at zero."""
        stored = self.mass.config.get_raw_provider_config_value(
            self.provider.instance_id, CONF_OWED_STATIC_DELAYS
        )
        if not isinstance(stored, str) or not (entries := json.loads(stored)):
            return
        for protocol_id, delay_ms, carrier_id in entries:
            self.logger.warning(
                "Putting back the static delay of %s ms a calibration left off %s",
                delay_ms,
                protocol_id,
            )
            try:
                await put_static_delay_back(
                    self.provider, StaticDelaySnapshot(protocol_id, delay_ms, carrier_id)
                )
            except Exception as err:  # noqa: BLE001
                # deliberately broad: one speaker that can not take its delay back may
                # not keep the provider from loading, nor the others from theirs
                self.logger.warning(
                    "Could not put the static delay of %s back; set it to %s ms by hand: %s",
                    protocol_id,
                    delay_ms,
                    err,
                )
        self._store_owed_static_delays({})

    @property
    def _session_timeout_id(self) -> str:
        """Return the timer id of this instance's session timeout."""
        return f"{self.provider.instance_id}_calibration_timeout"

    @property
    def _session_teardown_id(self) -> str:
        """Return the task id that dedupes teardowns triggered by the stream ending."""
        return f"{self.provider.instance_id}_calibration_teardown"
