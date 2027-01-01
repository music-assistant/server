"""Constants for the Spotify provider."""

from __future__ import annotations

# Configuration Keys
CONF_CLIENT_ID = "client_id"
# Legacy key for migration, will be removed
CONF_REFRESH_TOKEN_DEPRECATED = "refresh_token"  # noqa: S105 - config key
# Token authenticated with MA's client ID
CONF_REFRESH_TOKEN_GLOBAL = "refresh_token_global"  # noqa: S105 - config key
# Token authenticated with user's custom client ID
CONF_REFRESH_TOKEN_DEV = "refresh_token_dev"  # noqa: S105 - config key
CONF_SYNC_PODCAST_PROGRESS = "sync_podcast_progress"
CONF_SYNC_AUDIOBOOK_PROGRESS = "sync_audiobook_progress"
CONF_LIBRESPOT_CREDENTIALS = "librespot_credentials"  # librespot's reusable stored credential
CONF_ACCOUNT_ID = "account_id"  # Spotify user id this instance serves (one instance per account)
# account details of the last successful login, so a load goes ahead while Spotify does not answer
CONF_ACCOUNT_NAME = "account_name"
CONF_ACCOUNT_COUNTRY = "account_country"
CONF_AUDIOBOOKS_SUPPORTED = "audiobooks_supported"

# Playback backend selection; configs predating the choice default to librespot
CONF_PLAYBACK_BACKEND = "playback_backend"
BACKEND_LIBRESPOT = "librespot"
BACKEND_SOLOIST = "soloist"

# Soloist-specific values collected by the setup flow (see CONF_PLAYBACK_BACKEND)
CONF_SOLOIST_API_KEY = "soloist_api_key"
CONF_SOLOIST_CONSENT = "soloist_download_consent"
# a session paired by the setup flow, as a directory relative to the storage
# path; adopted into the per-instance data dir on the next provider (re)load
CONF_SOLOIST_SESSION_DIR = "soloist_session_dir"
SOLOIST_DATA_DIR_NAME = "soloist-data"
SOLOIST_PAIRING_DIR = "spotify/pairing"
# the engine names its per-account state dir "<username>-user", which is where a
# paired session records which Spotify account it belongs to
SOLOIST_USER_DIR_SUFFIX = "-user"
# Streaming quality, only meaningful on the soloist backend: librespot hands over
# Spotify's own ~320 kbps Ogg stream untouched and has nothing to choose.
CONF_AUDIO_QUALITY = "audio_quality"
# Whether Spotify's own loudness normalization is used instead of MA's. Only
# meaningful on the soloist backend: librespot hands over the untouched file.
CONF_SPOTIFY_NORMALIZATION = "spotify_normalization"
# Whether playback takes the account over from a device outside Music Assistant when no
# other source can play the item. Only meaningful on the soloist backend: librespot
# fetches each item on its own and never takes the account over.
CONF_PLAYING_ELSEWHERE = "playing_elsewhere"
PLAYING_ELSEWHERE_TAKE_OVER = "take_over"
PLAYING_ELSEWHERE_LEAVE_PLAYING = "leave_playing"
# seconds Spotify is given to say where the account plays
PLAYING_ELSEWHERE_TIMEOUT = 2
# seconds Spotify gets to confirm that an audiobook is still blocked for the account, as the
# start of the playback waits for it
AUDIOBOOK_RECHECK_TIMEOUT = 5
# The playback session registers under this name, so it shows up as a device in
# the user's Spotify apps for as long as Music Assistant is playing. Deliberately
# not plain "Music Assistant": that is what the Spotify Connect provider calls
# its own (permanently advertised) device by default, and picking the wrong one
# of two identically named entries is exactly what ends this session badly.
SOLOIST_DEVICE_NAME = "Music Assistant Playback"

# Librespot playback authorization
#
# Spotify's login5 endpoint only accepts a stored credential that was minted with the same
# client id librespot presents, which is always Spotify's own "keymaster" id. A credential
# minted with MA's (or a user's) client id is rejected, so the playback credential has to be
# obtained separately from the Web API tokens.
KEYMASTER_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
LIBRESPOT_SCOPE = ["streaming"]
# keymaster accepts loopback redirect URIs only, so the browser flow cannot use MA's hosted
# callback. Music Assistant serves the loopback target itself, which works when the browser
# runs on the same host; otherwise the browser lands on a dead URL that the user pastes back.
LIBRESPOT_REDIRECT_PORT = 5588
LIBRESPOT_REDIRECT_PATH = "/login"
LIBRESPOT_REDIRECT_URI = f"http://127.0.0.1:{LIBRESPOT_REDIRECT_PORT}{LIBRESPOT_REDIRECT_PATH}"
LOOPBACK_WAIT_TIMEOUT = 30  # seconds before offering the manual paste instead
# name advertised to the Spotify app while pairing; also shown in the setup flow instructions
PAIRING_DEVICE_NAME = "Music Assistant Pairing"
PAIRING_TIMEOUT = 300  # seconds the pairing step waits for the user to pick the device
CHECK_AUTH_TIMEOUT = 30  # seconds
CREDENTIALS_FILE = "credentials.json"
# seconds a playlist search waits on the global session, leaving room for the fallback
GLOBAL_SEARCH_TIMEOUT = 4
# results per media type a search goes deep on the global session (every search without a
# custom Client ID, and the playlist search with one): each page of 10 is a request on the
# budget all installs without their own Client ID share (1 per 2 seconds in the long run), and
# it keeps the playlist search within GLOBAL_SEARCH_TIMEOUT
GLOBAL_SEARCH_LIMIT = 20
# a podcast's episode list is kept until the podcast goes unused this long, and kept current
# from the first page of its listing
EPISODE_LIST_EXPIRATION = 30 * 24 * 3600
# seconds an episode list is served without checking Spotify, so the background jobs check a
# list at most about twice a day
EPISODE_LIST_CHECK_INTERVAL = 12 * 3600
# seconds between two requests for the page with the oldest unplayed episode of a list
EPISODE_PROGRESS_CHECK_INTERVAL = 3600
# episodes per page of a show's episode listing, the most Spotify returns
EPISODE_PAGE_SIZE = 50
# seconds after which a change of a library listing has all its pages read again, as its
# entries beyond the first page are otherwise never read again
LIBRARY_FULL_READ_INTERVAL = 7 * 24 * 3600

# OAuth Settings
SCOPE = [
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-public",
    "playlist-modify-private",
    "user-follow-modify",
    "user-follow-read",
    "user-library-read",
    "user-library-modify",
    "user-read-private",
    "user-read-email",
    "user-top-read",
    "app-remote-control",
    "streaming",
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-playback-position",
    "user-read-recently-played",
]

# Other Constants
LIKED_SONGS_FAKE_PLAYLIST_ID_PREFIX = "liked_songs"

# Cache entry with the ids of the liked songs that Spotify lists as a copy, per copy id
CACHE_KEY_LIKED_SONG_ORIGINALS = "liked_song_originals"

# Item types requested from a playlist, so episodes come back as episode objects
PLAYLIST_ITEM_TYPES = "track,episode"

# Most items Spotify returns per request for a playlist
PLAYLIST_PAGE_SIZE = 50

# Most items Spotify accepts per request to remove them from a playlist
PLAYLIST_REMOVE_LIMIT = 100
