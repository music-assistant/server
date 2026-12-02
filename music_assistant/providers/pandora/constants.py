"""Constants for the Pandora music provider."""

# API Endpoints
API_HOST = "https://www.pandora.com/api"
API_BASE = f"{API_HOST}/v1"
CATALOG_ANNOTATE_ENDPOINT = f"{API_HOST}/v4/catalog/annotateObjects"
CATALOG_DETAILS_ENDPOINT = f"{API_HOST}/v4/catalog/getDetails"
LOGIN_ENDPOINT = f"{API_BASE}/auth/login"
STATIONS_ENDPOINT = f"{API_BASE}/station/getStations"
PLAYLIST_FRAGMENT_ENDPOINT = f"{API_BASE}/playlist/getFragment"
PLAYBACK_SOURCE_ENDPOINT = f"{API_BASE}/playback/source"
PLAYBACK_RESUMED_ENDPOINT = f"{API_BASE}/station/playbackResumed"
ADD_FEEDBACK_ENDPOINT = f"{API_BASE}/station/addFeedback"
DELETE_FEEDBACK_ENDPOINT = f"{API_BASE}/station/deleteFeedback"
# errorString of the HTTP 400 deleteFeedback answers for an id Pandora no longer holds
FEEDBACK_NOT_FOUND_ERROR = "FEEDBACK_DOES_NOT_EXIST"

SOD_SEARCH_ENDPOINT = f"{API_HOST}/v3/sod/search"
CATALOG_ART_BASE_URL = "https://content-images.p-cdn.com/"

# Request rate per provider instance. Pandora publishes no limit for its web API; four per
# second lets the longest recovery go out without waiting: a request answered 401, the CSRF
# fetch and login that follow, and the retry.
API_RATE_LIMIT = 4
API_RATE_PERIOD = 1.0
# How long to hold requests back after a 429 that names no Retry-After
RATE_LIMIT_COOLDOWN = 30
# Catalogue records only enrich a station's tracks, so the station waits no longer for them
ANNOTATE_TIMEOUT = 5

# Pandora Error Code Categories
# Authentication and authorization failures
AUTH_ERRORS = {12, 13, 1001, 1002, 1003}
# Missing stations, tracks, or other media
NOT_FOUND_ERRORS = {4, 5, 1006}
# Temporary service unavailability
UNAVAILABLE_ERRORS = {1, 9, 10, 34, 1000}

# Pandora API Error Code Descriptions
PANDORA_ERROR_CODES = {
    0: "Internal error",
    1: "Maintenance mode",
    2: "URL parameter missing method",
    3: "URL parameter missing auth_token",
    4: "URL parameter missing partner_id",
    5: "URL parameter missing user_id",
    6: "Secure protocol required",
    7: "Certificate required",
    8: "Parameter type mismatch",
    9: "Parameter missing",
    10: "Parameter value invalid",
    11: "API version not supported",
    12: "Invalid username",
    13: "Invalid password",
    14: "Listener not authorized",
    15: "Partner not authorized",
    1000: "Read only mode",
    1001: "Invalid auth token",
    1002: "Invalid partner login",
    1003: "Listener not authorized",
    1004: "Partner not authorized",
    1005: "Station limit reached",
    1006: "Station does not exist",
    1009: "Device not found",
    1010: "Partner not authorized",
    1011: "Invalid username",
    1012: "Invalid password",
    1023: "Device model invalid",
    1035: "Explicit pin incorrect",
    1036: "Explicit pin malformed",
    1037: "Device already associated to account",
    1039: "Device not found",
}

RETRY_REASON_AUTH = "auth"
RETRY_REASON_STREAM_VIOLATION = "stream_violation"
# For a request that must not stop playback on another device of the account
NO_STREAM_TAKEOVER = frozenset({RETRY_REASON_STREAM_VIOLATION})

CONF_TAKEOVER_ACTION = "takeover_stream"
CONF_QUALITY = "quality"
QUALITY_HIGH = "high"
QUALITY_STANDARD = "standard"

ACCOUNT_FLAG_HIGH_QUALITY = "highQualityStreamingAvailable"
ACCOUNT_FLAG_ON_DEMAND = "onDemand"

STREAM_IN_USE_MESSAGE = (
    "Pandora is already playing on another device. Use 'Take over stream' on the provider "
    "configuration page to play here instead."
)
NO_ON_DEMAND_MESSAGE = "On-demand playback is not available on this Pandora account"

# Catalogue records only change when Pandora corrects them
CATALOG_CACHE_EXPIRATION = 3600 * 24
SEARCH_CACHE_EXPIRATION = 3600

# Web client identity fields sent to /api/v1/playback/source for on-demand playback
WEB_CLIENT_VERSION = "1.301.0"
WEB_DEVICE_CODE = "1880"
WEB_VENDOR_ID = 100

# Feedback sent to Pandora, kept per track so clearing a like or dislike can remove it again:
# Pandora deletes feedback by its id, and the fragment that held the track is long gone by then
CACHE_CATEGORY_FEEDBACK = 1
FEEDBACK_CACHE_EXPIRATION = 86400 * 365 * 10
