"""Constants for the Bose SoundTouch player provider."""

from __future__ import annotations

from enum import StrEnum

PLAYER_ID_PREFIX = "bose_soundtouch_"

IDLE_POLL_INTERVAL = 30
PLAYBACK_POLL_INTERVAL = 20

# Optional Bose SoundTouch developer app key. When configured, announcements are
# sent natively to the speaker as an overlay that ducks and resumes playback.
CONF_APP_KEY = "app_key"

# e.g. http://1.2.3.4:8091/Xml/AVTransport3.xml
UPNP_PORT = 8091
UPNP_CONTROL_ENDPOINT = "AVTransport/Control"

# seconds after a command of ours in which state changes are not remote presses
COMMAND_SETTLE_TIME = 5
# seconds after a forwarded remote skip in which INVALID_SOURCE is not a stop
SKIP_SETTLE_TIME = 5
# seconds to let a remote PLAY settle before the queue restarts the stream
REMOTE_RESUME_DELAY = 1.5
# seconds a forwarded remote skip may take before it is abandoned
REMOTE_SKIP_TIMEOUT = 15

# physical favorite/preset buttons available on the SoundTouch speakers.
PRESET_IDS = range(1, 7)

# now_playing "source" value reported while the speaker is in standby.
SOURCE_STANDBY = "STANDBY"
SOURCE_INVALID = "INVALID_SOURCE"

# sources that are inputs of the speaker: AUX and the product's own (TV, HDMI)
INPUT_SOURCES = ("AUX", "PRODUCT")

# strings for overwriting a preset
ACTION_OVERWRITE_PRESET_1 = "action_overwrite_preset_1"
ACTION_OVERWRITE_PRESET_2 = "action_overwrite_preset_2"
ACTION_OVERWRITE_PRESET_3 = "action_overwrite_preset_3"
ACTION_OVERWRITE_PRESET_4 = "action_overwrite_preset_4"
ACTION_OVERWRITE_PRESET_5 = "action_overwrite_preset_5"
ACTION_OVERWRITE_PRESET_6 = "action_overwrite_preset_6"


class PlayerOptionKeys(StrEnum):
    """PlayerOptionKeys."""

    NETWORK_NAME = "network_name"
    BASS = "bass"
