"""Constants for Chromecast Player provider."""

from __future__ import annotations

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import create_sample_rates_config_entry

MASS_APP_ID = "C35B0678"
APP_MEDIA_RECEIVER = "CC1AD845"
SENDSPIN_CAST_APP_ID = "938CBF87"
SENDSPIN_CAST_NAMESPACE = "urn:x-cast:sendspin"
CONF_USE_MASS_APP = "use_mass_app"
CONF_DEFER_IDLE_VOLUME = "defer_idle_volume"
DASHBOARD_NAMESPACE = "urn:x-cast:io.music-assistant.cast"

# Seconds to wait for a Cast receiver to acknowledge an app launch.
APP_LAUNCH_TIMEOUT = 30.0

# Seconds the receiver app is kept running after playback stopped, so a
# follow-up command can reuse the Cast session instead of starting a new one.
APP_QUIT_DELAY = 10.0

# Seconds a playing app of another party may report nothing playing, as it does while it
# moves to another track, before that is taken as the end of its playback.
APP_TRACK_CHANGE_TIME = 5.0

# Seconds the computed start of a track within a flow stream may differ from the start the
# receiver was told before it is told again.
SECTION_START_TOLERANCE = 3.0

# keepalive media the cast receiver plays while showing a dashboard
DASHBOARD_KEEPALIVE_SUFFIXES = ("/dashboard-keepalive.mp4", "/keepalive.png")

# Seconds to wait for the MA Cast receiver app to expose its dashboard namespace
# before giving up on sending the lyrics of the current track.
CAST_LYRICS_NAMESPACE_TIMEOUT = 15.0
CAST_LYRICS_NAMESPACE_POLL_INTERVAL = 0.2

# Seconds to wait for a lyrics lookup before giving up on showing them on Cast.
CAST_LYRICS_FETCH_TIMEOUT = 20.0

# Maximum size (in UTF-8 bytes) of the text part of a lyrics message to the Cast
# receiver, keeping the custom message well below the Cast channel message limit.
MAX_CAST_LYRICS_BYTES = 60_000

# Interval (seconds) before an unavailable player is re-evaluated as a possible
# passive multichannel endpoint that should be removed from the setup.
MULTICHANNEL_RECHECK_INTERVAL = 600

# Translation key (owned by the Sendspin provider, which renders it) of the warning
# shown on the Sendspin output of a Cast device. Its presence also makes that output
# default to disabled, so Sendspin over Cast is opt-in per device.
SENDSPIN_CAST_EXPERIMENTAL_NOTE = "sendspin_cast_experimental"

# Marker on a Cast player whose receiver cannot run the Sendspin client: it reported so,
# or refused or never answered the launch of the Sendspin Cast App.
# Kept on the Cast player rather than on the bridge, which is removed for good once set.
CONF_SENDSPIN_UNSUPPORTED = "sendspin_unsupported"


# Seconds to wait for a Cast device to report which app runs, before playback over
# Sendspin goes ahead on the last status it reported.
CAST_STATUS_REFRESH_TIMEOUT = 3.0

# Seconds a connected Sendspin Cast app gets to report its clock synchronized, before
# it counts as ready without that report.
CAST_APP_SYNC_TIMEOUT = 3.0

# Devices known to not work with the Sendspin Cast bridge.
# Tuple of (manufacturer, model) where "*" is a wildcard.
# These devices will not get a Sendspin bridge, allowing other protocols
# (e.g. AirPlay bridge) to handle them instead.
SENDSPIN_CAST_BLOCKLIST: set[tuple[str, str]] = {
    ("Harman Luxury Audio", "*"),
    ("*", "HK OMNI ADAPT+AMP"),
}

CAST_PLAYER_CONFIG_ENTRIES = (
    ConfigEntry(
        key=CONF_USE_MASS_APP,
        type=ConfigEntryType.BOOLEAN,
        default_value=True,
        advanced=True,
    ),
)

# some receivers accept a volume set while idle but keep playing at the old level,
# so the user can opt in to have it sent at playback start instead
CONF_ENTRY_DEFER_IDLE_VOLUME = ConfigEntry(
    key=CONF_DEFER_IDLE_VOLUME,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    advanced=True,
)

# originally/officially cast supports 96k sample rate (even for groups)
# but it seems a (recent?) update broke this ?!
# For now only set safe default values and let the user try out higher values
CONF_ENTRY_SAMPLE_RATES_CAST = create_sample_rates_config_entry(
    max_sample_rate=192000,
    max_bit_depth=24,
    safe_max_sample_rate=48000,
    safe_max_bit_depth=16,
)
CONF_ENTRY_SAMPLE_RATES_CAST_GROUP = create_sample_rates_config_entry(
    max_sample_rate=96000,
    max_bit_depth=24,
    safe_max_sample_rate=48000,
    safe_max_bit_depth=16,
)

# Defaults for known Cast models.
CAST_MODEL_STATIC_DELAY: dict[tuple[str, str], int] = {
    ("Google Inc.", "Google Home Mini"): 90,
    ("Google Inc.", "Google Nest Mini"): 227,
    ("Google Inc.", "Chromecast Audio"): 135,
    ("Google Inc.", "Google Nest Hub"): 0,
    ("LG Electronics", "LG SPx"): 170,
}
CAST_FALLBACK_STATIC_DELAY = 130


def get_cast_model_static_delay(manufacturer: str, model: str) -> int:
    """
    Look up the default static delay for a Cast device model.

    :param manufacturer: Device manufacturer (e.g., "Google Inc.").
    :param model: Device model name (e.g., "Google Nest Mini").
    """
    return CAST_MODEL_STATIC_DELAY.get((manufacturer, model), CAST_FALLBACK_STATIC_DELAY)
