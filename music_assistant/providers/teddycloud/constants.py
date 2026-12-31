"""Constants for the TeddyCloud music provider."""

from __future__ import annotations

from typing import Final

# Provider-specific config entry key (the TeddyCloud server base URL).
CONF_URL: Final[str] = "url"

# TeddyCloud HTTP API.
TAG_INDEX_PATH: Final[str] = "/api/getTagIndex"
AUTH_LOGIN_PATH: Final[str] = "/api/auth/login"
AUTH_STATUS_PATH: Final[str] = "/api/auth/status"
CONTENT_DOWNLOAD_PATH: Final[str] = "/content/download"

# A TAF (Tonie Audio Format) file is an OGG/Opus stream with a fixed 4096-byte protobuf
# header prepended. TeddyCloud serves it header-stripped with ?skip_header=true; the raw
# header is read (once, cached) to derive the total duration.
TAF_HEADER_SIZE: Final[int] = 4096

# Fallback author/publisher for tags without a recognised series (e.g. custom tonies).
DEFAULT_ARTIST: Final[str] = "TeddyCloud"

# After a failed sign-in, wait this long (seconds) before trying again. TeddyCloud locks
# an address out for 10 minutes after 5 failed sign-ins, so never retry faster than that.
LOGIN_RETRY_DELAY: Final[int] = 600

# How long (seconds) to keep the parsed tag index in memory before refetching.
TAG_CACHE_TTL: Final[int] = 60

# Derived total durations are persisted via mass.cache so they survive restarts. Tonie
# content is immutable (the cache is keyed by audio_id), so keep it around for a long time.
# Use a dedicated category (not the controller's default 0) to avoid any future overlap.
CACHE_CATEGORY_DURATION: Final[int] = 2
DURATION_CACHE_TTL: Final[int] = 86400 * 365
