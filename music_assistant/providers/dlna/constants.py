"""Constants for DLNA provider."""

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import create_sample_rates_config_entry

# A device may acknowledge a transport command before it carried it out (e.g. loaded the
# new track of a skip), so the state is read back once quickly and once more a bit later.
COMMAND_REFRESH_DELAYS = (1, 5)

# seconds between the reads of where a LinkPlay device starts a file it was just handed,
# and how long after the handover that is read
FILE_START_CHECK_INTERVAL = 0.2
FILE_START_CHECK_TIMEOUT = 5

PLAYER_CONFIG_ENTRIES = [
    create_sample_rates_config_entry(max_sample_rate=192000, max_bit_depth=24),
    # Replace Pause with Stop for legacy audiophile gear that does not support pause on unseekable streams (e.g., radio or chunked HTTP).
    ConfigEntry(
        key="replace_pause_with_stop",
        type=ConfigEntryType.BOOLEAN,
        default_value=False,
        advanced=True,
    ),
]
