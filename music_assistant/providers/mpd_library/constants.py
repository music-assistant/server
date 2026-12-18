"""Constants for the MPD Library provider."""

from __future__ import annotations

from typing import Final

DOMAIN: Final[str] = "mpd_library"

CONF_HOST: Final[str] = "host"
CONF_AUDIO_ACCESS: Final[str] = "audio_access"
CONF_MUSIC_DIRECTORY: Final[str] = "music_directory"
CONF_HTTP_BASE_URL: Final[str] = "http_base_url"

ACCESS_LOCAL: Final[str] = "local"
ACCESS_HTTP: Final[str] = "http"

DEFAULT_PORT: Final[int] = 6600

# filter expressions and the "window" argument need MPD 0.21
MIN_MPD_VERSION: Final[tuple[int, int]] = (0, 21)

CONNECT_TIMEOUT: Final[float] = 10
# a page of the database walk on a big library on a slow server can take a while
COMMAND_TIMEOUT: Final[float] = 30
RECONNECT_DELAY: Final[float] = 10
# seconds the setup flow waits for a song from the HTTP server
VERIFY_TIMEOUT: Final[float] = 10
# seconds to wait after MPD reports a change before syncing, so a running update settles first
SYNC_DEBOUNCE: Final[float] = 30

# songs per request when walking the database; listallinfo would overflow MPD's output buffer
SYNC_PAGE_SIZE: Final[int] = 1000
# bytes per chunk of a picture; MPD's default of 8 KiB takes many round trips per cover
BINARY_LIMIT: Final[int] = 1024 * 1024

# the browse path below which the folders of the music directory are listed
FOLDERS_PATH: Final[str] = "folders"

# matches every song of the database
ALL_SONGS_FILTER: Final[str] = '(base "")'
