"""Constants for the Teufel Raumfeld player provider."""

from __future__ import annotations

import aiohttp
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import (
    CONF_ENTRY_ENABLE_ICY_METADATA,
    CONF_ENTRY_FLOW_MODE,
    create_sample_rates_config_entry,
)

# Errors expected when the host is (temporarily) unreachable or a zone/room cannot be
# resolved; used to narrow the try/except around host communication. KeyError is one of
# them: a command for a room or zone the host just dropped (a regrouping, a speaker going to
# deep standby) raises it.
HOST_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, KeyError)

# Default port of the Raumfeld host webservice (the device running the "RaumfeldHost"
# service). Config keys reuse MA's CONF_IP_ADDRESS / CONF_PORT.
DEFAULT_PORT = 47365

# How long (seconds) to wait for the first reading of the host's rooms, zones and devices
# before giving up on a single connection attempt.
INITIAL_UPDATE_TIMEOUT = 30

# How long (seconds) the host is asked to hold a request for its rooms, zones or devices
# until something changes, and how long a request is held before it is made again. The host
# does not keep to the wait it is asked for (measured: it held one for over seven minutes),
# so a request that runs out is simply made again.
LONG_POLL_WAIT = 300
LONG_POLL_TIMEOUT = 330

# Failed reads of the rooms, zones or devices in a row before the host counts as lost, and
# the pause (seconds) before the next try. A lost host is reconnected from scratch.
LONG_POLL_FAILURES = 3
LONG_POLL_RETRY_DELAY = 5

# How long (seconds) unload waits for its cancelled tasks to finish.
UNLOAD_TIMEOUT = 5

# How long (seconds) to wait for a renderer's device description, which is read once per
# room to get the hardware serial the room's protocol id is derived from.
DEVICE_INFO_TIMEOUT = 10

# How long (seconds) a UPnP request to a speaker or the host may take.
UPNP_TIMEOUT = 15

# How long (seconds) a subscription to a renderer's events is asked for; it is renewed
# halfway. The renderers grant 300 (measured).
EVENT_SUBSCRIPTION_TIMEOUT = 300

# How long (seconds) a command to the host's web service (grouping, standby) may take.
HOST_COMMAND_TIMEOUT = 15

# How long (seconds) to wait for a renderer to answer a state query. Polls run one after the
# other for all players, so a renderer that stops answering must not hold them up for long.
RENDERER_QUERY_TIMEOUT = 5

# How often (seconds) the connection supervisor retries a connect while the host is
# unreachable, and health-checks the host while connected.
RECONNECT_INTERVAL = 30

# How long (seconds) the host gets to answer a health check. A host on a slow Wi-Fi link
# misses 3 s now and then.
HOST_CHECK_TIMEOUT = 10

# Failed health checks in a row before the host counts as lost. Losing it marks every room
# unavailable and rebuilds the connection, too much for one slow answer.
HOST_CHECK_FAILURES = 3

# How often (seconds) at most the network is searched for a host that stopped answering at
# its address, in case it got a new one. A host that is only switched off is searched for
# again and again, so not on every reconnect attempt.
HOST_SEARCH_INTERVAL = 120

# How often (seconds) the zones the host reports are compared with the groups Music Assistant
# shows. The comparison reads the model of the host kept in memory, so it costs no request.
ZONE_WATCH_INTERVAL = 2

# How long (seconds) after Music Assistant changed a group itself the host's zones are left
# alone. A group change takes the host several steps (a room leaves one zone, joins the
# next, a leader hands over), and mirroring one of the states in between would undo it.
GROUP_SETTLE_TIME = 10

# How long (seconds) the host gets at most to hook a joining room into the running stream
# before that stream is restarted for the room, and how often (seconds) the room is asked
# whether it plays yet. Restarting while the host still hooks the room in drops it, and the
# host adds it back about ten seconds later, out of step (measured with a Connector room).
JOIN_SETTLE_TIME = 5
JOIN_SETTLE_INTERVAL = 0.5

# Protocol id prefix so ids are namespaced and stable-ish per room.
PROTOCOL_ID_PREFIX = "raumfeld"

# Media-server container listing each device's analog Line-In input, and the MA
# source id used to expose a room's Line-In via PlayerFeature.SELECT_SOURCE.
LINE_IN_OBJECT_ID = "0/Line In"

# The station buttons on a speaker, offered as sources; Raumfeld devices have four.
STATION_BUTTONS = (1, 2, 3, 4)
# How often (seconds) the station buttons are read again, as they can be reassigned in the
# Raumfeld app at any time. A read asks each button for its item; only an item not seen
# before is described, so a read that finds nothing changed costs one call per button.
LIBRARY_REFRESH_INTERVAL = 60
# How long (seconds) the title and kind of a button's item are kept in the cache. A reassigned
# button gets a new object id, so this only bounds how long a renamed item keeps its old title.
BUTTON_ITEM_CACHE_TTL = 300
CACHE_CATEGORY_BUTTON_ITEMS = 1
# The protocol id a room got, kept per room UDN. A room of several speakers takes its id from one
# speaker's serial, and the host lists a room's speakers in no fixed order; without it the room
# would take another speaker's id - and so another protocol record and player - when a speaker
# joins it or is away for a while.
CACHE_CATEGORY_ROOM_ID = 3
ROOM_ID_CACHE_TTL = 10 * 365 * 24 * 3600
# The outputs taken off a room because their speaker moved to another room, with the UDN of
# that speaker. An output taken off a player stays apart from it for the server, so it only
# joins a room that plays through its speaker again because the provider merges it, also when
# the speaker returns after a restart.
CACHE_CATEGORY_RELEASED_OUTPUTS = 4
RELEASED_OUTPUTS_KEY = "released_outputs"
SOURCE_LINE_IN = "line_in"

# A room joining a group that plays hooks into the running stream a little behind the others
# (measured with a Connector room, heard as a slight echo); grouping first and then playing
# is in sync. With this on for the leader or any room of the group, the leader starts its
# queue again where it is when a room joins.
CONF_RESTART_ON_JOIN = "restart_on_join"
CONF_ENTRY_RESTART_ON_JOIN = ConfigEntry(
    key=CONF_RESTART_ON_JOIN,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    advanced=True,
)

# Per-player config entries (MA adds the flow sample-rate entry itself).
PLAYER_CONFIG_ENTRIES = [
    # Flow mode on by default. The zone renderer has no SetNextAVTransportURI, so a stream
    # per queue item tears the transport down at every track boundary: a short gap. One
    # continuous flow stream, relayed by the host to every room in the zone, is gapless - in
    # groups too. Switched off, each item plays as its own stream: a gap between tracks, but
    # the Raumfeld app then shows each track's own elapsed time and duration.
    ConfigEntry.from_dict({**CONF_ENTRY_FLOW_MODE.to_dict(), "default_value": True}),
    # The player does not set `requires_content_length`. The host's stream relay reconnects
    # and replays the stream from the start whenever the response carries a finite
    # Content-Length (measured, on a stream that answers no ranges); a chunked response
    # carries none, so the host relays the flow as one continuous connection. With flow mode
    # off, a single track in WAV or MP3 is a file (`fetches_files`): it declares its length
    # and answers ranges. Whether the relay plays such a file through is not verified on a
    # device.
    # ICY on by default. The stream never changes - it is one flow for the whole queue - so
    # the ICY StreamTitle, which the host parses out of the relayed stream, is how the
    # Raumfeld app follows the title of each track. "basic" rather than "full": the cover
    # link "full" adds (StreamURL) is not used by the Raumfeld app, and "full" writes the
    # stream in large blocks that a zone can run dry on at a track change.
    ConfigEntry.from_dict({**CONF_ENTRY_ENABLE_ICY_METADATA.to_dict(), "default_value": "basic"}),
    # Sample rates, a choice per room. Up to 24-bit/96kHz plays on every model seen so far;
    # 176.4 and 192 kHz play on some (the One S) and drop out on others (a 1st generation
    # One M, and a Connector and Stereo Cubes in one setup). No renderer tells which
    # (GetProtocolInfo lists no rates), so the higher rates are there to switch on per room.
    create_sample_rates_config_entry(
        max_sample_rate=192000,
        max_bit_depth=24,
        safe_max_sample_rate=96000,
        safe_max_bit_depth=24,
    ),
    CONF_ENTRY_RESTART_ON_JOIN,
]
