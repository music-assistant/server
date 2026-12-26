"""Constants of the provider proxy client."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from aiohttp import ClientTimeout

from music_assistant.constants import CONF_CORE

DOMAIN: Final = "provider_proxy"

# the address of the hosted provider proxy; empty keeps the proxy switched off
PROXY_BASE_URL: Final = "https://proxy.music-assistant.io"
# a developer's own proxy, which also switches the proxy on
PROXY_URL_ENV: Final = "MASS_PROVIDER_PROXY_URL"

# where this install's proxy identity is stored, next to the controller's config values
IDENTITY_CONFIG_KEY: Final = f"{CONF_CORE}/{DOMAIN}/identity"
REGISTRATION_TASK_ID: Final = "provider_proxy_register"

# set on every answer that comes from the provider; of the proxy's own answers only its 502
# and 503 carry it
X_CACHE: Final = "X-Cache"
# the X-Cache answer the proxy never charges points for; any other may follow a fetch it led,
# also a stale one, served when that fetch failed
X_CACHE_HIT: Final = "HIT"
# the reasons of a ProxyUnavailableError that are a failure rather than a refusal: the proxy
# may have led the request's fetch, and charged for it, before it failed
FAILURE_REASONS: Final = frozenset({"proxy_error", "unreachable"})
# in the body of the proxy's own 503, which did not ask the provider and asks to try again
NOT_SERVED_MARKER: Final = b"Not served; retry"

# the proxy gives up on a provider after 10 seconds
PROXY_TIMEOUT: Final = ClientTimeout(total=15, connect=5)
# the proxy answers an aggregate with what it has after 5 seconds; the rest is for the
# connection and a body of a few hundred KB
AGGREGATE_TIMEOUT: Final = ClientTimeout(total=8, connect=3)
# a token is renewed when less than this many seconds of it are left
TOKEN_RENEW_MARGIN: Final = 60
# lifetime of a signed request for a token, the proxy accepts at most 300 seconds
ASSERTION_LIFETIME: Final = 60
# how long token requests pause after the proxy refused one without saying how long
TOKEN_REFUSED_WAIT: Final = 900
# the wait when the proxy asks to wait without saying how long
DEFAULT_RETRY_AFTER: Final = 60

# the points per minute the proxy budget of an install refills with, and the reserve it holds on
# top of them
PROXY_POINTS_PER_MINUTE: Final = 60
PROXY_RESERVE_POINTS: Final = 300
# the points per minute background work may spend, and the most it may save up for a burst:
# half of each, so user requests always find points left
BACKGROUND_POINTS_PER_MINUTE: Final = PROXY_POINTS_PER_MINUTE // 2
BACKGROUND_MAX_SAVED_POINTS: Final = PROXY_RESERVE_POINTS // 2
# the points a background aggregate leaves for the other background lookups: one minute's refill
# short of all that may be saved up, as a refused aggregate costs nothing and a refused lookup fails
BACKGROUND_POINTS_KEPT_FROM_AGGREGATES: Final = (
    BACKGROUND_MAX_SAVED_POINTS - BACKGROUND_POINTS_PER_MINUTE
)
# the most points one aggregate costs, one per mirror request it fetched
AGGREGATE_MAX_COST: Final = 12
# the proxy's price for a new key, as the proxy charges it: a miss costs 4x until 24 hours after
# the key's registration, 2x until 72 hours, then 1x; a key registered before the end of the
# proxy's rollout pays 1x from the start
NEW_KEY_PRICE_STEPS: Final = ((24 * 3600, 4), (72 * 3600, 2))
NEW_KEY_PRICE_EXEMPT_BEFORE: Final = datetime(2027, 2, 1, tzinfo=UTC).timestamp()

# one refused aggregate query is an item with a value the proxy does not take; this many in a
# row are a bug on one side
AGGREGATE_REFUSALS_TO_STOP: Final = 10

# the first registration waits a random part of this, so a release does not register every
# install at once
REGISTRATION_SPREAD: Final = 600
# a failed registration is tried again after this, plus a random part of the spread below
REGISTRATION_RETRY: Final = 3600
REGISTRATION_RETRY_SPREAD: Final = 1800

# how long a provider the proxy does not serve goes directly before it is tried again
NOT_SERVED_WAIT: Final = 3600

# a circuit breaker opens after this many failures in a row and stays open for the pause,
# which doubles with each failed try up to the maximum
BREAKER_THRESHOLD: Final = 3
BREAKER_PAUSE: Final = 60
BREAKER_MAX_PAUSE: Final = 900
