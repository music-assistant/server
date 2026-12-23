"""Constants for the room correction controller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.room_correction import (
    RoomCorrectionCapturePlatform,
    RoomCorrectionErrorCode,
    RoomCorrectionState,
)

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

# the client pushes microphone audio here, on the authenticated webserver
CAPTURE_ROUTE: Final = "/room_correction/capture"
# the files of a profile are downloaded here, on the authenticated webserver
PROFILES_ROUTE_PREFIX: Final = "/room_correction/profiles"
EQUALIZER_APO_FILENAME: Final = "equalizer_apo.txt"
# how long a stopping server waits for the pending profile file changes
SHUTDOWN_FILES_TIMEOUT: Final = 10.0

ANALYSIS_SAMPLE_RATE: Final = 48000
MIN_CAPTURE_SAMPLE_RATE: Final = 8000
# a recording is analyzed at 48 kHz, a higher rate would only make the ring larger
MAX_CAPTURE_SAMPLE_RATE: Final = ANALYSIS_SAMPLE_RATE
CAPTURE_FORMATS: Final = ("f32le", "s16le", "s24le")
CAPTURE_PLATFORMS: Final = (
    RoomCorrectionCapturePlatform.ANDROID,
    RoomCorrectionCapturePlatform.IOS,
    RoomCorrectionCapturePlatform.DESKTOP,
)
CAPTURE_HEARTBEAT_SECONDS: Final = 25.0
# the longest recording a step cuts: the sweeps of a seat in a noisy room, about 80 s, with
# their lead-in and the tail of a player that starts late
CAPTURE_RING_SECONDS: Final = 120.0
# the clients that capture at a time on the server, each holds a ring of audio
CAPTURE_MAX_CLIENTS: Final = 4
# how much of what a rejected client sent is quoted in the reason and the log
CAPTURE_REASON_MAX_CHARS: Final = 200
# frames older than this no longer anchor the mapping of server time to samples, and no more
# than this many do, however small the frames of a client are
CAPTURE_ANCHOR_WINDOW_SECONDS: Final = 10.0
CAPTURE_ANCHORS_MAX: Final = 2000
# what the session keeps of the device model a client reports
CAPTURE_MODEL_MAX_CHARS: Final = 64
# a timestamped frame this much later than expected has a gap filled with silence
CAPTURE_GAP_MIN_SECONDS: Final = 0.005
# share of each smaller timestamp offset the expected time follows, to track jitter and drift
CAPTURE_TIMESTAMP_FOLLOW: Final = 0.05
# a recording gives up once no audio arrived from its client for this long
CAPTURE_WAIT_TIMEOUT: Final = 10.0
LEVEL_MESSAGES_PER_SECOND: Final = 10
LEVEL_METER_INTERVAL_SECONDS: Final = 1.0

# a session that gets no command for this long is closed
IDLE_CLOSE_SECONDS: Final = 30 * 60


SessionState = RoomCorrectionState


ENDED_STATES: Final = (SessionState.FAILED, SessionState.CANCELLED)
# states in which nothing runs and the next measure command may start a step
IDLE_STATES: Final = (SessionState.READY, SessionState.SPOT_DONE)
RESULT_STATES: Final = (SessionState.RESULT, SessionState.APPLIED)


ErrorCode = RoomCorrectionErrorCode

TRANSLATION_OWNER: Final = "core.room_correction"
# the English message of each error a command raises, translated under "errors" in strings.json
ERROR_MESSAGES: Final[dict[ErrorCode, str]] = {
    ErrorCode.UNKNOWN_PROFILE: "This room correction profile does not exist.",
    ErrorCode.GROUPED_PLAYER: (
        "Ungroup the player first, room correction works on a player that plays alone."
    ),
    ErrorCode.UNKNOWN_SESSION: "This measurement does not exist.",
    ErrorCode.SESSION_EXISTS: "This player already has a room correction measurement.",
}


def api_error(
    error_type: type[MusicAssistantError], code: ErrorCode, **data: Any
) -> MusicAssistantError:
    """Return a translated command error with the error code and more data in its data."""
    return error_type(
        ERROR_MESSAGES[code],
        translation_key=code.value,
        translation_owner=TRANSLATION_OWNER,
        data={"code": code.value, **data},
    )
