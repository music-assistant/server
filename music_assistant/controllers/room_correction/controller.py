"""Core controller that measures a room with a phone and plays a correction on each player."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import secrets
import shutil
import zipfile
from collections import defaultdict
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiofiles
from aiohttp import web
from music_assistant_models.auth import Scope
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import ChannelLayout, ContentType, EventType, PlayerType
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidCommand,
    InvalidDataError,
    PlayerUnavailableError,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.room_correction import (
    RoomCorrectionCalibration,
    RoomCorrectionMode,
    RoomCorrectionProfile,
    RoomCorrectionSetting,
    RoomCorrectionSound,
    RoomCorrectionVariant,
)
from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

from music_assistant.constants import DEFAULT_STREAM_HEADERS
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_authenticated_user,
    get_current_user,
    has_player_access,
    has_scope,
    player_access_filter,
)
from music_assistant.controllers.webserver.helpers.ws_handshake import WebsocketHandshake
from music_assistant.helpers.api import api_command
from music_assistant.helpers.audio import get_mime_type, two_channel_output_mode
from music_assistant.helpers.datetime import LOCAL_TIMEZONE, from_utc_timestamp, utc_timestamp
from music_assistant.helpers.dsp import RoomCorrectionStage, VirtualBass
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.room_correction.calibration import CalibrationError, parse_calibration
from music_assistant.helpers.util import import_module_in_thread
from music_assistant.models.core_controller import CoreController

from .constants import (
    CALIBRATION_MAX_CHARS,
    CALIBRATION_NAME_MAX_CHARS,
    CALIBRATIONS_DIRNAME,
    CAPTURE_HEARTBEAT_SECONDS,
    CAPTURE_ROUTE,
    CORRECTION_FILENAME,
    EDITS_DIRNAME,
    ENDED_FILENAME,
    ENDED_STATES,
    EQUALIZER_APO_FILENAME,
    IDLE_CLOSE_SECONDS,
    PLAYING_SIGNAL_FILENAME,
    PROFILES_DIRNAME,
    PROFILES_ROUTE_PREFIX,
    QUIET_START_VOLUME,
    RECORDINGS_CHUNK_BYTES,
    RECORDINGS_ROUTE_PREFIX,
    RESULT_STATES,
    ROOM_CORRECTION_DIRNAME,
    ROOM_FORMAT_VERSION,
    SESSIONS_DIRNAME,
    SHUTDOWN_FILES_TIMEOUT,
    SHUTDOWN_RESTORE_TIMEOUT,
    SIGNAL_CODECS,
    SIGNAL_ROUTE_PREFIX,
    SPOTS_MAX,
    TEST_VOLUME_CAP,
    TRANSLATION_OWNER,
    UNSAVED_RECORDINGS_SECONDS,
    ErrorCode,
    SessionState,
    api_error,
    lost_command_as_error,
)
from .models import StoredCalibration, StoredRoom
from .profiles import PROFILE_ID_RE, ProfileStore, delete_folder, equalizer_apo, write_json

PRUNE_UNSAVED_TASK_ID = "room_correction_prune_unsaved"

if TYPE_CHECKING:
    from collections.abc import Buffer, Callable, Collection, Coroutine
    from logging import Logger

    from aiohttp.abc import AbstractStreamWriter
    from mashumaro import DataClassDictMixin
    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.event import MassEvent

    from music_assistant.mass import MusicAssistant

    from .capture import CaptureHandler
    from .engine import Engine
    from .models import ProfileDetails, StoredProfile
    from .session import RoomCorrectionSession

UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")
MEASURABLE_CHANNELS = ("FL", "FR", "ALL")
SENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


@dataclass
class PublishedSignal:
    """A test signal on the stream server."""

    token: str
    url: str
    path: str
    audio_format: AudioFormat
    # what the player is sent when it asks under an extension that names no codec
    codec: ContentType
    # the player is told the length of what it is sent, which takes encoding all of it first
    fixed_length: bool
    # resolves with the loop time a player was first sent the file
    fetched: asyncio.Future[float]
    # the play command returned, a request before that is the player looking at the file
    playing: bool = False

    def note_fetched(self) -> None:
        """Keep the time a player is first sent the signal."""
        if not self.fetched.done():
            self.fetched.set_result(asyncio.get_running_loop().time())


class RoomCorrectionController(CoreController):
    """Runs room correction sessions and keeps the profiles their results are stored as."""

    domain: str = "room_correction"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the controller."""
        super().__init__(mass)
        self.manifest.name = "Room correction"
        self.manifest.description = (
            "Measures a room with a phone and corrects how a player sounds in it."
        )
        self.manifest.icon = "tune-vertical"
        self.sessions: dict[str, RoomCorrectionSession] = {}
        # the engine is created on the first session, a test can put another in its place
        self.engine: Engine | None = None
        self._signals: dict[str, PublishedSignal] = {}
        # how long the last spot analysis took on this server, for the session progress
        self.spot_analysis_seconds: float | None = None
        self._capture_handshake = WebsocketHandshake(
            mass, self.logger.getChild("capture"), "capture client", logging.DEBUG
        )
        self._capture_handler: CaptureHandler | None = None
        self._unregister: list[Callable[[], None]] = []
        self._file_tasks: set[asyncio.Task[None]] = set()
        self.profiles = ProfileStore(os.path.join(self._storage_dir(), PROFILES_DIRNAME))
        # the sessions whose folder stays with its recordings, which the zip route serves
        self._kept_sessions: set[str] = set()
        # per player, keeps two commands from both finding no session of it and both opening one
        self._session_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # one analysis, combination or design at a time on the server, whatever the session
        self.engine_lock = asyncio.Lock()

    async def setup(self, config: CoreConfig) -> None:
        """Load the stored profiles and register the capture, download and test signal routes."""
        try:
            skipped = await self.profiles.load()
        except OSError as err:
            self.logger.warning("Could not read the room correction profiles: %s", err)
            every_profile_read = False
        else:
            for entry, reason in skipped.items():
                self.logger.warning(
                    "Skipping %s in the room correction profiles: %s", entry, reason
                )
            every_profile_read = not any(PROFILE_ID_RE.fullmatch(entry) for entry in skipped)
        await asyncio.to_thread(shutil.rmtree, self._edits_dir(), ignore_errors=True)
        await asyncio.to_thread(shutil.rmtree, self._sessions_dir(kept=False), ignore_errors=True)
        # a profile this server cannot read, such as one a newer version wrote, may own a folder
        if every_profile_read:
            try:
                failed = await asyncio.to_thread(
                    _delete_folders_without_profile,
                    self._sessions_dir(kept=True),
                    self.profiles.session_ids(),
                )
                self._log_undeleted_recordings(failed)
            except OSError:
                self.logger.exception("Could not delete the kept recordings without a profile")
        try:
            self._kept_sessions = await asyncio.to_thread(
                _folder_names, self._sessions_dir(kept=True)
            )
            await self._prune_unsaved()
        except OSError:
            self.logger.exception("Could not read the kept room correction recordings")
        self._unregister = [
            self.mass.webserver.register_dynamic_route(CAPTURE_ROUTE, self._handle_capture, "GET"),
            self.mass.webserver.register_dynamic_route(
                f"{RECORDINGS_ROUTE_PREFIX}/*", self._serve_recordings, "GET"
            ),
            self.mass.webserver.register_dynamic_route(
                f"{PROFILES_ROUTE_PREFIX}/*", self._serve_profile_file, "GET"
            ),
            self.mass.streams.register_dynamic_route(
                f"{SIGNAL_ROUTE_PREFIX}/*", self._serve_signal, "*"
            ),
            self.mass.subscribe(self._on_player_config_updated, EventType.PLAYER_CONFIG_UPDATED),
        ]

    async def close(self) -> None:
        """
        End every session, putting each player back as it was.

        Pending profile file changes get a while to finish before it returns.
        """
        for unregister in self._unregister:
            unregister()
        self._unregister = []
        for session in list(self.sessions.values()):
            try:
                async with asyncio.timeout(SHUTDOWN_RESTORE_TIMEOUT):
                    await self._end_session(session, resume_music=False)
            except TimeoutError:
                self.logger.warning(
                    "Could not restore player %s of session %s in time",
                    session.player_id,
                    session.session_id,
                )
            except Exception:
                self.logger.exception(
                    "Could not restore player %s of session %s",
                    session.player_id,
                    session.session_id,
                )
        if self._file_tasks:
            _, pending = await asyncio.wait(self._file_tasks, timeout=SHUTDOWN_FILES_TIMEOUT)
            if pending:
                self.logger.warning(
                    "Stopping before %d room correction profile file changes finished",
                    len(pending),
                )
        self.mass.cancel_timer(PRUNE_UNSAVED_TASK_ID)

    @api_command("room_correction/session/start", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def start_session(
        self,
        player_id: str,
        mode: RoomCorrectionMode = RoomCorrectionMode.SEAT,
        volume: int | None = None,
        replace: bool = False,
        mono: bool = False,
        keep_recordings: bool = False,
    ) -> SessionModel:
        """
        Start measuring a player.

        :param player_id: The player to measure.
        :param mode: Correct for one seat or for the whole room.
        :param volume: The volume the test signals play at, at most 50, by default the lowest.
            The volume step can raise it further.
        :param replace: End the session the player has, which is refused with `session_exists`
            otherwise.
        :param mono: Measure the player as one speaker even when its output is stereo.
        :param keep_recordings: Keep the recordings of the measurement once the session ends,
            to download them as a zip.
        """
        self._check_player_access(player_id)
        # scipy and the engine stay off the startup import graph and load off the event loop
        session_class: type[RoomCorrectionSession] = (
            await import_module_in_thread(".session", __package__)
        ).RoomCorrectionSession

        if (player := self.mass.players.get_player(player_id)) is None:
            raise PlayerUnavailableError(f"Player {player_id} is not available")
        if mode not in SPOTS_MAX:
            raise InvalidDataError(f"Invalid mode: {mode}")
        protocol = self.mass.players.get_fresh_start_protocol(player)
        stereo = (
            protocol is None
            or two_channel_output_mode(
                self.mass.streams.audio.get_output_channels(protocol, protocol.protocol_id)
            )
            == "stereo"
        )
        # the center and the subwoofer of a 1.1 player play both channels, so they are one speaker
        one_speaker = player.state.channel_layout == ChannelLayout.LAYOUT_1_1
        channels = ["FL", "FR"] if stereo and not mono and not one_speaker else ["ALL"]
        if player.state.volume_control == PLAYER_CONTROL_NONE:
            raise api_error(ActionUnavailable, ErrorCode.NO_VOLUME_CONTROL)
        state = player.state
        # the test signals and the previews reach the streams of one player that plays alone
        if (
            player.type == PlayerType.GROUP
            or state.synced_to
            or state.active_group
            or len(state.group_members) > 1
            or self._owner_id(player_id) != player_id
        ):
            raise api_error(ActionUnavailable, ErrorCode.GROUPED_PLAYER)
        if (reason := self.unavailable_reason(player_id)) is not None:
            raise api_error(ActionUnavailable, reason)
        _validate_volume(volume)
        volume = QUIET_START_VOLUME if volume is None else min(volume, TEST_VOLUME_CAP)
        async with self._session_locks[player_id]:
            existing = [s for s in self.sessions.values() if s.player_id == player_id]
            if not replace and (listed := [s for s in existing if _listed_session(s)]):
                raise api_error(
                    InvalidCommand, ErrorCode.SESSION_EXISTS, session_id=listed[0].session_id
                )
            for session in existing:
                await self._end_session(session, ErrorCode.REPLACED)
            session_id = secrets.token_hex(8)
            session_dir = os.path.join(self._sessions_dir(kept=keep_recordings), session_id)
            await asyncio.to_thread(os.makedirs, session_dir, exist_ok=True)
            if keep_recordings:
                self._kept_sessions.add(session_id)
            session = session_class(
                self,
                engine=await self._get_engine(),
                session_id=session_id,
                player_id=player_id,
                mode=mode,
                channels=channels,
                volume=volume,
                session_dir=session_dir,
                keep_recordings=keep_recordings,
            )
            self._add_session(session)
            session.hold_dsp_live()
        self.logger.info("Started room correction session %s for %s", session_id, player_id)
        model = session.snapshot()
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_SESSION_UPDATED, object_id=session_id, data=model
        )
        return model

    @api_command("room_correction/profiles/edit", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def edit_profile(self, profile_id: str) -> SessionModel:
        """
        Open a saved profile to change its sound, version or design options.

        Returns a session with its result, set to what the profile plays. Saving it changes the
        profile in place.

        :param profile_id: The profile to change.
        """
        session_class: type[RoomCorrectionSession] = (
            await import_module_in_thread(".session", __package__)
        ).RoomCorrectionSession
        profile = self._get_profile(profile_id)
        player_id = profile.player_id
        if self.mass.players.get_player(player_id) is None:
            raise PlayerUnavailableError(f"Player {player_id} is not available")
        if (reason := self.unavailable_reason(player_id)) is not None:
            raise api_error(ActionUnavailable, reason)
        room_path = Path(self.profiles.room_path(profile_id))
        room = await asyncio.to_thread(_read_stored, StoredRoom, room_path, self.logger)
        if (
            room is None
            or room.format_version != ROOM_FORMAT_VERSION
            or not _is_channel_list(room.channels)
        ):
            raise api_error(ActionUnavailable, ErrorCode.NOT_ADJUSTABLE)
        async with self._session_locks[player_id]:
            await self._replace_results(player_id)
            session_id = secrets.token_hex(8)
            session_dir = os.path.join(self._edits_dir(), session_id)
            await asyncio.to_thread(os.makedirs, session_dir, exist_ok=True)
            session = session_class(
                self,
                engine=await self._get_engine(),
                session_id=session_id,
                player_id=player_id,
                mode=(
                    RoomCorrectionMode.ROOM
                    if room.mode == RoomCorrectionMode.ROOM
                    else RoomCorrectionMode.SEAT
                ),
                channels=room.channels,
                # an edit session never plays test signals
                volume=0,
                session_dir=session_dir,
            )
            try:
                await self._open_in_session(session, profile, room)
            except BaseException as err:
                await asyncio.to_thread(shutil.rmtree, session_dir, ignore_errors=True)
                if not isinstance(err, ValueError):
                    raise
                self.logger.warning(
                    "Room correction profile %s cannot be changed: %s", profile_id, err
                )
                raise api_error(ActionUnavailable, ErrorCode.NOT_ADJUSTABLE) from err
            # known to the commands before any client hears of it
            self._add_session(session)
            session.hold_dsp_live()
            await session.show_profile()
        return session.snapshot()

    @api_command("room_correction/session/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_session(self, session_id: str) -> SessionModel:
        """Return a session."""
        return self._get_session(session_id, command=False).snapshot()

    @api_command("room_correction/session/list", required_scope=Scope.CONFIG_PLAYERS_READ)
    def list_sessions(self, player_id: str | None = None) -> list[SessionModel]:
        """
        Return the sessions that have not ended or been applied, unsaved results among them.

        Only the sessions of players the user may use are returned.

        :param player_id: Only return the sessions of this player.
        """
        user = get_current_user()
        return [
            session.snapshot()
            for session in self.sessions.values()
            if _listed_session(session)
            and (player_id is None or session.player_id == player_id)
            and self._may_use_player(user, session.player_id)
        ]

    @api_command("room_correction/session/measure", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def measure(self, session_id: str) -> SessionModel:
        """Start the next step of a session: the phone check first, then each spot."""
        session = self._get_session(session_id)
        session.measure()
        return session.snapshot()

    @api_command("room_correction/session/set_volume", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def set_volume(self, session_id: str, volume: int) -> SessionModel:
        """
        Change the volume the test signals play at, before the first spot is measured.

        The phone check runs again at the new volume.

        :param session_id: The session to change.
        :param volume: The new test volume, 1 to 100.
        """
        _validate_volume(volume)
        session = self._get_session(session_id)
        session.set_volume(volume)
        return session.snapshot()

    @api_command(
        "room_correction/session/set_calibration", required_scope=Scope.CONFIG_PLAYERS_WRITE
    )
    async def set_calibration(self, session_id: str, calibration_id: str | None) -> SessionModel:
        """
        Change the calibration of the session's microphone, before the first spot is kept.

        :param session_id: The session to change.
        :param calibration_id: The calibration to use, None for a microphone without one.
        """
        session = self._get_session(session_id)
        calibration = await self._load_calibration(calibration_id) if calibration_id else None
        session.set_calibration(calibration)
        return session.snapshot()

    @api_command("room_correction/calibration/add", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def add_calibration(self, name: str, text: str) -> RoomCorrectionCalibration:
        """
        Store a microphone calibration file for later measurements.

        :param name: The file name.
        :param text: The content of the file: a frequency in Hz and its dB on each line.
        """
        name = name[:CALIBRATION_NAME_MAX_CHARS]
        if len(text) > CALIBRATION_MAX_CHARS:
            raise api_error(InvalidDataError, ErrorCode.INVALID_CALIBRATION)
        try:
            curve = await asyncio.to_thread(parse_calibration, text)
        except CalibrationError as err:
            self.logger.debug("Refused calibration file %s: %s", name, err)
            raise api_error(InvalidDataError, ErrorCode.INVALID_CALIBRATION) from err
        calibration = StoredCalibration(
            calibration_id=secrets.token_hex(8),
            name=name,
            added_at=utc_timestamp(),
            curve=curve,
        )
        path = self._calibration_path(calibration.calibration_id)
        await asyncio.to_thread(os.makedirs, path.parent, exist_ok=True)
        await asyncio.to_thread(write_json, str(path), calibration.to_dict())
        await self._signal_calibrations()
        return calibration.to_model()

    @api_command("room_correction/calibration/list", required_scope=Scope.CONFIG_PLAYERS_READ)
    async def list_calibrations(self) -> list[RoomCorrectionCalibration]:
        """Return the stored microphone calibrations, newest first."""
        calibrations_dir = Path(self._storage_dir(), CALIBRATIONS_DIRNAME)
        calibrations = await asyncio.to_thread(_read_calibrations, calibrations_dir, self.logger)
        return [calibration.to_model() for calibration in calibrations]

    @api_command("room_correction/calibration/remove", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def remove_calibration(self, calibration_id: str) -> None:
        """Remove a stored microphone calibration, the sessions that used it keep their copy."""
        try:
            await asyncio.to_thread(self._calibration_path(calibration_id).unlink)
        except FileNotFoundError:
            return
        await self._signal_calibrations()

    @api_command("room_correction/session/level/start", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def start_level(self, session_id: str) -> SessionModel:
        """
        Play pink noise while the user sets the test volume, before the first spot.

        The noise stops after a minute, on level/stop, or when measure runs the phone check.

        :param session_id: The session to set the level for.
        """
        session = self._get_session(session_id)
        session.start_level()
        return session.snapshot()

    @api_command("room_correction/session/level/stop", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def stop_level(self, session_id: str) -> SessionModel:
        """Stop the pink noise of the live level step."""
        session = self._get_session(session_id)
        session.stop_level()
        return session.snapshot()

    @api_command("room_correction/session/measure_again", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def measure_again(self, session_id: str, index: int) -> SessionModel:
        """
        Measure a kept spot of a session again, its next measurement replaces the recording.

        :param session_id: The session.
        :param index: The kept spot.
        """
        session = self._get_session(session_id)
        session.measure_again(index)
        return session.snapshot()

    @api_command("room_correction/session/skip_spot", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def skip_spot(self, session_id: str) -> SessionModel:
        """Leave out the current spot of a session."""
        session = self._get_session(session_id)
        session.skip_spot()
        return session.snapshot()

    @api_command(
        "room_correction/session/continue_anyway", required_scope=Scope.CONFIG_PLAYERS_WRITE
    )
    def continue_anyway(self, session_id: str) -> SessionModel:
        """
        Go past a refused phone check or spot, keeping its recording.

        A refused spot is marked failed and left out of the result.

        :param session_id: The session to continue.
        """
        session = self._get_session(session_id)
        session.continue_anyway()
        return session.snapshot()

    @api_command("room_correction/session/finish", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    def finish_session(self, session_id: str) -> SessionModel:
        """Compute the result from the spots measured so far, at least one."""
        session = self._get_session(session_id)
        session.finish()
        return session.snapshot()

    @api_command("room_correction/session/cancel", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def cancel_session(self, session_id: str) -> None:
        """
        End a session that measures and put the player's volume, DSP and room correction back.

        A session that holds a result is refused: `session/discard` gives the result up.
        """
        session = self._get_session(session_id, ending=True)
        if session.state in RESULT_STATES:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        await self._end_session(session)

    @api_command("room_correction/session/discard", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def discard_session(self, session_id: str) -> None:
        """End a session in any state, an unsaved result included."""
        await self._end_session(self._get_session(session_id, ending=True))

    @api_command("room_correction/session/design", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def design(
        self,
        session_id: str,
        sound: RoomCorrectionSound | None = None,
        options: dict[str, bool] | None = None,
    ) -> SessionModel:
        """
        Change the sound setting and design options of a session's result.

        Returns once the selected version is designed, a running preview switches to it.

        :param session_id: The session whose result to change.
        :param sound: The sound setting, None to keep it.
        :param options: The design options to change, the others keep their value. An unknown
            one is refused.
        """
        session = self._get_session(session_id)
        await session.set_design(sound, options)
        return session.snapshot()

    @api_command("room_correction/session/preview", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def preview(
        self,
        session_id: str,
        variant: RoomCorrectionVariant | None,
        options: dict[str, bool] | None = None,
    ) -> SessionModel:
        """
        Let the player play with a version until the preview ends, without storing it.

        Every version plays at the level its saved profile gets, Off as loud as the selected one.

        :param session_id: The session whose result to preview.
        :param variant: The version, None to end the preview.
        :param options: Design options that differ from the result's for this preview only.
        """
        session = self._get_session(session_id)
        try:
            await session.set_preview(variant, options)
        finally:
            if variant is None:
                session.release_dsp_live()
        return session.snapshot()

    @api_command("room_correction/blind/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_blind(self, session_id: str) -> dict[str, Any] | None:
        """
        Return the blind block of a session, None when it has none.

        :param session_id: The session whose block to return.
        """
        return self._get_session(session_id, command=False).blind_state()

    @api_command("room_correction/blind/start", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def start_blind(
        self, session_id: str, sounds: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """
        Start a blind block that compares two sounds of a result, labelled 1 and 2 per trial.

        Returns the block once label 1 of the first trial is switched to. Neither the block nor
        the session tells which sound a label plays until the block ends.

        :param session_id: The session whose result to compare.
        :param sounds: The two sounds, each {"variant": str, "options": dict | None} with the
            design options that differ from the result's.
        """
        session = self._get_session(session_id)
        await session.start_blind(sounds)
        return session.blind_state()

    @api_command("room_correction/blind/play", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def play_blind(self, session_id: str, label: str) -> dict[str, Any] | None:
        """
        Switch the running blind trial to a label and return the block.

        Refused with `between_tracks` while the player plays the end of a track.

        :param session_id: The session that runs the block.
        :param label: "1" or "2".
        """
        session = self._get_session(session_id)
        await session.play_blind(label)
        return session.blind_state()

    @api_command("room_correction/blind/answer", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def answer_blind(self, session_id: str, answer: str) -> dict[str, Any] | None:
        """
        Answer the running blind trial and return the block, with its result after the last.

        Refused with `listen_longer` until each label played long enough after its switch, and
        with `between_tracks` while the player plays the end of a track. Neither counts it.

        :param session_id: The session that runs the block.
        :param answer: "1", "2" or "same".
        """
        session = self._get_session(session_id)
        await session.answer_blind(answer)
        return session.blind_state()

    @api_command("room_correction/blind/stop", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def stop_blind(self, session_id: str) -> dict[str, Any] | None:
        """
        Stop the blind block of a session and return it with its result.

        :param session_id: The session that runs the block.
        """
        session = self._get_session(session_id)
        await session.stop_blind()
        return session.blind_state()

    @api_command("room_correction/profiles/list", required_scope=Scope.CONFIG_PLAYERS_READ)
    def list_profiles(self, player_id: str) -> list[RoomCorrectionProfile]:
        """Return the room correction profiles of a player, newest first."""
        self._check_player_access(player_id)
        return [
            self._listed(profile)
            for profile in self.profiles.player_profiles(self._owner_id(player_id))
        ]

    @api_command("room_correction/profiles/save", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def save_profile(
        self,
        session_id: str,
        variant: RoomCorrectionVariant,
        name: str | None = None,
        options: dict[str, bool] | None = None,
    ) -> RoomCorrectionProfile:
        """
        Store a version of a session's result as a profile of its player and play it.

        The profile plays with the result's sound setting and design options, as loud as the
        version did in the preview. When playback fails to follow, the profile is stored and
        chosen all the same, its session ends and the error of the playback is raised.

        A session of `profiles/edit` changes its profile instead, which stays on or off as it
        was.

        :param session_id: The session whose result to store.
        :param variant: The version, `off` for no correction.
        :param name: The name, with the date added when the player has a profile of that name.
            Without one, a new profile is named after the mode and the day, and an edit session
            keeps the profile's name.
        :param options: Design options that differ from the result's, like in a preview.
        """
        session = self._get_session(session_id)
        name = (name or "").strip() or None
        if session.profile_id is not None:
            self._get_profile(session.profile_id)
        saved = await session.profile(variant, options)
        async with session.lock:
            if session.profile_id is not None:
                self._get_profile(session.profile_id)
            # the session may have ended while the version was designed
            if self.sessions.get(session_id) is not session:
                raise api_error(InvalidCommand, ErrorCode.UNKNOWN_SESSION)
            # the player may have gone under another leader while the version was designed
            self._check_player_access(session.player_id)
            if session.profile_id is not None:
                return await self._save_edit(session, session.profile_id, name, *saved)
            player_id = self._owner_id(session.player_id)
            name = name or self._default_name(player_id, session.mode)
            profile = await self.profiles.add(player_id, name, *saved)
            try:
                await session.end_preview_for_save()
                with lost_command_as_error():
                    await self._apply_setting(player_id, True, profile.profile_id)
            finally:
                # the profile is stored, so its session ends also when playback failed to follow
                await self._close_saved(session)
                if not session.keep_recordings:
                    await session.delete_folder()
                else:
                    await _remove_test_signal(session.session_dir)
                self._signal_profiles(player_id)
            return self._listed(profile)

    @api_command("room_correction/profiles/rename", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def rename_profile(self, profile_id: str, name: str) -> RoomCorrectionProfile:
        """
        Rename a profile, adding the date when its player has another profile of that name.

        :param profile_id: The profile to rename.
        :param name: The new name.
        """
        self._get_profile(profile_id)
        if not (name := name.strip()):
            raise InvalidDataError(
                "A room correction profile needs a name.",
                translation_key="profile_name_missing",
                translation_owner=TRANSLATION_OWNER,
            )
        try:
            renamed = await self.profiles.rename(profile_id, name)
        except KeyError as err:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE) from err
        player_id = renamed.player_id
        if self.get_room_correction(player_id).profile_id == profile_id:
            # the playback details of the streams that play the profile name it
            self.mass.streams.audio_processing.update_player_room_correction_name(
                player_id, renamed.name
            )
        self._signal_profiles(player_id)
        return self._listed(renamed)

    @api_command("room_correction/profiles/delete", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def delete_profile(self, profile_id: str) -> None:
        """
        Delete a profile and the recordings kept of its measurement once no profile uses them.

        Switches its player's room correction off when it plays the profile, and ends an edit
        that has it open with `unknown_profile`.

        :param profile_id: The profile to delete.
        """
        profile = self._get_profile(profile_id)
        player_id = profile.player_id
        setting = self.get_room_correction(player_id)
        # forgotten before anything is awaited, so no command chooses it again meanwhile
        self.profiles.forget([profile_id])
        edits = [session for session in self.sessions.values() if session.profile_id == profile_id]
        # playback follows the end of a preview, and restarts no second time for the setting
        previewed = any(session.preview is not None for session in edits)
        try:
            if setting.profile_id == profile_id:
                self._store_setting(player_id, False, None)
            for session in edits:
                await self._end_session(session, ErrorCode.UNKNOWN_PROFILE)
            if setting.profile_id == profile_id:
                await self.mass.config.follow_dsp_change(
                    player_id, plays_changed=setting.enabled and not previewed
                )
        finally:
            # also when playback failed to follow, else the profile is back after a restart
            await self._delete_profile_files([profile_id])
            await self._delete_kept_sessions(player_id, {profile.session_id})
            self._signal_profiles(player_id)

    @api_command("room_correction/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_room_correction(self, player_id: str) -> RoomCorrectionSetting:
        """Return whether a player's room correction plays and the profile it plays."""
        self._check_player_access(player_id)
        return self._reported_setting(self._owner_id(player_id))

    @api_command("room_correction/set", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def set_room_correction(
        self, player_id: str, enabled: bool, profile_id: str | None = None
    ) -> RoomCorrectionSetting:
        """
        Switch a player's room correction on or off and choose the profile it plays.

        Room correction plays whether the player's DSP is on or off.

        :param player_id: The player to change.
        :param enabled: Play the room correction.
        :param profile_id: One of the player's profiles, by default the one it has.
        """
        self._check_player_access(player_id)
        owner_id = self._owner_id(player_id)
        chosen = profile_id or self.get_room_correction(owner_id).profile_id
        profile = self.profiles.get(chosen)
        if (profile_id or enabled) and (profile is None or profile.player_id != owner_id):
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE)
        return await self._apply_setting(owner_id, enabled, chosen)

    def may_use_session(self, user: User | None, session: RoomCorrectionSession) -> bool:
        """
        Return whether a user may use a session, as its commands check.

        :param user: The user, None for an unauthenticated caller.
        :param session: The session.
        """
        return self._may_use_player(user, session.player_id)

    def unavailable_reason(self, player_id: str) -> ErrorCode | None:
        """
        Return why room correction cannot play on a player as it is set up now, None when it can.

        That is `multi_channel_output` while its own stream plays music in 5.1 or 7.1, whoever
        it plays with.

        :param player_id: The player.
        """
        if (player := self.mass.players.get_player(player_id)) is None:
            return None
        protocol = self.mass.players.get_fresh_start_protocol(player)
        # a stream of more than two channels plays without room correction
        if protocol is not None and protocol.layout_channel_count() is not None:
            return ErrorCode.MULTI_CHANNEL_OUTPUT
        return None

    def selected_profile(self, player_id: str) -> StoredProfile | None:
        """Return the profile chosen for the room correction of a player, also while it is off."""
        return self.profiles.get(self._setting(self._owner_id(player_id)).profile_id)

    def playing_profile(self, player_id: str) -> StoredProfile | None:
        """Return the profile the room correction of a player plays, None when it plays none."""
        if not self._setting(self._owner_id(player_id)).enabled:
            return None
        return self.selected_profile(player_id)

    def correction_stage(self, profile: StoredProfile) -> RoomCorrectionStage:
        """Return the DSP stage that plays a stored profile."""
        correction = profile.correction
        return RoomCorrectionStage(
            ir_path=self.profiles.correction_path(profile.profile_id),
            sample_rate=correction.sample_rate,
            channels=correction.channels,
            delay=correction.delay_samples,
            gain_db=profile.level_match_db,
            virtual_bass=(
                VirtualBass(profile.virtual_bass_cutoff_hz)
                if profile.virtual_bass_cutoff_hz
                else None
            ),
        )

    def remove_player_profiles(self, player_id: str) -> None:
        """Delete everything room correction stores of a removed player."""
        self.mass.config.remove(f"{ROOM_CORRECTION_DIRNAME}/{player_id}")
        removed = self.profiles.forget(
            [profile.profile_id for profile in self.profiles.player_profiles(player_id)]
        )
        self._run_file_task(
            self._forget_player_sessions(player_id, {profile.session_id for profile in removed})
        )
        if not removed:
            return
        self._run_file_task(self._delete_profile_files([profile.profile_id for profile in removed]))
        self._signal_profiles(player_id)

    def move_player_profiles(self, player_id: str, new_player_id: str) -> None:
        """
        Hand every profile of a player to the player it is merged into and end its sessions.

        Its setting follows when the other player has chosen no profile, and then plays there.

        :param player_id: The player that goes.
        :param new_player_id: The player that stays.
        """
        self._run_file_task(self._forget_player_sessions(player_id, set()))
        setting = self._setting(player_id)
        self.mass.config.remove(f"{ROOM_CORRECTION_DIRNAME}/{player_id}")
        if not (moved := self.profiles.move(player_id, new_player_id)):
            return
        for profile in moved:
            self._run_file_task(self.profiles.write(profile.profile_id))
        self._signal_profiles(player_id)
        self._signal_profiles(new_player_id)
        if setting.profile_id is None or self._setting(new_player_id).profile_id is not None:
            return
        self._store_setting(new_player_id, setting.enabled, setting.profile_id)
        if setting.enabled:
            self.mass.create_task(self.mass.config.follow_dsp_change(new_player_id))

    def publish_signal(
        self,
        protocol_id: str,
        path: str,
        audio_format: AudioFormat,
        codec: ContentType,
        fixed_length: bool = False,
    ) -> PublishedSignal:
        """
        Serve a WAV file to players on the stream server, until one was sent all of it to play.

        :param protocol_id: The protocol that plays the signal, by whose id in the URL some
            players tell a stream of the server.
        :param path: The WAV file.
        :param audio_format: The format of the file.
        :param codec: The codec the player streams in, which names the extension of the URL.
        :param fixed_length: Whether the player needs to know the length of what it is sent.
        """
        token = secrets.token_urlsafe(16)
        signal = self._signals[token] = PublishedSignal(
            token=token,
            url=(
                f"{self.mass.streams.base_url}{SIGNAL_ROUTE_PREFIX}"
                f"/{protocol_id}/{token}.{codec.value}"
            ),
            path=path,
            audio_format=audio_format,
            codec=codec,
            fixed_length=fixed_length,
            fetched=asyncio.get_running_loop().create_future(),
        )
        return signal

    def unpublish_signal(self, signal: PublishedSignal) -> None:
        """Stop serving a test signal published earlier."""
        self._signals.pop(signal.token, None)

    async def run_engine[T](
        self, call: Callable[[], T], started: Callable[[], None] | None = None
    ) -> T:
        """
        Run a call of the engine in a worker thread, one at a time on the server.

        A caller that is cancelled while its call runs leaves the turn taken until the thread
        is done, as nothing stops a thread.

        :param call: The blocking call.
        :param started: Called on the event loop once the call has its turn. What it raises
            gives the turn up.
        """
        running = False

        async def _in_turn() -> T:
            nonlocal running
            async with self.engine_lock:
                if started is not None:
                    started()
                running = True
                return await asyncio.to_thread(call)

        turn = self.mass.create_task(_in_turn(), log_exceptions=False)
        try:
            return await asyncio.shield(turn)
        except asyncio.CancelledError:
            if not running:
                turn.cancel()
            # nobody waits for what the call returns or raises any more
            turn.add_done_callback(lambda done: done.cancelled() or done.exception())
            raise

    async def _handle_capture(self, request: web.Request) -> web.WebSocketResponse:
        """Serve a capture client."""
        ws = web.WebSocketResponse(heartbeat=CAPTURE_HEARTBEAT_SECONDS)
        await ws.prepare(request)
        try:
            user = await self._capture_handshake.authenticate(
                request, ws, Scope.CONFIG_PLAYERS_WRITE, "Not allowed to change player settings"
            )
            if user is None:
                return ws
            # the module loads scipy, which a request without a login must not cause
            if self._capture_handler is None:
                module = await import_module_in_thread(".capture", __package__)
                # another client may have connected while the module loaded
                if self._capture_handler is None:
                    self._capture_handler = module.CaptureHandler(self, self._capture_handshake)
            await self._capture_handler.handle_client(request, ws, user)
        finally:
            if not ws.closed:
                await ws.close()
        return ws

    async def _serve_signal(self, request: web.Request) -> web.StreamResponse:
        """Serve a published test signal in the codec its extension names."""
        # some players ask for the url under another extension, Sonos for example under .aac
        token, _, extension = request.path.rpartition("/")[2].partition(".")
        if (signal := self._signals.get(token)) is None:
            raise web.HTTPNotFound
        sent = partial(self._signal_sent, token, signal.playing)
        if (codec := ContentType.try_parse(extension)) not in SIGNAL_CODECS:
            codec = signal.codec
        if codec == ContentType.WAV:
            if request.method == "GET":
                signal.note_fetched()
            return _SignalFile(signal.path, sent)
        response = web.StreamResponse(
            headers={**DEFAULT_STREAM_HEADERS, "Content-Type": get_mime_type(codec.value)}
        )
        if request.method != "GET":
            await response.prepare(request)
            return response
        stream = get_ffmpeg_stream(
            audio_input=signal.path,
            input_format=signal.audio_format,
            output_format=AudioFormat(
                content_type=codec,
                sample_rate=signal.audio_format.sample_rate,
                bit_depth=signal.audio_format.bit_depth,
                channels=signal.audio_format.channels,
            ),
        )
        async with aclosing(stream):
            encoded = bytearray()
            if signal.fixed_length:
                async for chunk in stream:
                    encoded += chunk
                response.content_length = len(encoded)
            signal.note_fetched()
            try:
                await response.prepare(request)
                if encoded:
                    await response.write(encoded)
                async for chunk in stream:
                    await response.write(chunk)
            except ConnectionError:
                return response
        sent()
        return response

    def _signal_sent(self, token: str, asked_to_play: bool) -> None:
        """
        Stop serving a test signal that a player was sent in full to play it.

        A player that asks again after that would play the start of the signal once more.

        :param token: The token of the signal.
        :param asked_to_play: Whether the request came after the play command returned. One
            that came before is the player looking at the file, also when it ends later.
        """
        if asked_to_play:
            self._signals.pop(token, None)

    async def _open_in_session(
        self, session: RoomCorrectionSession, profile: StoredProfile, room: StoredRoom
    ) -> None:
        """
        Open a profile in a new edit session, which no command reaches yet.

        :raises InvalidCommand: When the profile was deleted meanwhile, or its player removed.
        :raises PlayerUnavailableError: When its player was merged into another meanwhile.
        :raises ValueError: When the room cannot be designed from.
        """
        await session.open_profile(profile, room)
        if self._get_profile(profile.profile_id).player_id != session.player_id:
            raise PlayerUnavailableError(f"Player {session.player_id} is not available")

    async def _save_edit(
        self,
        session: RoomCorrectionSession,
        profile_id: str,
        name: str | None,
        details: ProfileDetails,
        correction: bytes,
        room: StoredRoom,
    ) -> RoomCorrectionProfile:
        """Store the result of an edit session in its profile and play it where it plays."""
        try:
            profile = await self.profiles.update(profile_id, details, correction, room, name)
        except KeyError as err:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE) from err
        player_id = profile.player_id
        try:
            previewed = session.preview is not None
            await session.end_preview_for_save()
            playing_profile = self.playing_profile(player_id)
            playing = playing_profile is not None and playing_profile.profile_id == profile_id
            if previewed or playing:
                with lost_command_as_error():
                    await self.mass.config.follow_dsp_change(player_id)
        finally:
            # the profile is changed, so its session ends also when playback failed to follow
            await self._close_saved(session)
            await asyncio.to_thread(shutil.rmtree, session.session_dir, ignore_errors=True)
            self._signal_profiles(player_id)
        return self._listed(profile)

    async def _close_saved(self, session: RoomCorrectionSession) -> None:
        """Close a session whose result was saved, so no command reaches it any more."""
        self.sessions.pop(session.session_id, None)
        self.mass.cancel_timer(_idle_task_id(session.session_id))
        await session.close_saved()
        await session.remove_previews()

    async def _end_session(
        self,
        session: RoomCorrectionSession,
        reason: ErrorCode | None = None,
        resume_music: bool = True,
    ) -> None:
        """
        Cancel a session and delete its folder, unless it keeps the recordings of its measurement.

        :param reason: Error code the cancelled session reports to its clients.
        :param resume_music: Resume the music that measuring stopped.
        """
        async with session.lock:
            # a save that held the lock has closed the session
            if self.sessions.pop(session.session_id, None) is None:
                return
            self.mass.cancel_timer(_idle_task_id(session.session_id))
            kept = session.keep_recordings and session.profile_id is None
            if kept:
                # marked first, so a player that is not given back in time at shutdown costs
                # no recordings
                try:
                    await asyncio.to_thread(
                        _mark_ended, session.session_dir, session.player_id, utc_timestamp()
                    )
                except OSError as err:
                    # the player and the microphone are let go of all the same
                    self.logger.error(
                        "Could not mark the kept recordings of session %s as ended, "
                        "a later start deletes them: %s",
                        session.session_id,
                        err,
                    )
            if session.state not in ENDED_STATES:
                session.error = reason
                await session.cancel(resume_music)
            await session.remove_previews()
            if session.profile_id is not None:
                await asyncio.to_thread(shutil.rmtree, session.session_dir, ignore_errors=True)
                return
            if kept:
                await _remove_test_signal(session.session_dir)
                await self._prune_unsaved()
                return
            self._kept_sessions.discard(session.session_id)
            await session.delete_folder()

    async def _forget_player_sessions(self, player_id: str, session_ids: set[str]) -> None:
        """
        End the sessions of a player that is gone and delete kept recordings.

        :param player_id: The player.
        :param session_ids: The measurements its removed profiles were saved from.
        """
        for session in [s for s in self.sessions.values() if s.player_id == player_id]:
            await self._end_session(session, resume_music=False)
        await self._delete_kept_sessions(player_id, session_ids)
        await self._prune_unsaved(removed_player_id=player_id)

    async def _delete_kept_sessions(self, player_id: str, session_ids: set[str]) -> None:
        """Delete the kept folders of measurements of a player that no profile uses."""
        for session_id in (session_ids & self._kept_sessions) - self.profiles.session_ids():
            folder = Path(self._sessions_dir(kept=True), session_id)
            try:
                await asyncio.to_thread(_delete_kept_folder, folder, player_id)
            except OSError as err:
                self._log_undeleted_recordings({session_id: str(err)})
            else:
                self._kept_sessions.discard(session_id)

    async def _prune_unsaved(self, removed_player_id: str | None = None) -> None:
        """
        Delete the kept measurements that ended without a saved profile, but the newest per player.

        Each goes after `UNSAVED_RECORDINGS_SECONDS`, checked again when the next one expires.

        :param removed_player_id: A removed player, whose measurements all go.
        """
        now = utc_timestamp()
        deleted, failed, next_expiry = await asyncio.to_thread(
            _prune_unsaved_folders,
            self._sessions_dir(kept=True),
            self.profiles.session_ids() | set(self.sessions),
            now,
            removed_player_id,
        )
        self._kept_sessions -= deleted
        self._log_undeleted_recordings(failed)
        if next_expiry is not None:
            self.mass.call_later(
                next_expiry - now, self._prune_unsaved, task_id=PRUNE_UNSAVED_TASK_ID
            )

    def _log_undeleted_recordings(self, failed: dict[str, str]) -> None:
        """Log each kept session whose folder is still there after its deletion, with the reason."""
        for session_id, reason in failed.items():
            self.logger.error(
                "Could not delete the kept recordings of session %s, trying again later: %s",
                session_id,
                reason,
            )

    async def _replace_results(self, player_id: str) -> None:
        """
        End the result sessions of a player, which an edited result replaces.

        :raises InvalidCommand: While the player measures or has an unsaved result.
        """
        earlier = [session for session in self.sessions.values() if session.player_id == player_id]
        if any(session.unsaved for session in earlier):
            raise api_error(InvalidCommand, ErrorCode.UNSAVED_RESULT)
        if any(session.state not in (*RESULT_STATES, *ENDED_STATES) for session in earlier):
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        for session in earlier:
            await self._end_session(session, ErrorCode.REPLACED)

    async def _get_engine(self) -> Engine:
        """Return the measurement engine, loaded when the first session needs it."""
        if self.engine is None:
            module = await import_module_in_thread(".engine", __package__)
            self.engine = module.RoomCorrectionEngine()
        return self.engine

    def _run_file_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """Change profile files in the background, finished before the server stops."""
        task = self.mass.create_task(coro)
        self._file_tasks.add(task)
        task.add_done_callback(self._file_tasks.discard)

    async def _delete_profile_files(self, profile_ids: list[str]) -> None:
        """Delete the folders of profiles, logging each one that stays and so comes back."""
        for profile_id, reason in (await self.profiles.delete_files(profile_ids)).items():
            self.logger.error(
                "Could not delete the files of room correction profile %s, "
                "it may be back after a restart: %s",
                profile_id,
                reason,
            )

    def _signal_profiles(self, player_id: str) -> None:
        """Send the profiles of a player to event subscribers."""
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_PROFILES_UPDATED,
            object_id=player_id,
            data=[self._listed(profile) for profile in self.profiles.player_profiles(player_id)],
        )

    async def _apply_setting(
        self, player_id: str, enabled: bool, profile_id: str | None
    ) -> RoomCorrectionSetting:
        """Store a player's room correction setting and play it as a DSP save plays."""
        before = self.playing_profile(player_id)
        setting = self._store_setting(player_id, enabled, profile_id)
        await self.mass.config.follow_dsp_change(
            player_id, plays_changed=self.playing_profile(player_id) is not before
        )
        return setting

    def _store_setting(
        self, player_id: str, enabled: bool, profile_id: str | None
    ) -> RoomCorrectionSetting:
        """Store a player's room correction setting and tell the clients."""
        self.mass.config.set(
            self._setting_key(player_id), {"enabled": enabled, "profile_id": profile_id}
        )
        setting = self._reported_setting(player_id)
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_SETTING_UPDATED, object_id=player_id, data=setting
        )
        return setting

    def _on_player_config_updated(self, event: MassEvent) -> None:
        """Send the setting of a player whose config was saved, as its output may have changed."""
        if event.object_id is None:
            return
        owner_id = self._owner_id(event.object_id)
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_SETTING_UPDATED,
            object_id=owner_id,
            data=self._reported_setting(owner_id),
        )

    def _setting(self, owner_id: str) -> RoomCorrectionSetting:
        """Return the stored setting of a player, off when its profile is not stored."""
        stored = self.mass.config.get(self._setting_key(owner_id))
        profile_id = stored.get("profile_id") if isinstance(stored, dict) else None
        if not isinstance(profile_id, str) or self.profiles.get(profile_id) is None:
            return RoomCorrectionSetting(player_id=owner_id)
        return RoomCorrectionSetting(
            player_id=owner_id, enabled=stored.get("enabled") is True, profile_id=profile_id
        )

    def _reported_setting(self, owner_id: str) -> RoomCorrectionSetting:
        """Return the setting of a player as the clients get it, with why it cannot play."""
        return replace(
            self._setting(owner_id), unavailable_reason=self.unavailable_reason(owner_id)
        )

    def _get_profile(self, profile_id: str) -> StoredProfile:
        """Return a stored profile, raising when it is unknown or its player is not the user's."""
        if (profile := self.profiles.get(profile_id)) is None:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE)
        self._check_player_access(profile.player_id)
        return profile

    def _default_name(self, player_id: str, mode: RoomCorrectionMode) -> str:
        """Return the name of a profile saved without one: its mode and day, with the time when taken."""
        moment = from_utc_timestamp(utc_timestamp()).astimezone(LOCAL_TIMEZONE)
        name = f"{mode.value.capitalize()}, {moment.day} {moment:%b}"
        taken = {profile.name for profile in self.profiles.player_profiles(player_id)}
        return name if name not in taken else f"{name}, {moment:%H:%M}"

    def _owner_id(self, player_id: str) -> str:
        """Return the player whose DSP config holds the room correction of a player."""
        return self.mass.config.get_player_dsp_config_id(player_id)

    def _check_player_access(self, player_id: str) -> None:
        """
        Check that the current user may use a player and the player that holds its correction.

        :param player_id: The player a command is about.
        :raises InsufficientPermissions: if the current user may not use either player.
        """
        self.mass.players.check_player_access(player_id)
        if (owner_id := self._owner_id(player_id)) != player_id:
            self.mass.players.check_player_access(owner_id)

    def _get_session(
        self, session_id: str, command: bool = True, ending: bool = False
    ) -> RoomCorrectionSession:
        """
        Return a session, raising when it is unknown or its player is not the user's.

        :param session_id: The session.
        :param command: Looked up for a command, which keeps the session from the idle close
            and the DSP of its player live.
        :param ending: Looked up to end the session, which only needs access to its own player,
            not to the leader it may be grouped under since.
        """
        if (session := self.sessions.get(session_id)) is None:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_SESSION)
        if ending:
            self.mass.players.check_player_access(session.player_id)
        else:
            self._check_player_access(session.player_id)
        if command:
            self._arm_idle_close(session_id)
            session.hold_dsp_live()
        return session

    def _add_session(self, session: RoomCorrectionSession) -> None:
        """Make a session known to the commands, closed once idle."""
        self.sessions[session.session_id] = session
        self._arm_idle_close(session.session_id)

    def _arm_idle_close(self, session_id: str) -> None:
        """Close a session once it got no command for `IDLE_CLOSE_SECONDS`."""
        self.mass.call_later(
            IDLE_CLOSE_SECONDS, self._idle_close, session_id, task_id=_idle_task_id(session_id)
        )

    async def _idle_close(self, session_id: str) -> None:
        """Close a session nobody sent a command for a long time, keeping an unsaved result."""
        if (session := self.sessions.get(session_id)) is None:
            return
        if session.unsaved:
            session.release_dsp_live()
            await session.end_preview()
            return
        self.logger.info("Closing idle room correction session %s", session_id)
        # nobody may be in the room any more to hear the music come back
        await self._end_session(session, ErrorCode.IDLE_CLOSED, resume_music=False)

    def _storage_dir(self) -> str:
        """Return the folder that holds the room correction files."""
        return os.path.join(self.mass.storage_path, ROOM_CORRECTION_DIRNAME)

    def _sessions_dir(self, kept: bool) -> str:
        """Return the folder of the session folders, in the storage for those kept, else the cache."""
        base = (
            self._storage_dir()
            if kept
            else os.path.join(self.mass.cache_path, ROOM_CORRECTION_DIRNAME)
        )
        return os.path.join(base, SESSIONS_DIRNAME)

    def _listed(self, profile: StoredProfile) -> RoomCorrectionProfile:
        """Return a profile as the API lists it, with what of it can be downloaded."""
        return RoomCorrectionProfile(
            profile_id=profile.profile_id,
            name=profile.name,
            created_at=profile.created_at,
            session_id=profile.session_id,
            variant=profile.variant,
            sound=profile.sound,
            options=profile.playing_options,
            equalizer_apo=equalizer_apo(profile) is not None,
            recordings_kept=profile.session_id in self._kept_sessions,
        )

    async def _serve_recordings(self, request: web.Request) -> web.StreamResponse:
        """Serve the recordings of a kept session as a zip, to a user who may change players."""
        if (refusal := await _refuse_download(request, Scope.CONFIG_PLAYERS_WRITE)) is not None:
            return refusal
        name = request.path.removeprefix(f"{RECORDINGS_ROUTE_PREFIX}/")
        session_id = name.removesuffix(".zip")
        session_dir = Path(self._sessions_dir(kept=True), session_id)
        if (
            not name.endswith(".zip")
            or not session_id.isalnum()
            or not await asyncio.to_thread(session_dir.is_dir)
        ):
            raise web.HTTPNotFound
        user = await get_authenticated_user(request)
        if not await self._may_download_recordings(user, session_id, session_dir):
            return web.Response(status=403, text="Not allowed to use this player")
        files = await asyncio.to_thread(_kept_files, session_dir)
        response = web.StreamResponse(
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": f'attachment; filename="room-correction-{session_id}.zip"',
            },
        )
        await response.prepare(request)
        # the archive goes out while it is written, so no copy of the recordings is made
        written = _ZipChunks()
        with zipfile.ZipFile(written, "w", zipfile.ZIP_STORED) as archive:
            for path in files:
                try:
                    file = await aiofiles.open(path, "rb")
                except FileNotFoundError:
                    # the session went on and gave the recording another name
                    continue
                try:
                    with archive.open(path.name, "w") as entry:
                        while chunk := await file.read(RECORDINGS_CHUNK_BYTES):
                            entry.write(chunk)
                            await response.write(written.take())
                finally:
                    await file.close()
        await response.write(written.take())
        return response

    async def _may_download_recordings(
        self, user: User | None, session_id: str, session_dir: Path
    ) -> bool:
        """
        Return whether a user may use every player a kept session folder belongs to.

        A folder of no known player goes only to a user who may use every player.

        :param user: The user who asks for the folder.
        :param session_id: The session the folder was kept of.
        :param session_dir: The folder.
        """
        if (session := self.sessions.get(session_id)) is not None:
            player_ids = {session.player_id}
        else:
            player_ids = self.profiles.session_player_ids(session_id)
        if not player_ids and (ended := await asyncio.to_thread(_read_ended, session_dir)):
            player_ids = {ended[0]}
        if not player_ids:
            return player_access_filter(user) is None
        return all(self._may_use_player(user, player_id) for player_id in player_ids)

    async def _serve_profile_file(self, request: web.Request) -> web.Response:
        """Serve the taps of a profile as WAV, or its bands as an Equalizer APO configuration."""
        if (refusal := await _refuse_download(request, Scope.CONFIG_PLAYERS_READ)) is not None:
            return refusal
        profile_id, _, name = request.path.removeprefix(f"{PROFILES_ROUTE_PREFIX}/").partition("/")
        if (profile := self.profiles.get(profile_id)) is None:
            raise web.HTTPNotFound
        if not self._may_use_player(await get_authenticated_user(request), profile.player_id):
            return web.Response(status=403, text="Not allowed to use this player")
        filename = UNSAFE_FILENAME_CHARS.sub("_", profile.name)
        if name == CORRECTION_FILENAME:
            path = self.profiles.correction_path(profile_id)
            return web.Response(
                body=await asyncio.to_thread(Path(path).read_bytes),
                content_type="audio/wav",
                headers={"Content-Disposition": f'attachment; filename="{filename}.wav"'},
            )
        if name == EQUALIZER_APO_FILENAME and (text := equalizer_apo(profile)) is not None:
            return web.Response(
                text=text,
                headers={"Content-Disposition": f'attachment; filename="{filename}.txt"'},
            )
        raise web.HTTPNotFound

    def _may_use_player(self, user: User | None, player_id: str) -> bool:
        """Return whether a user may use a player and the player that holds its correction."""
        return all(
            has_player_access(user, checked_id, self.mass.players.get_player(checked_id))
            for checked_id in {player_id, self._owner_id(player_id)}
        )

    def _edits_dir(self) -> str:
        """Return the folder the edit sessions keep their previews in."""
        return os.path.join(self.mass.cache_path, ROOM_CORRECTION_DIRNAME, EDITS_DIRNAME)

    def _calibration_path(self, calibration_id: str) -> Path:
        """Return the file of a stored calibration, raising when the id is not one."""
        if not calibration_id.isalnum():
            raise api_error(InvalidDataError, ErrorCode.INVALID_CALIBRATION)
        return Path(self._storage_dir(), CALIBRATIONS_DIRNAME, f"{calibration_id}.json")

    async def _signal_calibrations(self) -> None:
        """Send the stored calibrations to every client."""
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_CALIBRATIONS_UPDATED, data=await self.list_calibrations()
        )

    async def _load_calibration(self, calibration_id: str) -> StoredCalibration:
        """Return a stored calibration with its curve, raising when it is unknown."""
        path = self._calibration_path(calibration_id)
        calibration = await asyncio.to_thread(_read_stored, StoredCalibration, path, self.logger)
        if calibration is None:
            raise api_error(InvalidDataError, ErrorCode.INVALID_CALIBRATION)
        return calibration

    @staticmethod
    def _setting_key(player_id: str) -> str:
        """Return the config key of a player's room correction setting."""
        return f"{ROOM_CORRECTION_DIRNAME}/{player_id}/setting"


async def _refuse_download(request: web.Request, scope: Scope) -> web.Response | None:
    """Return the response that refuses a download to a user without the scope it needs."""
    if (user := await get_authenticated_user(request)) is None:
        return web.Response(
            status=401,
            text="Authentication required",
            headers={"WWW-Authenticate": 'Bearer realm="Music Assistant"'},
        )
    if not has_scope(user, scope):
        return web.Response(status=403, text="Not allowed to download this")
    return None


def _listed_session(session: RoomCorrectionSession) -> bool:
    """Return True for a session that has not ended or been applied."""
    return session.state not in (SessionState.APPLIED, *ENDED_STATES)


def _idle_task_id(session_id: str) -> str:
    """Return the id of the timer that closes an idle session."""
    return f"room_correction_idle_{session_id}"


def _folder_names(path: str) -> set[str]:
    """Return the names of the folders in a folder, none when it is missing (blocking)."""
    folder = Path(path)
    return (
        {child.name for child in folder.iterdir() if child.is_dir()} if folder.is_dir() else set()
    )


def _delete_folders_without_profile(sessions_dir: str, saved: Collection[str]) -> dict[str, str]:
    """
    Delete the kept session folders of measurements no profile was saved from (blocking).

    A measurement that ended without a saved profile stays, `_prune_unsaved_folders` handles it.

    :param sessions_dir: The folder of the session folders.
    :param saved: The measurements a profile was saved from, whose folders stay.
    :return: Why each session that is still there could not be deleted.
    """
    failed: dict[str, str] = {}
    folder = Path(sessions_dir)
    if not folder.is_dir():
        return failed
    for child in folder.iterdir():
        if child.is_dir() and child.name not in saved and _read_ended(child) is None:
            try:
                delete_folder(str(child))
            except OSError as err:
                failed[child.name] = str(err)
    return failed


def _delete_kept_folder(folder: Path, player_id: str) -> None:
    """
    Delete a kept session folder (blocking).

    :param folder: The folder.
    :param player_id: The player the session measured.
    :raises OSError: When a part of it is still there, which `_prune_unsaved_folders` deletes later.
    """
    try:
        delete_folder(str(folder))
    except OSError:
        # its mark may be gone already, and what is left never counts as the newest
        with suppress(OSError):
            _mark_ended(str(folder), player_id, 0.0)
        raise


def _mark_ended(session_dir: str, player_id: str, ended_at: float) -> None:
    """Mark a kept measurement that ended without a saved profile (blocking)."""
    write_json(
        os.path.join(session_dir, ENDED_FILENAME), {"player_id": player_id, "ended_at": ended_at}
    )


def _read_ended(session_dir: Path) -> tuple[str, float] | None:
    """Return the player and end time of a kept measurement that ended unsaved (blocking)."""
    try:
        ended = json_loads(Path(session_dir, ENDED_FILENAME).read_text())
    except OSError, ValueError:
        return None
    if not isinstance(ended, dict):
        return None
    player_id, ended_at = ended.get("player_id"), ended.get("ended_at")
    if not isinstance(player_id, str) or not isinstance(ended_at, int | float):
        return None
    return player_id, float(ended_at)


def _prune_unsaved_folders(
    sessions_dir: str, in_use: Collection[str], now: float, removed_player_id: str | None
) -> tuple[set[str], dict[str, str], float | None]:
    """
    Delete the kept measurements that ended unsaved, but the newest per player (blocking).

    One that recorded nothing goes too, and does not count as the newest.

    :param sessions_dir: The folder of the session folders.
    :param in_use: The sessions that are open or that a profile was saved from.
    :param now: The current time, epoch seconds.
    :param removed_player_id: A removed player, whose measurements all go.
    :return: The deleted sessions, why each one that is still there could not be deleted, and when
        the next one that stays expires.
    """
    folder = Path(sessions_dir)
    if not folder.is_dir():
        return set(), {}, None
    unsaved: list[tuple[float, str, Path]] = []
    for child in folder.iterdir():
        if child.is_dir() and child.name not in in_use and (ended := _read_ended(child)):
            unsaved.append((ended[1], ended[0], child))
    deleted: set[str] = set()
    failed: dict[str, str] = {}
    next_expiry: float | None = None
    players_kept: set[str] = set()
    for ended_at, player_id, child in sorted(unsaved, reverse=True):
        expires = ended_at + UNSAVED_RECORDINGS_SECONDS
        if (
            player_id in players_kept
            or player_id == removed_player_id
            or expires <= now
            or not any(child.glob("*.flac"))
        ):
            try:
                _delete_kept_folder(child, player_id)
                deleted.add(child.name)
            except OSError as err:
                failed[child.name] = str(err)
            continue
        players_kept.add(player_id)
        next_expiry = expires if next_expiry is None else min(next_expiry, expires)
    return deleted, failed, next_expiry


async def _remove_test_signal(session_dir: str) -> None:
    """Delete a test signal whose removal failed after its step, as it is no recording."""
    with suppress(OSError):
        await asyncio.to_thread(os.remove, os.path.join(session_dir, PLAYING_SIGNAL_FILENAME))


def _kept_files(session_dir: Path) -> list[Path]:
    """Return the recordings of a session and what was found in them, by name (blocking)."""
    return sorted(
        path
        for path in session_dir.iterdir()
        if path.suffix in (".flac", ".json") and path.name != ENDED_FILENAME
    )


class _ZipChunks(io.RawIOBase):
    """What a zip archive wrote since it was last taken, for a response to send on."""

    def __init__(self) -> None:
        """Initialize it empty."""
        self._chunks: list[bytes] = []

    def writable(self) -> bool:
        """Return True, the archive writes here."""
        return True

    def write(self, data: Buffer, /) -> int:
        """Keep what the archive writes."""
        self._chunks.append(bytes(data))
        return len(self._chunks[-1])

    def take(self) -> bytes:
        """Return what was written since the last call."""
        data = b"".join(self._chunks)
        self._chunks = []
        return data


class _SignalFile(web.FileResponse):
    """A served file that tells once a request was sent all of it."""

    def __init__(self, path: str, on_sent: Callable[[], object]) -> None:
        """
        Initialize the response.

        :param path: The WAV file.
        :param on_sent: Called once a request was sent the whole file.
        """
        super().__init__(path, headers={"Content-Type": "audio/wav"})
        self._on_sent = on_sent

    async def prepare(self, request: web.BaseRequest) -> AbstractStreamWriter | None:
        """Send the file, or the range of it the request asks for."""
        writer = await super().prepare(request)
        sent = SENT_RANGE.fullmatch(self.headers.get("Content-Range", ""))
        whole = self.status == 200 or (
            sent is not None and int(sent[1]) == 0 and int(sent[2]) + 1 == int(sent[3])
        )
        if request.method == "GET" and whole:
            self._on_sent()
        return writer


def _validate_volume(volume: int | None) -> None:
    """Raise when a test volume is given but is not a volume from 1 to 100."""
    if volume is not None and (not isinstance(volume, int) or not 1 <= volume <= 100):
        raise InvalidDataError(f"Invalid volume: {volume}")


def _is_channel_list(channels: list[str]) -> bool:
    """Return True for a list of speakers a session can measure."""
    return bool(channels) and all(channel in MEASURABLE_CHANNELS for channel in channels)


def _read_stored[T: DataClassDictMixin](cls: type[T], path: Path, logger: Logger) -> T | None:
    """Return the stored data in a file, None when it is missing or unreadable (blocking)."""
    try:
        return cls.from_dict(json_loads(path.read_text()))
    except FileNotFoundError:
        return None
    except (OSError, LookupError, ValueError) as err:
        logger.warning("Cannot read %s: %s", path, err)
        return None


def _read_calibrations(calibrations_dir: Path, logger: Logger) -> list[StoredCalibration]:
    """Return the stored calibrations, newest first (blocking)."""
    calibrations = [
        calibration
        for path in calibrations_dir.glob("*.json")
        if (calibration := _read_stored(StoredCalibration, path, logger)) is not None
    ]
    return sorted(calibrations, key=lambda item: item.added_at, reverse=True)
