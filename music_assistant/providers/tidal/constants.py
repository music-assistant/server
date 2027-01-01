"""Constants for the Tidal music provider."""

# API URLs
from typing import Final

BASE_URL = "https://api.tidal.com/v1"
OPEN_API_URL = "https://openapi.tidal.com/v2"
BROWSE_URL = "https://tidal.com/browse"
RESOURCES_URL = "https://resources.tidal.com/images"
# Base host for the /pages/* feed.
WEB_BASE_URL = "https://tidal.com/v1"
SESSIONS_URL = f"{BASE_URL}/sessions"

# Official API (JSON:API)
JSONAPI_CONTENT_TYPE = "application/vnd.api+json"

# Item payload errors that make one resource unusable without invalidating its collection.
SKIPPABLE_ITEM_ERRORS: Final[tuple[type[Exception], ...]] = (
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)

# Authentication
AUTH_URL = "https://auth.tidal.com/v1/oauth2"
# OAuth scopes requested for the device flow (read, write, subscription).
AUTH_SCOPE = "r_usr w_usr w_sub"

# API paths (relative to BASE_URL unless used with an explicit base_url)
PLAYLISTS = "playlists"
PAGES_MIX = "pages/mix"

DOMAIN = "tidal"

# Config keys
CONF_AUTH_TOKEN = "auth_token"  # noqa: S105 - config key
CONF_REFRESH_TOKEN = "refresh_token"  # noqa: S105 - config key
CONF_USER_ID = "user_id"
CONF_EXPIRY_TIME = "expiry_time"
CONF_QUALITY = "quality"
CONF_DOLBY_ATMOS = "dolby_atmos"
# setup data: the Dolby Atmos setting that the cached items and supplied loudness were made with
CONF_DOLBY_ATMOS_APPLIED = "dolby_atmos_applied"

# Cache keys
CACHE_CATEGORY_RECOMMENDATIONS: Final[int] = 1
CACHE_CATEGORY_ISRC_MAP: Final[int] = 2
CACHE_CATEGORY_COLLECTION_ORIGINAL_ID: Final[int] = 3
TRACK_REDIRECT_EXPIRATION: Final[int] = 86400 * 90

# Max items fetched for one page module (feed modules embed only the first page)
MAX_PAGE_MODULE_ITEMS: Final[int] = 50

# Virtual playlist IDs
FAVORITE_TRACKS_PLAYLIST_ID: Final[str] = "favorite_tracks"

# Tidal mediaTags value marking a hi-res (24 bit) release, and the bit depths it implies
MEDIA_TAG_HIRES_LOSSLESS: Final[str] = "HIRES_LOSSLESS"
BIT_DEPTH_HIRES: Final[int] = 24
BIT_DEPTH_LOSSLESS: Final[int] = 16

# Tidal mediaTags values that mark a lossless release; v1 has two spellings of the hi-res one
LOSSLESS_MEDIA_TAGS: Final[frozenset[str]] = frozenset(
    {"LOSSLESS", MEDIA_TAG_HIRES_LOSSLESS, "HI_RES_LOSSLESS"}
)
