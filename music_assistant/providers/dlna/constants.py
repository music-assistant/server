"""Constants for DLNA provider."""

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import create_sample_rates_config_entry

# A device may acknowledge a transport command before it carried it out (e.g. loaded the
# new track of a skip), so the state is read back once quickly and once more a bit later.
COMMAND_REFRESH_DELAYS = (1, 5)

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

PLAYER_CONFIG_ENTRIES = [
    create_sample_rates_config_entry(max_sample_rate=192000, max_bit_depth=24),
    ConfigEntry(
        key="dlna_title_format",
        type=ConfigEntryType.STRING,
        default_value="title",
        options=[
            ConfigValueOption("title", title="Title only"),
            ConfigValueOption("title-artist-album", title="Title - Artist - Album"),
            ConfigValueOption("title-artist-album-slash", title="Title / Artist / Album"),
        ],
    ),
    ConfigEntry(
        key="dlna_title_utf8",
        type=ConfigEntryType.BOOLEAN,
        default_value=False,
    ),
    # Replace Pause with Stop for legacy audiophile gear that does not support pause on unseekable streams (e.g., radio or chunked HTTP).
    ConfigEntry(
        key="replace_pause_with_stop",
        type=ConfigEntryType.BOOLEAN,
        default_value=False,
        advanced=True,
    ),
]
