"""This install's account with the provider proxy: its stored key, registration and tokens."""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass
from time import monotonic, time
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, hdrs
from music_assistant_models.errors import InvalidDataError

from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER, parse_retry_after

from .constants import (
    DEFAULT_RETRY_AFTER,
    DOMAIN,
    IDENTITY_CONFIG_KEY,
    NEW_KEY_PRICE_EXEMPT_BEFORE,
    NEW_KEY_PRICE_STEPS,
    PROXY_TIMEOUT,
    REGISTRATION_RETRY,
    REGISTRATION_RETRY_SPREAD,
    REGISTRATION_SPREAD,
    REGISTRATION_TASK_ID,
    TOKEN_REFUSED_WAIT,
    TOKEN_RENEW_MARGIN,
)
from .identity import generate_key, key_from_text, key_to_text, public_jwk, sign_assertion

if TYPE_CHECKING:
    import logging

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from music_assistant.mass import MusicAssistant


class ProxyUnavailableError(Exception):
    """The proxy cannot answer a request now, so it goes directly to the provider."""

    def __init__(self, reason: str, *, shared: bool = False) -> None:
        """
        Initialize the error.

        :param reason: Why the proxy cannot be used, as counted in the diagnostics.
        :param shared: Whether this is the failure of another request's token request, which
            this request waited for.
        """
        super().__init__(reason)
        self.reason = reason
        self.shared = shared


def new_key_price_multiplier(registered_at: float | None, now: float) -> int:
    """
    Return how many times its miss cost the proxy charges a key, at its price for a new key.

    :param registered_at: When the proxy registered the key, in Unix seconds; None when unknown,
        which counts as a key registered before the end of the proxy's rollout.
    :param now: The current time, in Unix seconds.
    """
    if registered_at is None or registered_at < NEW_KEY_PRICE_EXEMPT_BEFORE:
        return 1
    age = now - registered_at
    return next((multiplier for until, multiplier in NEW_KEY_PRICE_STEPS if age < until), 1)


@dataclass(slots=True)
class _Identity:
    """The install's key, and what the proxy knows of it."""

    key: Ed25519PrivateKey
    # the base URL of the proxy the key is registered with
    registered_with: str | None = None
    # the base URL of a proxy that revoked the key
    revoked_by: str | None = None
    # when the proxy registered the key, in Unix seconds, as the proxy answered its registration
    registered_at: float | None = None


class ProxyClient:
    """Keeps this install's key with the proxy, registers it, and gets tokens with it."""

    def __init__(self, mass: MusicAssistant, base_url: str, logger: logging.Logger) -> None:
        """
        Initialize the client; the key is created only once a token is needed.

        :param mass: The Music Assistant instance.
        :param base_url: The proxy's base URL, without a trailing slash.
        :param logger: The logger of the provider proxy.
        """
        self._mass = mass
        self._base_url = base_url
        self._logger = logger
        self._identity: _Identity | None = None
        self._identity_loaded = False
        # a registration is scheduled or running; a failed one schedules the next itself
        self._registration_scheduled = False
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        # monotonic time until which no token is asked for, after the proxy refused one
        self._token_wait_until = 0.0
        self._token_refusal_logged = False
        # the last failed token request, which the requests that waited for it share
        self._token_failed_at = 0.0
        self._token_failure = ""

    @property
    def registered(self) -> bool:
        """Return whether the key is registered with this proxy."""
        identity = self._load_identity()
        return identity is not None and identity.registered_with == self._base_url

    @property
    def revoked(self) -> bool:
        """Return whether this proxy revoked the key."""
        identity = self._load_identity()
        return identity is not None and identity.revoked_by == self._base_url

    @property
    def price_multiplier(self) -> int:
        """Return how many times its miss cost the proxy charges this install's key now."""
        identity = self._load_identity()
        return new_key_price_multiplier(identity.registered_at if identity else None, time())

    @property
    def token_valid(self) -> bool:
        """Return whether a token is held that is not about to expire."""
        return self._token is not None and monotonic() < self._token_expires_at - TOKEN_RENEW_MARGIN

    async def get_token(self, rejected: str | None = None) -> str:
        """
        Return a token for the proxy's provider endpoints.

        :param rejected: A token the proxy just refused, which is never returned again; a new
            one is fetched unless another request already did.
        :raises ProxyUnavailableError: No token can be had now.
        """
        asked_at = monotonic()
        async with self._token_lock:
            if self._token_failed_at > asked_at:
                # the token request this one waited for failed: do not ask again right away
                raise ProxyUnavailableError(self._token_failure, shared=True)
            if self._token == rejected:
                self._token = None
            if self._token is not None and self.token_valid:
                return self._token
            try:
                return await self._fetch_token()
            except ProxyUnavailableError as err:
                self._token_failed_at = monotonic()
                self._token_failure = err.reason
                raise

    async def _fetch_token(self) -> str:
        """Ask the proxy for a token, registering the key again when the proxy lost it."""
        identity = self._registered_identity()
        if monotonic() < self._token_wait_until:
            raise ProxyUnavailableError("unauthorized")
        status, answer, retry_after = await self._post_token(identity.key)
        if status == 401 and answer.get("reason") == "not_registered":
            identity.registered_with = None
            self._save_identity(identity)
            if not await self._register(identity):
                raise ProxyUnavailableError("not_registered")
            status, answer, retry_after = await self._post_token(identity.key)
        token, expires_in = answer.get("access_token"), answer.get("expires_in")
        if status == 200 and isinstance(token, str) and token and isinstance(expires_in, int):
            self._token = token
            self._token_expires_at = monotonic() + expires_in
            self._token_refusal_logged = False
            return token
        if status == 401 and answer.get("reason") == "revoked":
            identity.revoked_by = self._base_url
            self._save_identity(identity)
            self._logger.warning(
                "The provider proxy no longer accepts this server, "
                "requests go directly to the providers from now on"
            )
            raise ProxyUnavailableError("revoked")
        wait = retry_after or (
            DEFAULT_RETRY_AFTER if status == 429 or status >= 500 else TOKEN_REFUSED_WAIT
        )
        self._token_wait_until = monotonic() + wait
        if not self._token_refusal_logged:
            self._token_refusal_logged = True
            self._logger.warning(
                "The provider proxy refused a token (%s %s: %s), "
                "requests go directly to the providers for %s seconds",
                status,
                answer.get("error"),
                answer.get("error_description"),
                wait,
            )
        raise ProxyUnavailableError("unauthorized")

    def _registered_identity(self) -> _Identity:
        """
        Return the key, creating it on first use, once it is registered with this proxy.

        :raises ProxyUnavailableError: The key is revoked, or not registered yet.
        """
        identity = self._load_identity() or self._create_identity()
        if identity.revoked_by == self._base_url:
            raise ProxyUnavailableError("revoked")
        if identity.registered_with != self._base_url:
            self._schedule_registration(_jitter(REGISTRATION_SPREAD))
            raise ProxyUnavailableError("not_registered")
        return identity

    async def _register(self, identity: _Identity) -> bool:
        """Register the key with the proxy; on failure a later try is scheduled."""
        registration = {
            "jwks": {"keys": [public_jwk(identity.key)]},
            "token_endpoint_auth_method": "private_key_jwt",
            "grant_types": ["client_credentials"],
            "software_id": "music-assistant",
            "software_version": self._mass.version,
        }
        try:
            status, answer, retry_after = await self._post("/register", json=registration)
        except ProxyUnavailableError:
            status, answer, retry_after = 0, {}, 0
        if status in (200, 201):
            identity.registered_with = self._base_url
            identity.registered_at = _unix_time(answer.get("client_id_issued_at"))
            self._save_identity(identity)
            self._logger.info("Registered this server with the provider proxy")
            return True
        delay = max(retry_after, REGISTRATION_RETRY) + _jitter(REGISTRATION_RETRY_SPREAD)
        if status == 429:
            self._logger.info(
                "The provider proxy has no room for this server yet, trying again in %s minutes",
                round(delay / 60),
            )
        else:
            self._logger.warning(
                "Registering with the provider proxy failed (%s), trying again in %s minutes",
                status or "unreachable",
                round(delay / 60),
            )
        # replaces a registration scheduled in the meantime: the proxy's wait comes first
        self._registration_scheduled = True
        self._mass.call_later(delay, self._register_when_due, task_id=REGISTRATION_TASK_ID)
        return False

    async def _register_when_due(self) -> None:
        """Register the key, unless that happened or became pointless in the meantime."""
        identity = self._load_identity()
        if (
            identity is not None
            and self._base_url not in (identity.registered_with, identity.revoked_by)
            and not await self._register(identity)
        ):
            # the failed registration scheduled the next one
            return
        self._registration_scheduled = False

    def _schedule_registration(self, delay: float) -> None:
        """Schedule one registration, unless one is scheduled or running already."""
        if self._registration_scheduled:
            return
        self._registration_scheduled = True
        self._mass.call_later(delay, self._register_when_due, task_id=REGISTRATION_TASK_ID)

    async def _post_token(self, key: Ed25519PrivateKey) -> tuple[int, dict[str, Any], int]:
        """Exchange a signed assertion for a token; return status, answer and Retry-After."""
        form = {
            "grant_type": "client_credentials",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": sign_assertion(key, self._base_url),
        }
        return await self._post("/token", data=form)

    async def _post(self, path: str, **kwargs: Any) -> tuple[int, dict[str, Any], int]:
        """
        Post to one of the proxy's own endpoints; return status, JSON answer and Retry-After.

        :raises ProxyUnavailableError: The proxy could not be reached.
        """
        try:
            async with self._mass.http_session.post(
                f"{self._base_url}{path}", timeout=PROXY_TIMEOUT, middlewares=(), **kwargs
            ) as resp:
                try:
                    answer = await resp.json(content_type=None)
                except ValueError:
                    answer = None
                retry_after = parse_retry_after(resp.headers.get(hdrs.RETRY_AFTER))
                return (
                    resp.status,
                    answer if isinstance(answer, dict) else {},
                    min(retry_after, MAX_RETRY_AFTER),
                )
        except (ClientError, TimeoutError) as err:
            raise ProxyUnavailableError("unreachable") from err

    def _load_identity(self) -> _Identity | None:
        """Return the stored identity; one that is missing or unreadable counts as none."""
        if not self._identity_loaded:
            self._identity_loaded = True
            self._identity = self._read_identity()
        return self._identity

    def _read_identity(self) -> _Identity | None:
        """Read the identity from the settings."""
        stored = self._mass.config.get(IDENTITY_CONFIG_KEY)
        if not isinstance(stored, dict) or not isinstance(stored.get("private_key"), str):
            return None
        try:
            key = key_from_text(self._mass.config.decrypt_string(stored["private_key"]))
        except InvalidDataError, ValueError:
            return None
        registered_with = stored.get("registered_with")
        revoked_by = stored.get("revoked_by")
        return _Identity(
            key,
            registered_with if isinstance(registered_with, str) else None,
            revoked_by if isinstance(revoked_by, str) else None,
            _unix_time(stored.get("registered_at")),
        )

    def _create_identity(self) -> _Identity:
        """Create and store a new key."""
        identity = _Identity(generate_key())
        self._identity = identity
        self._save_identity(identity)
        return identity

    def _save_identity(self, identity: _Identity) -> None:
        """Store the identity with the key encrypted."""
        # the identity lives next to the config values, so the block must parse as a CoreConfig
        self._mass.config.ensure_core_config_base(DOMAIN)
        self._mass.config.set(
            IDENTITY_CONFIG_KEY,
            {
                "private_key": self._mass.config.encrypt_string(key_to_text(identity.key)),
                "registered_with": identity.registered_with,
                "revoked_by": identity.revoked_by,
                "registered_at": identity.registered_at,
            },
        )


def _unix_time(value: Any) -> float | None:
    """Return a time in Unix seconds, or None for a value that is no such time."""
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 < value < math.inf:
        return value
    return None


def _jitter(spread: float) -> float:
    """Return a random wait up to the spread, so installs do not all call at once."""
    return random.uniform(0, spread)  # noqa: S311 - spreads load, no security purpose
