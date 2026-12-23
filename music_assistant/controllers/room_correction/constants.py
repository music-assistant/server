"""Constants for the room correction controller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from music_assistant_models.room_correction import RoomCorrectionErrorCode

if TYPE_CHECKING:
    from music_assistant_models.errors import MusicAssistantError

ROOM_CORRECTION_DIRNAME: Final = "room_correction"
PROFILES_DIRNAME: Final = "profiles"
PROFILE_FILENAME: Final = "profile.json"
# the taps a profile plays, at the rate they were designed at
CORRECTION_FILENAME: Final = "correction.wav"
# afir reads no impulse response above 30 s, and a design writes far shorter taps
CORRECTION_MAX_S: Final = 20.0
# the room a profile can be designed again from
ROOM_FILENAME: Final = "room.json"
PROFILE_FORMAT_VERSION: Final = 1

# the files of a profile are downloaded here, on the authenticated webserver
PROFILES_ROUTE_PREFIX: Final = "/room_correction/profiles"
EQUALIZER_APO_FILENAME: Final = "equalizer_apo.txt"
# how long a stopping server waits for the pending profile file changes
SHUTDOWN_FILES_TIMEOUT: Final = 10.0


ErrorCode = RoomCorrectionErrorCode

TRANSLATION_OWNER: Final = "core.room_correction"
# the English message of each error a command raises, translated under "errors" in strings.json
ERROR_MESSAGES: Final[dict[ErrorCode, str]] = {
    ErrorCode.UNKNOWN_PROFILE: "This room correction profile does not exist.",
}


def api_error(error_type: type[MusicAssistantError], code: ErrorCode) -> MusicAssistantError:
    """Return a command error with a translated message and the error code in its data."""
    return error_type(
        ERROR_MESSAGES[code],
        translation_key=code.value,
        translation_owner=TRANSLATION_OWNER,
        data={"code": code.value},
    )
