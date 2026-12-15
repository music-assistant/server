"""Universal Group Player constants."""

from __future__ import annotations

from typing import Final

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, PlayerFeature

UGP_PREFIX: Final[str] = "ugp_"

# Features the group has no hardware of its own for: the player manager fans these
# commands out to the members. They are advertised only when a member can actually
# carry them out, which is the same condition under which the group state for them
# (group_volume / group_volume_muted) resolves to a value.
EXTRA_FEATURES_FROM_MEMBERS: Final[set[PlayerFeature]] = {
    PlayerFeature.VOLUME_SET,
    PlayerFeature.VOLUME_MUTE,
}

# Grace period (seconds) a universal group gives its members to play its stream, after a
# start or once none of them plays it any more, before it ends the stream and releases
# them. Matches the SyncGroup grace window.
IDLE_GRACE_SECONDS: Final[float] = 10.0

# Longest the stream of a group waits for a member that does not take its audio while another
# member does, before it plays on without that member. A speaker that is paused on the device
# itself, or that lost its network, keeps its connection open without reading from it. Short
# enough for the head start of a queue to bridge for the other members, long enough not to
# leave a speaker behind over a hiccup.
MEMBER_WAIT_SECONDS: Final[float] = 5.0

# Seconds of audio in each chunk the stream of a group hands to its members.
STREAM_CHUNK_SECONDS: Final[float] = 0.1

# Sample rate of the PCM the group shares with its members. UGP is a heterogeneous-protocol
# compatibility group, not a hi-res delivery path; each member's encoder converts it to the
# rates that member plays.
UGP_SAMPLE_RATE: Final[int] = 44100

# The codecs a member can fetch the stream of the group in, one route each: those a playback
# quality setting picks for a player that streams over HTTP.
UGP_STREAM_CODECS: Final[tuple[ContentType, ...]] = (
    ContentType.WAV,
    ContentType.FLAC,
    ContentType.MP3,
    ContentType.AAC,
)


CONFIG_ENTRY_UGP_NOTE = ConfigEntry(
    key="ugp_note",
    type=ConfigEntryType.ALERT,
    required=False,
)
