"""Constants for the Deezer provider."""

from deezer_python_gql.generated.enums import RepeatModeInput
from music_assistant_models.enums import MediaType, RepeatMode

# -- Virtual playlist IDs --

FLOW_PLAYLIST_ID = "flow"
FLOW_CONFIG_PREFIX = "flow_config_"
DEFAULT_FLOW_CONFIG_ID = "default"
SMART_TRACKLIST_PREFIX = "smart_tracklist_"
RECOMMENDED_TRACKS_PLAYLIST_ID = "recommended_tracks"
TOP_CHARTS_PLAYLIST_ID = "top_charts"
USER_TOP_TRACKS_PLAYLIST_ID = "user_top_tracks"
SHAKER_PREFIX = "shaker_"
SHAKER_CURATED_PREFIX = "shaker_curated_"
PERSONAL_SONGS_PLAYLIST_ID = "personal_songs"
SHAKER_MIX_COVER = "https://cdn-assets.dzcdn.net/shaker/_next/static/media/group_mix.d986951b.svg"

# -- Personal item ID prefixes --

PERSONAL_ARTIST_PREFIX = "personal_artist_"
PERSONAL_ALBUM_PREFIX = "personal_album_"

# Bump when personal-item parsing changes to invalidate cached parsed items.
PERSONAL_METADATA_VERSION = "2"

# -- Audiobook authors --

# keeps the author apart from the music artist with the same Deezer id
AUTHOR_ARTIST_PREFIX = "author_"
# Deezer's placeholder artist "Unknown"
UNKNOWN_ARTIST_ID = "8592"
# Bump when audiobook or release parsing changes to invalidate cached items.
AUDIOBOOK_METADATA_VERSION = "2"
# an artist is an author if one of its newest releases is an audiobook; each one more
# costs a request per 50 favorite artists in the library sync
AUTHOR_NEWEST_RELEASES = 3

# -- Pagination page sizes --

FAVORITES_PAGE_SIZE = 50
AUDIOBOOK_CHAPTERS_PAGE_SIZE = 200
FLOW_BATCH_COUNT = 2

# -- Podcast bookmarks --

# lets one pass over the library share the account's bookmarks; cleared on every save
BOOKMARKS_CACHE_SECONDS = 60

# -- API rate limit, shared by the GraphQL and gw-light requests of a provider instance --

# Deezer documents 50 requests per 5 seconds, enforced per second so they never come in one burst
API_RATE_LIMIT = 10
API_RATE_PERIOD = 1

# -- Browse folder names (used as path segments for routing) --

BROWSE_MADE_FOR_YOU = "Made For You"
BROWSE_EXPLORE = "Explore"
BROWSE_RECENTLY_PLAYED = "Recently Played"
BROWSE_SHAKER = "Shaker"
BROWSE_AUDIOBOOKS = "Discover Audiobooks"
BROWSE_MOODS = "Moods"
BROWSE_GENRES = "Genres"
BROWSE_YOUR_TOP_ARTISTS = "Your Top Artists"
BROWSE_YOUR_TOP_ALBUMS = "Your Top Albums"
BROWSE_RECOMMENDED_PLAYLISTS = "Recommended Playlists"
BROWSE_RECOMMENDED_ARTIST_PLAYLISTS = "Recommended Artist Playlists"
BROWSE_PERSONALIZED_PLAYLISTS = "Personalized Playlists"
BROWSE_TOP_ALBUMS = "Top Albums"
BROWSE_TOP_ARTISTS = "Top Artists"
BROWSE_TOP_PLAYLISTS = "Top Playlists"
BROWSE_ALL_FLOWS = "All Flows"

# -- Stream quality --

CONF_QUALITY = "quality"

# -- Track decryption --

DECRYPT_KEY_LENGTH = 16
DECRYPT_KEY_ERROR = (
    "The Deezer decryption key is missing or invalid. "
    "Use an official Music Assistant build to play encrypted audio."
)

# -- Track download --

# seconds a download may stay silent before it is resumed,
# must stay well below STREAM_STALL_TIMEOUT so the resume can deliver audio in time
DOWNLOAD_READ_TIMEOUT = 10
# seconds to wait before each try to resume a dropped download
DOWNLOAD_RESUME_DELAYS = (0.5, 1.0, 2.0)

# -- Listen logging --

# Deezer lists an album, artist or playlist under recently played from the context of a listen
LISTEN_CONTEXT_TYPES = {
    MediaType.ALBUM: "album_page",
    MediaType.ARTIST: "artist_top",
    MediaType.PLAYLIST: "playlist_page",
}

# -- Queue sync --

CONF_SYNC_QUEUE = "sync_queue"
# tracks of the Music Assistant queue saved as the Deezer queue, from the current one on
QUEUE_SYNC_SIZE = 50
# the configuration the Deezer apps save with a plain queue
QUEUE_SYNC_CONFIGURATION = (
    '{"allowEdit":true,"allowShuffle":true,"allowedRepeatModes":["ONE","ALL"],'
    '"version":2,"queueType":"basic"}'
)
QUEUE_SYNC_REPEAT_MODES = {
    RepeatMode.OFF: RepeatModeInput.NONE,
    RepeatMode.ONE: RepeatModeInput.ONE,
    RepeatMode.ALL: RepeatModeInput.ALL,
}
