"""
Source resolution for the WiiM provider.

The device plays two kinds of media Music Assistant only mirrors: a stream of Music Assistant
itself, and a session another app started on the device (Tidal Connect, Spotify Connect, AirPlay,
a DLNA push). The player status the SDK already polls says which of the two it is: the media URL
the device loaded, and the vendor of the app behind a session it runs itself.
"""

from __future__ import annotations

from urllib.parse import urlparse

from .constants import (
    INPUT_MODE_SOURCES,
    SOURCE_AIRPLAY,
    SOURCE_EXTERNAL,
    SOURCE_NETWORK,
    SOURCE_SPOTIFY,
    SOURCE_UNKNOWN,
)

# Vendor reported next to a session the device runs itself, mapped to the service source.
# (e.g. a Tidal Connect session reports vendor "Tidal" while the device plays no URI of ours.)
VENDOR_TO_SOURCE_ID: dict[str, str] = {
    "tidal": "tidal",
    "qobuz": "qobuz",
    "amazon": "amazon",
    "deezer": "deezer",
    "spotify": "spotify",
    "airplay": SOURCE_AIRPLAY,
    "youtube": "youtube",
    "soundcloud": "soundcloud",
}

# Fallback when the device reports no vendor: match the stream URL against the service hosts.
HOST_FRAGMENTS_TO_SOURCE_ID: tuple[tuple[str, str], ...] = (
    ("resources.tidal.com", "tidal"),
    ("tidal.com", "tidal"),
    ("qobuz.com", "qobuz"),
    ("amazon.com", "amazon"),
    ("deezer.com", "deezer"),
    ("scdn.co", "spotify"),
    ("spotify.com", "spotify"),
    ("youtube.com", "youtube"),
    ("soundcloud.com", "soundcloud"),
)

# Hosts of the Music Assistant server itself; a stream URL on one of these is our own playback.
DEFAULT_OWN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def input_source_for_play_mode(play_mode: str | None) -> str | None:
    """
    Return the input source id for an SDK play mode (an ``InputMode`` display name).

    :param play_mode: The play mode as reported by the SDK (e.g. ``"Optical In"``).
    """
    if not play_mode or play_mode == SOURCE_NETWORK:
        return None
    play_mode_source = INPUT_MODE_SOURCES.get(play_mode)
    return play_mode_source.id if play_mode_source else None


def is_own_stream(uri: str | None, own_hosts: frozenset[str] | set[str]) -> bool:
    """
    Return whether a stream URL points at the Music Assistant server itself.

    :param uri: The media URL the device is playing.
    :param own_hosts: Host names/IPs that resolve to the Music Assistant server.
    """
    if not isinstance(uri, str) or not uri:
        return False
    parsed = urlparse(uri)
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.hostname or "").lower() in own_hosts


def external_source_for(vendor: str | None, uri: str | None) -> str | None:
    """
    Return the service source id for a session the device runs itself.

    :param vendor: The ``vendor`` value of the player status the SDK polls, if any.
    :param uri: The media URL the device is playing, if any.
    """
    if isinstance(vendor, str) and vendor:
        source_id = VENDOR_TO_SOURCE_ID.get(vendor.strip().lower())
        if source_id:
            return source_id
    if isinstance(uri, str) and uri:
        lowered = uri.lower()
        for fragment, source_id in HOST_FRAGMENTS_TO_SOURCE_ID:
            if fragment in lowered:
                return source_id
    return None


def resolve_active_source(
    *,
    play_mode: str | None,
    vendor: str | None,
    uri: str | None,
    own_hosts: frozenset[str] | set[str],
    own_stream_uri: bool = False,
    ma_stream_pending: bool = False,
    queue_id: str | None = None,
    queue_has_item: bool = False,
) -> str | None:
    """
    Resolve the Music Assistant source that is currently active on the device.

    A physical input always wins: it is audible regardless of what the device last streamed, and
    the SDK keeps reporting the previous network mode until something is played again.

    :param play_mode: The SDK play mode (an ``InputMode`` display name).
    :param vendor: The ``vendor`` value of the player status the SDK polls, if any.
    :param uri: The media URL currently loaded on the device.
    :param own_hosts: Host names/IPs that resolve to the Music Assistant server.
    :param own_stream_uri: Whether the loaded URI is the stream Music Assistant started itself.
    :param ma_stream_pending: Whether Music Assistant handed the device a stream it has not
        reported playing yet, so the polled status still describes the session it played before.
    :param queue_id: The MA queue id of this player, if it has one.
    :param queue_has_item: Whether that queue currently holds a playing item.
    """
    if input_id := input_source_for_play_mode(play_mode):
        return input_id

    device_uri = uri or ""
    if device_uri == "wiimu_airplay":
        return SOURCE_AIRPLAY
    if device_uri.startswith("spotify:"):
        return SOURCE_SPOTIFY
    # Our own stream beats the vendor: Music Assistant playing Tidal also reports vendor Tidal.
    if device_uri and (own_stream_uri or is_own_stream(device_uri, own_hosts)):
        return queue_id
    # Nothing loaded: the device either runs a session itself, which names its app through the
    # vendor, or it is idle and about to play the queue Music Assistant handed it.
    if not device_uri:
        if ma_stream_pending:
            # We handed over a stream the device has not reported yet, so the vendor of the last
            # poll names the session it played before: the queue is starting, not being taken over.
            return queue_id if (queue_has_item and queue_id) else SOURCE_UNKNOWN
        if isinstance(vendor, str) and vendor.strip():
            # The device runs a session itself and names the app behind it. The app does not have
            # to be a service we know: it is playing its own thing either way.
            return external_source_for(vendor, None) or SOURCE_EXTERNAL
        # Nothing loaded and no session named: an MA queue item is only ours while it starts up.
        return queue_id if (queue_has_item and queue_id) else SOURCE_UNKNOWN
    # A URI that is not ours: the device plays a stream another app gave it.
    if external_source := external_source_for(vendor, device_uri):
        return external_source
    return SOURCE_EXTERNAL
