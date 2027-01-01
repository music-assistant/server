"""Constants for the MusicCast provider."""

from aiomusiccast.capabilities import BinarySensor as MCBinarySensor
from aiomusiccast.capabilities import BinarySetter as MCBinarySetter
from aiomusiccast.capabilities import NumberSensor as MCNumberSensor
from aiomusiccast.capabilities import NumberSetter as MCNumberSetter
from aiomusiccast.capabilities import OptionSetter as MCOptionSetter
from aiomusiccast.capabilities import TextSensor as MCTextSensor

from music_assistant.constants import create_sample_rates_config_entry

# Constants for players
PLAYER_CONFIG_ENTRIES = [
    create_sample_rates_config_entry(max_sample_rate=192000, max_bit_depth=24),
]
# player id is {device_id}{ZONE_SPLITTER}{zone_name}
PLAYER_ZONE_SPLITTER = "___"  # must be url ok

# Switch to these non netusb sources when leaving a group as a dev
# with multiple zones. Optionally turn device off.
CONF_PLAYER_HANDLE_SOURCE_DISABLED = "handle_source_allowed"
CONF_PLAYER_SWITCH_SOURCE_NON_NET = "main_switch_source"
CONF_PLAYER_TURN_OFF_ON_LEAVE = "turn_off_on_leave"
CONF_PLAYER_AUTO_ADVANCE = "auto_advance_on_idle"
CONF_ACTION_REBOOT = "reboot"
CONF_ACTION_REBOOT_NETWORK_MODULE = "reboot_network_module"
MAIN_SWITCH_SOURCE_NON_NET = "audio1"
PLAYER_ZONE2_SWITCH_SOURCE_NON_NET = "audio2"
PLAYER_ZONE3_SWITCH_SOURCE_NON_NET = "audio3"
PLAYER_ZONE4_SWITCH_SOURCE_NON_NET = "audio4"


# MusicCast constants
MC_POLL_INTERVAL = 10
MC_PLAY_TITLE = "Music Assistant"

MC_DEVICE_INFO_ENDPOINT = "YamahaExtendedControl/v1/system/getDeviceInfo"
# where devices announced via mDNS serve their UPnP description; others announce it via SSDP
MC_DEVICE_UPNP_ENDPOINT = "MediaRenderer/desc.xml"
MC_DEVICE_UPNP_PORT = 49154
# SSDP discovery probes every media renderer on the network
MC_DEVICE_PROBE_TIMEOUT = 10
# mimics the official MusicCast app on UPnP requests to the device (#2142)
MC_DEVICE_UPNP_USER_AGENT = "MusicCast/6.00 (Android)"
MC_NULL_GROUP = "00000000000000000000000000000000"
MC_DEFAULT_ZONE = "main"

# the built-in drive of a CD receiver; an analog input for a CD player has its own id
MC_SOURCE_CD = "cd"
MC_SOURCE_MC_LINK = "mc_link"
MC_SOURCE_MAIN_SYNC = "main_sync"
MC_LINK_SOURCES = [MC_SOURCE_MC_LINK, MC_SOURCE_MAIN_SYNC]

MC_PASSIVE_SOURCE_IDS = [MC_SOURCE_MC_LINK]
MC_NETUSB_SOURCE_IDS = [
    "napster",
    "spotify",
    "qobuz",
    "tidal",
    "deezer",
    "amazon_music",
    "alexa",
    "airplay",
    "usb",
    "server",
    "net_radio",
    "bluetooth",
    # these were in aiomusiccast/musiccast_media_content.py:
    "pandora",
    "rhapsody",
    "siriusxm",
    "juke",
    "radiko",
]
MC_CONTROL_SOURCE_IDS = [
    *MC_NETUSB_SOURCE_IDS,
    # tuner can be controlled, will change the station
    "tuner",
    MC_SOURCE_CD,
]

# for most sound modes we can just split at '_' and capitalize
# here are some exceptions:
MC_SOUND_MODE_FRIENDLY_NAMES = {
    "2ch_stereo": "2 Channel Stereo",
    "all_ch_stereo": "All Channels Stereo",
    "surr_decoder": "Surround Decoder",
}

# We translate aiomusiccast's capabilities to PlayerOptions
MC_CAPABILITIES = (
    MCBinarySensor
    | MCBinarySetter
    | MCNumberSensor
    | MCNumberSetter
    | MCTextSensor
    | MCOptionSetter
)
# the volume in dB would be a second volume control next to the player's own
MC_CAPABILITY_IDS_NOT_AS_OPTION = {"zone_ACTUAL_VOLUME"}
