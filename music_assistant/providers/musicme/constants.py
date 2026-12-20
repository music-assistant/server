"""Constants for the MusicMe provider."""

import json

from music_assistant_models.enums import ProviderFeature

SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
}

DATASERVICE_BASE = "https://dataservice.musicme.com/dataservice/v3"
STREAM_BASE = "https://stream.hosting-media.net/musicme"
WEB_BASE = "https://www.musicme.com"
PARTNER_ID = "22876"
# The "streamable" field of an album or track: 2 plays in full on any account, 1 in full
# on a library account but only as a sample on the public site
STREAMABLE_LIBRARY = 1
STREAMABLE_FULL = 2
# The playlists of a library account carry this prefix, which the playlist endpoint refuses
PLAYLIST_ID_PREFIX = "pl-"
CLIENT_JSON = json.dumps(
    {"type": "desktop-web", "context": "www.musicme.com", "app": "mmplayer"},
    separators=(",", ":"),
)
