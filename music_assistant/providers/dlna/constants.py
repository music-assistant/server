"""Constants for DLNA provider."""

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import (
    CONF_PLAYBACK_METHOD,
    PlaybackMethod,
    create_sample_rates_config_entry,
)

# A device may acknowledge a transport command before it carried it out (e.g. loaded the
# new track of a skip), so the state is read back once quickly and once more a bit later.
COMMAND_REFRESH_DELAYS = (1, 5)

# How long (in seconds) after its play command a device that got new media is taken to start it
# while it reports to be stopped. It is over before the last read of COMMAND_REFRESH_DELAYS,
# which shows a device that did not start.
MEDIA_START_TIMEOUT = 4

# seconds between the reads of where a LinkPlay device starts a file it was just handed,
# and how long after the handover that is read
FILE_START_CHECK_INTERVAL = 0.2
FILE_START_CHECK_TIMEOUT = 5

# the names Linn's UPnP stack (ohNet) gives the playback state variables. Seek mode and volume stay
# out on purpose: a Linn seeks relative to its position and lists 2147483647 as its maximum volume
OHNET_STATE_VARIABLES = {
    "A_ARG_TYPE_GetTransportInfo_CurrentTransportState": "TransportState",
    "A_ARG_TYPE_GetPositionInfo_TrackDuration": "CurrentTrackDuration",
    "A_ARG_TYPE_GetPositionInfo_TrackMetaData": "CurrentTrackMetaData",
    "A_ARG_TYPE_GetPositionInfo_TrackURI": "CurrentTrackURI",
    "A_ARG_TYPE_GetPositionInfo_RelTime": "RelativeTimePosition",
}

CONF_FULL_TRACK_INFO_IN_TITLE = "full_track_info_in_title"

PLAYER_CONFIG_ENTRIES = [
    create_sample_rates_config_entry(max_sample_rate=192000, max_bit_depth=24),
    # Replace Pause with Stop for legacy audiophile gear that does not support pause on unseekable streams (e.g., radio or chunked HTTP).
    ConfigEntry(
        key="replace_pause_with_stop",
        type=ConfigEntryType.BOOLEAN,
        default_value=False,
        advanced=True,
    ),
    ConfigEntry(
        key=CONF_FULL_TRACK_INFO_IN_TITLE,
        type=ConfigEntryType.BOOLEAN,
        default_value=False,
        advanced=True,
        # a device gets one title for the whole continuous stream
        depends_on=CONF_PLAYBACK_METHOD,
        depends_on_value_not=PlaybackMethod.CONTINUOUS,
    ),
]
