"""Constants for the Squeezelite player provider."""

from __future__ import annotations

from aioslimproto.models import PlayerState as SlimPlayerState
from aioslimproto.models import VisualisationType as SlimVisualisationType
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, PlaybackState, RepeatMode

CONF_CLI_TELNET_PORT = "cli_telnet_port"
CONF_CLI_JSON_PORT = "cli_json_port"
CONF_DISCOVERY = "discovery"
CONF_PORT = "port"
DEFAULT_SLIMPROTO_PORT = 3483
CONF_DISPLAY = "display"
CONF_VISUALIZATION = "visualization"
CONF_STORED_VOLUME = "stored_volume"
CONF_STORED_POWER = "stored_power"
CONF_STORED_MUTED = "stored_muted"
# category for caching previous player state (bumped to invalidate old format)
CACHE_CATEGORY_PREV_STATE = 1

DEFAULT_PLAYER_VOLUME = 20
DEFAULT_VISUALIZATION = SlimVisualisationType.NONE
# The cover a player fetches for itself is scaled down for the player's own screen (a SqueezePlay
# draws 160x128) instead of handing it the original, and the image proxy serves fixed sizes only.
PLAYER_ARTWORK_SIZE = 160

# Sample rates offered to a player, up to the MaxSampleRate it reports: 44.1 kHz and up, or the
# lower rates of slimproto's strm command for a player that cannot play 44.1 kHz.
SAMPLE_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
LOW_SAMPLE_RATES = (8000, 11025, 12000, 16000, 22050, 24000, 32000)

# Players on Logitech firmware, which take the stream format only from the start command.
LOGITECH_FIRMWARE_DEVICE_TYPES = frozenset(
    {"squeezebox", "squeezebox2", "transporter", "receiver", "controller", "boom"}
)

STATE_MAP = {
    SlimPlayerState.BUFFERING: PlaybackState.PLAYING,
    SlimPlayerState.BUFFER_READY: PlaybackState.PLAYING,
    SlimPlayerState.PAUSED: PlaybackState.PAUSED,
    SlimPlayerState.PLAYING: PlaybackState.PLAYING,
    SlimPlayerState.STOPPED: PlaybackState.IDLE,
}

REPEATMODE_MAP = {RepeatMode.OFF: 0, RepeatMode.ONE: 1, RepeatMode.ALL: 2}
REPEATMODE_BY_LMS_VALUE = {str(value): mode for mode, value in REPEATMODE_MAP.items()}

CONF_ENTRY_DISPLAY = ConfigEntry(
    key=CONF_DISPLAY,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    required=False,
    advanced=True,
)
CONF_ENTRY_VISUALIZATION = ConfigEntry(
    key=CONF_VISUALIZATION,
    type=ConfigEntryType.STRING,
    default_value=DEFAULT_VISUALIZATION.value,
    options=[
        ConfigValueOption(x.value, title=x.name.replace("_", " ").title())
        for x in SlimVisualisationType
    ],
    required=False,
    advanced=True,
    depends_on=CONF_DISPLAY,
)
