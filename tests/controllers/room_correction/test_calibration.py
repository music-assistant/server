"""Tests for the microphone calibration files of room correction."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidCommand, InvalidDataError
from music_assistant_models.room_correction import RoomCorrectionCalibration

from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction.constants import (
    CALIBRATION_MAX_CHARS,
    ERROR_MESSAGES,
    ErrorCode,
)
from music_assistant.helpers.room_correction.calibration import parse_calibration
from tests.controllers.room_correction.common import measure_step, measure_to_result, start_session

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant

CALIBRATION = [(20.0 * 2**k, 0.5 * k) for k in range(10)]


CALIBRATION_TEXT = "\n".join(f"{freq}\t{db}" for freq, db in CALIBRATION)


async def test_measurement_uses_the_session_copy_of_the_calibration(
    controller: RoomCorrectionController,
) -> None:
    """A session keeps the calibration it was given, also after the stored one is removed."""
    added = await controller.add_calibration("7023270_90deg.txt", CALIBRATION_TEXT)
    session = await start_session(controller)
    await controller.set_calibration(session.session_id, added.calibration_id)
    await controller.remove_calibration(added.calibration_id)

    await measure_to_result(session)

    data = controller.get_session(session.session_id)
    assert data.calibration == RoomCorrectionCalibration(
        calibration_id=added.calibration_id, name="7023270_90deg.txt"
    )
    assert controller.engine.calibrations == [CALIBRATION]  # type: ignore[union-attr]


async def test_every_client_hears_of_an_added_or_removed_calibration(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Adding or removing a calibration sends the stored list, removing an unknown one nothing."""
    sent: list[list[RoomCorrectionCalibration]] = []
    mass.subscribe(
        lambda event: sent.append(event.data), EventType.ROOM_CORRECTION_CALIBRATIONS_UPDATED
    )

    added = await controller.add_calibration("mic.txt", CALIBRATION_TEXT)
    await controller.remove_calibration(added.calibration_id)
    await controller.remove_calibration(added.calibration_id)

    assert sent == [[added], []]


async def test_unusable_calibration_file_is_refused_with_its_code(
    controller: RoomCorrectionController,
) -> None:
    """A file that is not a calibration is refused with a code the UI has a text for."""
    with pytest.raises(InvalidDataError) as err:
        await controller.add_calibration("mic.swmic", "\x00\x8f\x12binary")

    assert err.value.data == {"code": "invalid_calibration"}


@pytest.mark.parametrize("calibration_id", ["0123abcd", "../profiles"])
async def test_unknown_calibration_is_refused_with_its_code(
    controller: RoomCorrectionController, calibration_id: str
) -> None:
    """A calibration id that names no stored calibration is refused with a code."""
    session = await start_session(controller)

    with pytest.raises(InvalidDataError) as err:
        await controller.set_calibration(session.session_id, calibration_id)

    assert err.value.data == {"code": "invalid_calibration"}


async def test_unreadable_stored_calibration_is_left_out_with_a_warning(
    controller: RoomCorrectionController, caplog: pytest.LogCaptureFixture
) -> None:
    """A stored calibration that does not read back is left out of the list and logged."""
    added = await controller.add_calibration("7023270_90deg.txt", CALIBRATION_TEXT)
    broken = controller._calibration_path(added.calibration_id).with_name("0123abcd.json")
    broken.write_text("{")

    assert await controller.list_calibrations() == [added]
    assert f"Cannot read {broken}" in caplog.text


async def test_calibration_changes_only_until_a_spot_is_kept(
    controller: RoomCorrectionController,
) -> None:
    """The wizard may pick the microphone after the start, but not once a spot was measured."""
    added = await controller.add_calibration("umik.txt", CALIBRATION_TEXT)
    session = await start_session(controller)
    await controller.set_calibration(session.session_id, added.calibration_id)
    await measure_step(session)
    await measure_step(session)

    with pytest.raises(InvalidCommand):
        await controller.set_calibration(session.session_id, None)
    assert session.snapshot().calibration == added


async def test_calibration_file_is_bounded_and_read_off_the_event_loop(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A huge file is refused unread, a long name is cut and parsing does not hold up the loop."""
    threads: list[threading.Thread] = []

    def _parse(text: str) -> Any:
        threads.append(threading.current_thread())
        return parse_calibration(text)

    monkeypatch.setattr(controller_module, "parse_calibration", _parse)

    with pytest.raises(InvalidDataError, match=ERROR_MESSAGES[ErrorCode.INVALID_CALIBRATION]):
        await controller.add_calibration("mic.txt", CALIBRATION_TEXT + "\n" * CALIBRATION_MAX_CHARS)
    refused_unread = not threads
    stored = await controller.add_calibration("m" * 300, CALIBRATION_TEXT)

    assert refused_unread
    assert len(stored.name) == 100
    assert threads[0] is not threading.main_thread()
