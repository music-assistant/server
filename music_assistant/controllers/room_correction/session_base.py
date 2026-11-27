"""A room correction session: its state, its capture client and the events that tell of both."""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidCommand
from music_assistant_models.room_correction import RoomCorrectionCapture, RoomCorrectionMode
from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

from music_assistant.helpers.datetime import utc_timestamp

from .constants import IDLE_STATES, ErrorCode, SessionState, api_error

if TYPE_CHECKING:
    from .capture import CaptureConnection
    from .controller import RoomCorrectionController


class StepError(Exception):
    """A measurement step that could not complete and can be measured again."""

    def __init__(self, code: ErrorCode) -> None:
        """Initialize the error with the code the session reports."""
        super().__init__(code)
        self.code = code


class SessionBase:
    """What every room correction session is: a player, a state, a capture client and its events."""

    def __init__(
        self,
        controller: RoomCorrectionController,
        *,
        session_id: str,
        player_id: str,
        mode: RoomCorrectionMode,
        session_dir: str,
    ) -> None:
        """
        Initialize the session.

        :param controller: The room correction controller.
        :param session_id: Unique id of the session.
        :param player_id: The player of the session.
        :param mode: Measure for one seat or for the whole room.
        :param session_dir: Folder that receives what the session stores.
        """
        self.controller = controller
        self.mass = controller.mass
        self.logger = controller.logger.getChild("session")
        self.session_id = session_id
        self.player_id = player_id
        self.mode = mode
        self.session_dir = session_dir
        self.started_at = utc_timestamp()
        self.state = SessionState.WAITING_FOR_MIC
        self.error: ErrorCode | None = None
        self.capture: CaptureConnection | None = None
        # what the session shows of a capture client that is gone
        self._last_capture: RoomCorrectionCapture | None = None
        # held while the session is saved or ended, so that only one of the two happens
        self.lock = asyncio.Lock()

    def snapshot(self) -> SessionModel:
        """Return the session as the API sends it."""
        return SessionModel(
            session_id=self.session_id,
            player_id=self.player_id,
            mode=self.mode,
            channels=[],
            state=self.state,
            capture=self._capture_snapshot(),
            started_at=self.started_at,
            error=self.error,
        )

    async def attach_capture(self, connection: CaptureConnection) -> None:
        """Make a newly connected capture client the session's microphone."""
        previous = self.capture
        self.capture = connection
        connection.on_level = self._notify
        if previous is not None and previous.connected:
            previous.disconnect()
            await previous.close()
        if self.state == SessionState.WAITING_FOR_MIC:
            self._set_state(self._idle_state())
        else:
            self._notify()

    async def detach_capture(self, connection: CaptureConnection) -> None:
        """Handle a capture client that disconnected."""
        connection.disconnect()
        if connection is not self.capture:
            return
        if self.state in IDLE_STATES:
            self._set_state(SessionState.WAITING_FOR_MIC)
        else:
            self._notify()

    async def delete_folder(self) -> None:
        """Delete the session folder."""
        await asyncio.to_thread(shutil.rmtree, self.session_dir, ignore_errors=True)

    async def cancel(self) -> None:
        """End the session."""
        self._set_state(SessionState.CANCELLED)
        await self._end_capture({"type": "done"})

    @property
    def _capture_connected(self) -> bool:
        return self.capture is not None and self.capture.connected

    def _capture_snapshot(self) -> RoomCorrectionCapture | None:
        """Return the capture client, or the last one, shown as disconnected."""
        if self.capture is not None:
            return self.capture.snapshot()
        if self._last_capture is None:
            return None
        return replace(self._last_capture, connected=False, level_dbfs=None)

    def _idle_state(self) -> SessionState:
        """Return the state to wait in for the next command."""
        return SessionState.READY if self._capture_connected else SessionState.WAITING_FOR_MIC

    def _require_state(self, states: tuple[SessionState, ...]) -> None:
        """Raise when the session is not in one of the given states."""
        if self.state not in states:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)

    async def _end_capture(self, message: dict[str, Any]) -> None:
        """Tell the capture client that measuring is over, close it and let go of its audio."""
        await self._send_capture(message)
        if (capture := self.capture) is None:
            return
        self._last_capture = capture.snapshot()
        self.capture = None
        capture.disconnect()
        await capture.close()

    def _set_state(self, state: SessionState) -> None:
        """Move to a state and tell everyone who follows the session."""
        self.state = state
        self._notify()

    def _notify(self) -> None:
        """Send the session to event subscribers and the capture client."""
        model = self.snapshot()
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_SESSION_UPDATED,
            object_id=self.session_id,
            data=model,
        )
        data = model.to_dict()
        self.mass.create_task(self._send_capture({"type": "session", "session": data}))

    async def _send_capture(self, message: dict[str, Any]) -> None:
        """Send a message to the capture client, when one is connected."""
        if self.capture is not None and self._capture_connected:
            await self.capture.send(message)
