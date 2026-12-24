"""Constants for the room correction controller."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import ContentType
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.room_correction import (
    RoomCorrectionCapturePlatform,
    RoomCorrectionErrorCode,
    RoomCorrectionMode,
    RoomCorrectionSpotHint,
    RoomCorrectionState,
    RoomCorrectionVariant,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.errors import MusicAssistantError

ROOM_CORRECTION_DIRNAME: Final = "room_correction"
SESSIONS_DIRNAME: Final = "sessions"
CALIBRATIONS_DIRNAME: Final = "calibrations"
PROFILES_DIRNAME: Final = "profiles"
PROFILE_FILENAME: Final = "profile.json"
# the taps a profile plays, at the rate they were designed at
CORRECTION_FILENAME: Final = "correction.wav"
# afir reads no impulse response above 30 s, and a design writes far shorter taps
CORRECTION_MAX_S: Final = 20.0
# the room a profile can be designed again from
ROOM_FILENAME: Final = "room.json"
ROOM_FORMAT_VERSION: Final = 1
PROFILE_FORMAT_VERSION: Final = 1
# edit sessions design and preview in a folder of their own under the cache
EDITS_DIRNAME: Final = "edits"
# a calibration file with a point per Hz stays far below this
CALIBRATION_MAX_CHARS: Final = 1_000_000
CALIBRATION_NAME_MAX_CHARS: Final = 100

# the client pushes microphone audio here, on the authenticated webserver
CAPTURE_ROUTE: Final = "/room_correction/capture"
# kept sessions are downloaded as a zip here, on the authenticated webserver
RECORDINGS_ROUTE_PREFIX: Final = "/room_correction/sessions"
RECORDINGS_CHUNK_BYTES: Final = 1 << 20
# the test signal a measurement plays, kept in its session folder while it plays
PLAYING_SIGNAL_FILENAME: Final = "playing.wav"
# a kept measurement that ended without a saved profile stays this long, the newest per player
UNSAVED_RECORDINGS_SECONDS: Final = 7 * 24 * 3600
# names the player of such a measurement and when it ended
ENDED_FILENAME: Final = "ended.json"
# the files of a profile are downloaded here, on the authenticated webserver
PROFILES_ROUTE_PREFIX: Final = "/room_correction/profiles"
EQUALIZER_APO_FILENAME: Final = "equalizer_apo.txt"
# how long a stopping server waits for the pending profile file changes
SHUTDOWN_FILES_TIMEOUT: Final = 10.0
# test signals are served from the stream server, which players can reach without credentials
SIGNAL_ROUTE_PREFIX: Final = "/room_correction"
# the codecs the server sends a test signal in
SIGNAL_CODECS: Final = (ContentType.FLAC, ContentType.WAV, ContentType.MP3, ContentType.AAC)

ANALYSIS_SAMPLE_RATE: Final = 48000
# the design option that plays virtual bass, which the models do not name
VIRTUAL_BASS_OPTION: Final = "virtual_bass"
# virtual bass is for speakers that play down to the first at best, its cutoff is at most the last
VIRTUAL_BASS_CUTOFF_HZ: Final = (80.0, 250.0)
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

# silence served ahead of every test signal
SIGNAL_LEAD_IN_SECONDS: Final = 1.0
# how long the player may take to report it stopped before it gets its volume back
PLAYER_STOP_TIMEOUT_SECONDS: Final = 3.0
# how long a player whose switch on was cut short may take to report it on, to be switched off
PLAYER_POWER_ON_TIMEOUT_SECONDS: Final = 4.0
# how long a player that plays again after a stop does so before it counts as someone else's
# playback, as a late report may name it playing once more
RESUMED_CHECK_SECONDS: Final = 2.0
# the seat's quieter sweep plays this many volume steps under the test volume, set this long
# into the silence before it, and the player may take this long to report the new volume
LEVEL_CHECK_VOLUME_STEPS: Final = 10
LEVEL_CHECK_VOLUME_AT_SECONDS: Final = 1.0
LEVEL_CHECK_SETTLE_SECONDS: Final = 1.5
# a session starts quiet, the user raises the volume on the volume step
QUIET_START_VOLUME: Final = 1
# the highest test volume a session starts with, the volume step may go higher
TEST_VOLUME_CAP: Final = 50
# the phone check calls the test volume too loud when it turned the sweeps down at least this much
VOLUME_LOWER_ADVICE_DB: Final = 12.0
# until a recording told how long the player takes to start, the recording runs on for as long
# as the analysis searches for the signal: a player may start 10.5 s late, which is that search
# less the head margin and the lead-in
SIGNAL_TAIL_SECONDS: Final = 12.0
# once recordings told how long the player takes to start, the recording covers that and this
SIGNAL_TAIL_AFTER_DELAY_SECONDS: Final = 1.0
# how long the recording waits for the player to ask for the signal before it starts anyway
SIGNAL_FETCH_WAIT_SECONDS: Final = 5.0
SIGNAL_HEAD_MARGIN_SECONDS: Final = 0.5
QUIET_CHECK_SECONDS: Final = 3.0
# the live level step: pink noise plays while the user sets the test volume
LIVE_LEVEL_SECONDS: Final = 60.0
LIVE_LEVEL_FLOOR_SECONDS: Final = 1.5
# the room is sampled this long into the lead-in silence, after the player stopped what it played
LIVE_LEVEL_FLOOR_OFFSET_SECONDS: Final = 1.0
LIVE_LEVEL_LEAD_IN_SECONDS: Final = 3.0
LIVE_LEVEL_WINDOW_SECONDS: Final = 1.0
LIVE_LEVEL_UPDATE_SECONDS: Final = 0.5
SHUTDOWN_RESTORE_TIMEOUT: Final = 5.0
# a session that gets no command for this long is closed, an unsaved result only ends its preview
IDLE_CLOSE_SECONDS: Final = 30 * 60

# the first progress estimate takes a spot's analysis, combining the spots and designing the
# versions this long, later ones scale them by how long this server took for the last spot
REFERENCE_SPOT_ANALYSIS_SECONDS: Final = 26.0
REFERENCE_COMBINE_SECONDS: Final = 18.0
REFERENCE_DESIGN_SECONDS: Final = 36.0
PROGRESS_UPDATE_SECONDS: Final = 1.0

MIN_SPOTS_FOR_RESULT: Final = 1
# per session mode: the spots a full result asks for, and the spot after which it is computed
SPOTS_RECOMMENDED: Final = {RoomCorrectionMode.SEAT: 5, RoomCorrectionMode.ROOM: 3}
SPOTS_MAX: Final = {RoomCorrectionMode.SEAT: 5, RoomCorrectionMode.ROOM: 8}
# seat spots stay within arm's reach of the seat, room spots are other places people listen
SPOT_HINTS: Final = {
    RoomCorrectionMode.SEAT: (
        RoomCorrectionSpotHint.SEAT,
        RoomCorrectionSpotHint.LEFT,
        RoomCorrectionSpotHint.RIGHT,
        RoomCorrectionSpotHint.FORWARD,
        RoomCorrectionSpotHint.BACK,
    ),
    RoomCorrectionMode.ROOM: (RoomCorrectionSpotHint.SEAT,),
}

# the title players show while a test signal plays
SIGNAL_TITLE: Final = "Room correction"

# loudness is the K-weighted power of pink noise over this band
LOUDNESS_MATCH_LOW_HZ: Final = 20.0
LOUDNESS_MATCH_HIGH_HZ: Final = 20000.0
# ITU-R BS.1770 K-weighting at 48 kHz as (b, a) biquads: the head shelf, then the high-pass
K_WEIGHTING_48K: Final = (
    (
        (1.53512485958697, -2.69169618940638, 1.19839281085285),
        (1.0, -1.69065929318241, 0.73248077421585),
    ),
    ((1.0, -2.0, 1.0), (1.0, -1.99004745483398, 0.99007225036621)),
)

# the bass and treble of the sound setting
SOUND_STEP_DB: Final = 1.5
SOUND_MAX_DB: Final = 15.0

PHASE_VARIANTS: Final = (RoomCorrectionVariant.BASS_TIMING, RoomCorrectionVariant.FULL_TIMING)
FIR_VARIANTS: Final = (RoomCorrectionVariant.DETAILED, *PHASE_VARIANTS)
VARIANTS: Final = (RoomCorrectionVariant.OFF, RoomCorrectionVariant.PARAMETRIC, *FIR_VARIANTS)
RECOMMENDED_VARIANT: Final = RoomCorrectionVariant.PARAMETRIC
# how long the user takes to move to the next spot and hold the phone still there
MOVE_SECONDS: Final = 15.0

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
    ErrorCode.NO_VOLUME_CONTROL: "Room correction needs a player whose volume can be set.",
    ErrorCode.GROUPED_PLAYER: (
        "Ungroup the player first, room correction works on a player that plays alone."
    ),
    ErrorCode.MULTI_CHANNEL_OUTPUT: (
        "Room correction works on stereo output. Set the output channels of this player to "
        "stereo first."
    ),
    ErrorCode.ROOM_MODE: "This version is only offered for a measurement of one seat.",
    ErrorCode.QUICK: "This version needs more measured spots.",
    ErrorCode.PHASE_UNUSABLE: "The measured timing is not reliable enough for this version.",
    ErrorCode.NO_CAPTURE: "No microphone is connected to the measurement.",
    ErrorCode.INVALID_STATE: "The measurement cannot do this right now.",
    ErrorCode.UNKNOWN_SESSION: "This measurement does not exist.",
    ErrorCode.UNKNOWN_VARIANT: "This room correction version is not offered.",
    ErrorCode.TOO_FEW_SPOTS: "Measure at least one spot first.",
    ErrorCode.SESSION_EXISTS: "This player already has a room correction measurement.",
    ErrorCode.INVALID_CALIBRATION: "The microphone calibration file cannot be read.",
    ErrorCode.NO_PAIR_CANCEL: "The speaker pair has no bass mode it can cancel.",
    ErrorCode.NOT_ADJUSTABLE: "This room correction profile cannot be changed.",
    ErrorCode.UNSAVED_RESULT: "Save or discard the unsaved measurement of this player first.",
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


@contextmanager
def lost_command_as_error() -> Iterator[None]:
    """
    Turn the cancellation of a player command into an error, unless this task is cancelled.

    The connection to Home Assistant cancels the commands that wait for an answer as it closes.
    """
    try:
        yield
    except asyncio.CancelledError as err:
        if (task := asyncio.current_task()) is not None and task.cancelling():
            raise
        raise PlayerCommandFailed("The connection closed before the player answered") from err
