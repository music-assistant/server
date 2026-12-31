"""
The player of a room correction session: test signals, volume, power, mute and the music.

The first step takes the player over: it stops what the player plays and keeps what that
was. From then on the session watches the player until it gives it back. Playback that
someone else starts meanwhile is theirs, and the session then puts nothing back.

Every step that plays a test signal bypasses the player's DSP and its room correction in
memory and puts both back once the signal has played. What a session changes on its player
(power, mute, volume) it keeps at the moment it changes it. When measuring ends, also by a
failure or a cancel, the player gets exactly that back, and the music the session stopped.

A player and the controls it is set to, such as those of Home Assistant, may raise any error.
One only fails the step it happens in, or leaves the one thing it was to give back.
"""

from __future__ import annotations

import asyncio
import math
import os
from contextlib import ExitStack, asynccontextmanager, nullcontext, suppress
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

import numpy as np
from music_assistant_models.enums import ContentType, EventType, MediaType, PlaybackState
from music_assistant_models.errors import ActionUnavailable
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.models.player_protocol import PlaybackQuirk

from . import audio_utils
from .constants import (
    PLAYER_POWER_ON_TIMEOUT_SECONDS,
    PLAYER_STOP_TIMEOUT_SECONDS,
    PLAYING_SIGNAL_FILENAME,
    RESUMED_CHECK_SECONDS,
    SIGNAL_CODECS,
    SIGNAL_FETCH_WAIT_SECONDS,
    SIGNAL_LEAD_IN_SECONDS,
    SIGNAL_TITLE,
    ErrorCode,
    api_error,
    lost_command_as_error,
)
from .session_base import SessionBase, StepError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from music_assistant_models.event import MassEvent

    from music_assistant.models.player_protocol import PlayerProtocol

    from .engine import StimulusSignal


class Expected(Enum):
    """What a taken player does as far as its session caused it."""

    # the session sent a stop that the player has not reported yet
    STOPPING = auto()
    STOPPED = auto()
    # the session's test signal plays
    SIGNAL = auto()


class PlayerControl(SessionBase):
    """What a session does with its player to play a test signal and to give the player back."""

    def __init__(self, *args: Any, volume: int, **kwargs: Any) -> None:
        """
        Initialize what the session does with its player.

        :param volume: The volume the test signals play at.
        """
        super().__init__(*args, **kwargs)
        self.volume = volume
        # the session stopped what the player played and has not given the player back
        self._taken = False
        self._expected = Expected.STOPPED
        self._unwatch: Callable[[], None] | None = None
        # someone else started playback on the player since the session took it
        self._playback_taken = False
        # keeps the player's queue from following it until this is closed: once the player stopped
        # the signal, is someone else's or is no longer the session's
        self._queue_hold = ExitStack()
        # ends the step that plays a test signal once the player no longer plays it
        self._signal_ended: asyncio.Timeout | None = None
        # the tokens of the test signals so far, the last one of which plays or comes next
        self._signals: list[str] = []
        # what the player named as playing before the last signal, which it may go on naming
        # until it names the signal
        self._uri_before: str | None = None
        # what the player named when the session took it, which a late report may name again
        self._stopped_uri: str | None = None
        # checks whether what the player reports after a stop goes on playing
        self._resumed_check: asyncio.Task[None] | None = None
        # what the session changed on the player, each kept when it changes it
        self._volume_changed = False
        self._user_volume: int | None = None
        self._unmuted = False
        self._powered_on = False
        # the switch on was cancelled or failed, and the player may still come on
        self._coming_on = False
        # the queue, item and position in seconds the player played when the session took it
        self._resume: tuple[str, str, int] | None = None
        # the source and media the player played then, when it was no queue
        self._resume_source: tuple[str | None, PlayerMedia | None] | None = None
        # the music that played before measuring plays again, the result starts its preview on it
        self._resumed = False
        self._volume_lowered = False

    @property
    def grouped(self) -> bool:
        """Return True while the player is grouped or synced with other players."""
        if (player := self.mass.players.get_player(self.player_id)) is None:
            return False
        state = player.state
        return bool(state.synced_to or state.active_group or len(state.group_members) > 1)

    @property
    def unplayable_reason(self) -> ErrorCode | None:
        """
        Return why what the session plays cannot be heard on the player as it is set up now.

        That is `grouped_player` while the player is grouped, when its streams are not the
        session's alone, else the `unavailable_reason` the controller names for it. None while
        it can be heard.
        """
        if self.grouped:
            return ErrorCode.GROUPED_PLAYER
        return self.controller.unavailable_reason(self.player_id)

    def _require_playable(self) -> None:
        """Raise with the `unplayable_reason` while there is one."""
        if (reason := self.unplayable_reason) is not None:
            raise api_error(ActionUnavailable, reason)

    @asynccontextmanager
    async def _playing(
        self, test_signal: StimulusSignal, lead_in_s: float = SIGNAL_LEAD_IN_SECONDS
    ) -> AsyncIterator[float]:
        """
        Play a test signal on the player at the test volume, without its DSP and room correction.

        Yields the server time the signal's lead-in silence started. The player is stopped and
        gets both back on exit.

        :param test_signal: The signal to play.
        :param lead_in_s: The silence ahead of the signal, in seconds.
        """
        lead_in = np.zeros(
            (round(lead_in_s * test_signal.sample_rate), test_signal.audio.shape[1]),
            dtype=np.float32,
        )
        path = os.path.join(self.session_dir, PLAYING_SIGNAL_FILENAME)
        audio = np.concatenate([lead_in, test_signal.audio])
        player = self.mass.players.get_player(self.player_id)
        protocol = self.mass.players.get_fresh_start_protocol(player) if player else None
        sample_rate, bit_depth, codec = _signal_format(protocol, test_signal.sample_rate)
        if sample_rate != test_signal.sample_rate:
            audio = await asyncio.to_thread(
                audio_utils.resampled, audio, test_signal.sample_rate, sample_rate
            )
        try:
            await asyncio.to_thread(
                audio_utils.write_wav, path, audio, sample_rate, f"PCM_{bit_depth}"
            )
        except OSError as err:
            self.logger.warning("Could not store the test signal: %s", err)
            raise StepError(ErrorCode.PLAYBACK_FAILED) from err
        audio_format = AudioFormat(
            content_type=ContentType.WAV,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            channels=audio.shape[1],
        )
        signal = self.controller.publish_signal(
            protocol.protocol_id if protocol else self.player_id,
            path,
            audio_format,
            codec,
            fixed_length=protocol is not None
            and PlaybackQuirk.REQUIRES_CONTENT_LENGTH in protocol.playback_quirks,
        )
        try:
            self.mass.streams.audio.set_dsp_bypass(self.player_id, True)
            await self._stop_player()
            player = self.mass.players.get_player(self.player_id)
            before = player.state.current_media if player else None
            self._signals.append(signal.token)
            self._uri_before = before.uri if before else None
            await self._play_signal(signal.url, math.ceil(len(audio) / sample_rate))
            played_at = asyncio.get_running_loop().time()
            signal.playing = True
            async with self._while_signal_plays():
                # the player starts no earlier than it asks for the signal, so record from there
                try:
                    async with asyncio.timeout(SIGNAL_FETCH_WAIT_SECONDS):
                        start = await signal.fetched
                except TimeoutError:
                    start = played_at
                yield start
        finally:
            self.controller.unpublish_signal(signal)
            try:
                await self._restore_player()
            finally:
                with suppress(OSError):
                    await asyncio.to_thread(os.remove, path)

    def _hold_queue(self) -> None:
        """Keep the player's queue from taking a test signal for its own item playing."""
        queues = self.mass.player_queues
        if (player := self.mass.players.get_player(self.player_id)) is not None:
            # a queue follows its player with a delay, and has to know that its music stopped
            queues.on_player_update(player, {})
        self._queue_hold.enter_context(queues.changing_hands(queues.queue_id_for(self.player_id)))

    async def _play_signal(self, url: str, duration: int) -> None:
        """Make the stopped player ready for a test signal of so many seconds and play it."""
        try:
            # each may take a while, in which someone else can group the player or play on it
            for make_ready in (self._power_on, self._unmute, self._reach_test_volume):
                await self._check_own_player()
                with lost_command_as_error():
                    await make_ready()
            await self._check_own_player()
            # right before the signal, as a late report of the stop before it ends the hold
            self._hold_queue()
            self._expected = Expected.SIGNAL
            media = PlayerMedia(
                uri=url, media_type=MediaType.FLOW_STREAM, title=SIGNAL_TITLE, duration=duration
            )
            with lost_command_as_error():
                await self.mass.players.play_media(self.player_id, media)
        except StepError:
            raise
        except Exception as err:
            self.logger.warning("Could not play on player %s: %s", self.player_id, err)
            raise StepError(ErrorCode.PLAYBACK_FAILED) from err

    @asynccontextmanager
    async def _while_signal_plays(self) -> AsyncIterator[None]:
        """Run a block, ending it with an error once the player is gone or plays something else."""
        # it may be so already, and no update of the player need follow
        if self._signal_lost:
            self._require_own_player()
            raise StepError(ErrorCode.PLAYBACK_FAILED)
        self._signal_ended = ended = asyncio.timeout(None)
        try:
            async with ended:
                yield
        except TimeoutError as err:
            if not ended.expired():
                raise
            code = ErrorCode.GROUPED_PLAYER if self.grouped else ErrorCode.PLAYBACK_FAILED
            raise StepError(code) from err
        finally:
            self._signal_ended = None

    def _on_player_update(self, _event: MassEvent) -> None:
        """Follow the player the session has taken: what it stopped, and who plays on it."""
        if self._expected is Expected.STOPPING:
            if not self._player_playing():
                self._expected = Expected.STOPPED
                self._queue_hold.close()
            return
        if self._plays_other():
            self._playback_taken = True
        self._follow_resumed()
        if self._expected is not Expected.SIGNAL:
            return
        ended = self._signal_ended
        if self._signal_lost and ended and not ended.expired():
            ended.reschedule(asyncio.get_running_loop().time())

    @property
    def _signal_plays(self) -> bool:
        """Return True while the player is the session's and plays its test signal."""
        return self._expected is Expected.SIGNAL and not self._playback_taken

    @property
    def _signal_lost(self) -> bool:
        """Return True once the player cannot play the test signal anymore."""
        player = self.mass.players.get_player(self.player_id)
        gone = player is None or not player.state.available
        return gone or self.grouped or self._playback_taken

    def _require_own_player(self) -> None:
        """Raise when someone else grouped the player or plays on it since the session took it."""
        # playing would take the player out of its group, and a stop would stop the group
        if self.grouped:
            raise StepError(ErrorCode.GROUPED_PLAYER)
        if self._playback_taken:
            raise StepError(ErrorCode.PLAYBACK_FAILED)

    async def _check_own_player(self) -> None:
        """Raise as `_require_own_player`, once it shows whether music that plays was resumed."""
        if self._resumed_check is not None:
            await asyncio.wait([self._resumed_check])
        self._require_own_player()

    def _plays_other(self) -> bool:
        """Return True while the player names as playing what the session did not start."""
        uri = self._playing_uri()
        if uri is None or (not self._signals and self._expected is not Expected.STOPPED):
            return False
        if self._is_signal(uri):
            if self._signals[-1] in uri:
                self._uri_before = None
            return False
        if self._expected is Expected.STOPPED and uri == self._stopped_uri:
            return False
        # a player that never named the signal goes on naming what it named before it
        return uri != self._uri_before

    def _follow_resumed(self) -> None:
        """Take playback after a stop as someone else's once it lasts, not for a late report."""
        if not self._plays_after_stop():
            self._forget_resumed()
        elif self._resumed_check is None:
            self._resumed_check = self.mass.create_task(self._check_resumed())

    async def _check_resumed(self) -> None:
        """Let someone else have the player when it still plays a while after the stop."""
        await asyncio.sleep(RESUMED_CHECK_SECONDS)
        self._resumed_check = None
        if self._plays_after_stop():
            self._playback_taken = True

    def _forget_resumed(self) -> None:
        """Drop the check of what plays after a stop."""
        if self._resumed_check is not None:
            self._resumed_check.cancel()
            self._resumed_check = None

    def _plays_after_stop(self) -> bool:
        """Return True while the player plays, but no test signal, after it reported stopped."""
        if self._expected is not Expected.STOPPED or not self._player_playing():
            return False
        uri = self._playing_uri()
        return uri is None or not self._is_signal(uri)

    def _playing_uri(self) -> str | None:
        """Return what the player names as playing, None when it plays or names nothing."""
        player = self.mass.players.get_player(self.player_id)
        if player is None or not self._player_playing() or player.state.current_media is None:
            return None
        return player.state.current_media.uri

    def _is_signal(self, uri: str) -> bool:
        """Return True for a test signal of the session, which a player may name by another url."""
        return any(token in uri for token in self._signals)

    async def _stop_player(self) -> None:
        """
        Stop what the player plays and wait until it reports stopped.

        The first stop takes the player over and keeps what it played.
        """
        await self._check_own_player()
        try:
            if not self._taken:
                player = self.mass.players.get_player(self.player_id)
                media = player.state.current_media if player else None
                self._stopped_uri = media.uri if media else None
                self._resume = self._queue_to_resume()
                if self._resume is None and self._player_playing():
                    assert player is not None
                    self._resume_source = (player.state.active_source, player.state.current_media)
                self._taken = True
                self._unwatch = self.mass.subscribe(
                    self._on_player_update,
                    (EventType.PLAYER_UPDATED, EventType.PLAYER_REMOVED),
                    self.player_id,
                )
            await self._send_stop()
        except Exception as err:
            self.logger.warning("Could not stop player %s: %s", self.player_id, err)
            raise StepError(ErrorCode.PLAYBACK_FAILED) from err
        await self._wait_stopped()
        if not self._player_playing():
            self._expected = Expected.STOPPED

    def _take_over_anew(self) -> None:
        """Let the next stop take the player from who played on it since the session took it."""
        if self._playback_taken:
            self._forget_player()

    async def _send_stop(self) -> None:
        """Stop the player, which may go on reporting what it played for a moment."""
        self._expected = Expected.STOPPING
        self._forget_resumed()
        with lost_command_as_error():
            await self.mass.players.cmd_stop(self.player_id)
        if not self._player_playing():
            self._expected = Expected.STOPPED
            self._queue_hold.close()

    async def _restore_player(self) -> None:
        """Stop the test signal and give the player back its DSP and room correction."""
        self.mass.streams.audio.set_dsp_bypass(self.player_id, False)
        if self._plays_other():
            self._playback_taken = True
        # what plays now was started by someone else, who keeps it, as a group keeps its player
        if self._playback_taken or self.grouped:
            self._queue_hold.close()
        if self._playback_taken:
            # it may have started without the DSP while the bypass was set
            dsp_active = self.mass.streams.audio.player_dsp_active(self.player_id)
            try:
                with lost_command_as_error():
                    await self.mass.config.follow_dsp_change(
                        self.player_id, plays_changed=dsp_active
                    )
            except Exception as err:  # noqa: BLE001
                self.logger.warning(
                    "Could not give player %s its DSP back while it plays: %s", self.player_id, err
                )
            return
        if self.grouped:
            return
        try:
            await self._send_stop()
        except Exception as err:  # noqa: BLE001
            self.logger.warning("Could not stop player %s: %s", self.player_id, err)

    async def _power_on(self) -> None:
        """Switch on a player that is off, which takes no volume and plays at the one it had."""
        players = self.mass.players
        player = players.get_player(self.player_id)
        if player is None or player.state.powered is not False:
            return
        # as for the power command, whose auto play would resume the queue at the user's volume:
        # a player that has to start up first takes longer than others wait for the lock
        lock = (
            nullcontext()
            if player.offline_by_power_control
            else players.get_player_lock(self.player_id)
        )
        try:
            async with lock:
                # kept before the command, which may be cancelled or fail with the player on
                self._powered_on = self._coming_on = True
                await players._handle_cmd_power(self.player_id, True, skip_auto_play=True)
                self._coming_on = False
        except Exception as err:
            self.logger.warning("Could not switch on player %s: %s", self.player_id, err)
            raise StepError(ErrorCode.PLAYBACK_FAILED) from err

    async def _unmute(self) -> None:
        """Unmute a muted player, which takes that once it is stopped and switched on."""
        player = self.mass.players.get_player(self.player_id)
        if player is not None and player.state.volume_muted:
            self._unmuted = True
            await self.mass.players.cmd_volume_mute(self.player_id, False)

    async def _reach_test_volume(self) -> None:
        """Set the test volume, again when the user chose another while the player took it."""
        volume = None
        while volume != self.volume:
            volume = self.volume
            await self._set_test_volume()

    async def _set_test_volume(self) -> None:
        """Set the player to the test volume unless it is there already."""
        player = self.mass.players.get_player(self.player_id)
        # a player may take the lowered volume of a level check without reporting it
        if self._volume_lowered or player is None or player.state.volume_level != self.volume:
            await self._change_volume(self.volume)
            self._volume_lowered = False

    async def _change_volume(self, volume: int) -> None:
        """Set the volume of the player, keeping the one it had before the session changed it."""
        if not self._volume_changed:
            player = self.mass.players.get_player(self.player_id)
            # read after the unmute, as a mute that parks the player at volume 0 hides its volume
            self._user_volume = player.state.volume_level if player else None
            self._volume_changed = True
        await self.mass.players.set_volume_instantly(self.player_id, volume)

    async def _end_measuring(self, resume_music: bool = True) -> None:
        """
        Give the player back what the session changed on it, once it stopped the last signal.

        A player that someone else played on meanwhile keeps everything as it is.

        :param resume_music: Also resume the music that measuring stopped.
        """
        if not self._taken:
            return
        if not self._playback_taken:
            await self._wait_stopped()
        players = self.mass.players
        if self._volume_changed and self._user_volume is not None and not self._playback_taken:
            await self._give_back(players.set_volume_instantly(self.player_id, self._user_volume))
        # after the volume, which a mute that parks the player at volume 0 hides behind
        if self._unmuted and not self._playback_taken:
            await self._give_back(players.cmd_volume_mute(self.player_id, True))
        # switching it off would take it out of a group it joined meanwhile
        if self._powered_on and not self._playback_taken and not self.grouped:
            await self._give_back(self._power_off())
        if resume_music and not self._playback_taken and not self.grouped:
            # what the session resumes itself is no playback of someone else
            self._expected = Expected.STOPPING
            try:
                # resumed by the server itself, so it takes no other player's stream
                with lost_command_as_error(), self.mass.players.without_member_power_on():
                    if self._resume is not None:
                        await self.mass.player_queues.play_index(*self._resume)
                        self._resumed = True
                    elif self._resume_source is not None:
                        await self.mass.players.cmd_resume(self.player_id, *self._resume_source)
                        self._resumed = True
            except Exception as err:  # noqa: BLE001
                self.logger.warning("Could not resume the music of %s: %s", self.player_id, err)
        # forgotten last, so a cancel that interrupts this restores the player once more
        self._forget_player()

    async def _power_off(self) -> None:
        """Switch the player off again, also one that came on late or cannot be reached."""
        players = self.mass.players
        if self._coming_on:
            # a player that still reads off takes no switch off
            async with players.wait_for_player_update(
                self.player_id, "powered", True, timeout=PLAYER_POWER_ON_TIMEOUT_SECONDS
            ):
                pass
        player = players.get_player(self.player_id)
        control = players.get_player_control(player.power_control) if player else None
        if player and not player.state.available and control and control.power_off:
            # an unavailable player takes no command, but its power control does
            await control.power_off()
            return
        await players.cmd_power(self.player_id, False)

    async def _give_back(self, command: Awaitable[None]) -> None:
        """Run a command that restores one thing on the player, whose failure leaves the others."""
        try:
            with lost_command_as_error():
                await command
        except Exception as err:  # noqa: BLE001
            self.logger.warning("Could not restore player %s: %s", self.player_id, err)

    def _forget_player(self) -> None:
        """Let go of the player and of what the session kept of it."""
        if self._unwatch is not None:
            self._unwatch()
            self._unwatch = None
        self._queue_hold.close()
        self._taken = self._playback_taken = False
        self._expected = Expected.STOPPED
        self._signals = []
        self._uri_before = self._stopped_uri = None
        self._forget_resumed()
        self._volume_changed = self._unmuted = self._powered_on = self._coming_on = False
        self._user_volume = None
        self._resume = self._resume_source = None

    def _queue_to_resume(self) -> tuple[str, str, int] | None:
        """Return the queue, item and position in seconds the player plays, None for no music."""
        queue = self.mass.player_queues.get_active_queue(self.player_id)
        if queue is None or queue.state != PlaybackState.PLAYING or queue.current_item is None:
            return None
        item = queue.current_item
        position = 0 if item.media_type == MediaType.RADIO else int(queue.corrected_elapsed_time)
        return queue.queue_id, item.queue_item_id, position

    async def _wait_stopped(self) -> None:
        """Wait until the player reports that it plays no more, or is gone, but not for long."""
        done = asyncio.Event()

        def _check(_event: MassEvent | None = None) -> None:
            player = self.mass.players.get_player(self.player_id)
            if player is None or player.state.playback_state != PlaybackState.PLAYING:
                done.set()

        unsubscribe = self.mass.subscribe(_check, EventType.PLAYER_UPDATED, self.player_id)
        try:
            _check()
            with suppress(TimeoutError):
                async with asyncio.timeout(PLAYER_STOP_TIMEOUT_SECONDS):
                    await done.wait()
        finally:
            unsubscribe()

    def _player_playing(self) -> bool:
        """Return True while the player plays."""
        player = self.mass.players.get_player(self.player_id)
        return player is not None and player.state.playback_state == PlaybackState.PLAYING


def _signal_format(
    protocol: PlayerProtocol | None, sample_rate: int
) -> tuple[int, int, ContentType]:
    """
    Return the sample rate and bit depth to write a test signal at, and the codec to send it in.

    :param protocol: The protocol that plays the signal.
    :param sample_rate: The rate the signal was rendered at, kept when the player takes it.
    """
    if protocol is None:
        return sample_rate, 24, ContentType.FLAC
    codec = _signal_codec(protocol)
    formats = protocol.get_supported_sample_rates(codec)
    rates = {rate for rate, _ in formats}
    if sample_rate not in rates:
        sample_rate = max((rate for rate in rates if rate < sample_rate), default=min(rates))
    bit_depth = max(depth for rate, depth in formats if rate == sample_rate)
    return sample_rate, 24 if bit_depth >= 24 else 16, codec


def _signal_codec(protocol: PlayerProtocol) -> ContentType:
    """Return the codec of the protocol's playback quality, or one it plays that a signal can be."""
    if not protocol.uses_http_streaming:
        # a provider that takes PCM from the server, such as AirPlay, decodes the signal itself
        return ContentType.FLAC
    # a player that is told the PCM format over its own protocol plays a WAV header as noise
    codecs = [c for c in SIGNAL_CODECS if c != ContentType.WAV or protocol.reads_wav_header]
    if (codec := protocol.output_codec) in codecs:
        return codec
    playable = (playable_format.codec for playable_format in protocol.playable_formats)
    return next((codec for codec in playable if codec in codecs), ContentType.FLAC)
