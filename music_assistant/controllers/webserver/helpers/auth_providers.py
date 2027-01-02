"""Authentication provider base classes and implementations."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from abc import ABC, abstractmethod
from base64 import b64encode
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, TypedDict, cast
from urllib.parse import urlparse

from aiohttp import ClientConnectorError
from hass_client import HomeAssistantClient
from hass_client.exceptions import BaseHassClientError, NotConnected
from hass_client.utils import base_url, get_auth_url, get_token, get_websocket_url
from mashumaro import DataClassDictMixin, field_options
from music_assistant_models.auth import AuthProviderType, User, UserRole
from music_assistant_models.errors import AuthenticationFailed, InvalidDataError, RateLimited
from music_assistant_models.translations import resolve_translation

from music_assistant.constants import (
    CONF_AUTH_ALLOW_SELF_REGISTRATION,
    HOMEASSISTANT_SYSTEM_USER,
    MASS_LOGGER_NAME,
)
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.images import (
    detect_image_content_format,
    get_image_thumb,
    invalidate_cached_image,
)
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.helpers.util import is_public_url, join_task

if TYPE_CHECKING:
    from hass_client.models import TokenDetails

    from music_assistant import MusicAssistant
    from music_assistant.controllers.webserver.auth import AuthenticationManager
    from music_assistant.controllers.webserver.helpers.login_flow import PendingLogin
    from music_assistant.providers.hass import HomeAssistantProvider


LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.auth")

# Progressive (failed attempts, delay in seconds) tiers applied to a single rate limit key
DEFAULT_DELAY_TIERS: Final[tuple[tuple[int, int], ...]] = ((3, 30), (6, 60), (10, 120), (15, 300))
DEFAULT_TRACKING_WINDOW: Final = timedelta(minutes=30)
# Tracked keys before expired ones are swept from the rate limiter's bookkeeping
PRUNE_THRESHOLD: Final = 128
# Salt for the password hash of a login with an unknown username
UNKNOWN_USER_ID: Final = "unknown-user"
# Seconds the URLs Home Assistant reports for itself are reused, and after a failed lookup
HA_NETWORK_URLS_TTL: Final = 300
HA_NETWORK_URLS_RETRY: Final = 30
# Longest username and password a password sign-in accepts
CREDENTIAL_MAX_LENGTH: Final = 1024
# The longest side in pixels, and the longest data URL, of a stored Home Assistant picture
HA_PICTURE_SIZE: Final = 128
HA_PICTURE_MAX_LENGTH: Final = 32 * 1024
# Seconds before a Home Assistant picture that could not be stored is read again
HA_PICTURE_RETRY_DELAY: Final = 300
HA_UPLOADED_PICTURE_PREFIX: Final = "/api/image/serve/"
HTTP_URL_RE: Final = re.compile(r"https?://[^/]+(?P<path>/.*)")
HA_LINK_REFUSED_MESSAGE: Final = (
    "This Home Assistant account can not be linked to the Music Assistant account with the "
    "same username. Please ask an administrator."
)


class HomeAssistantLinkRefused(AuthenticationFailed):
    """Raised when a Home Assistant account may not sign in as the user matching its name."""


def normalize_username(username: str) -> str:
    """
    Normalize username to lowercase for case-insensitive comparison.

    :param username: The username to normalize.
    :return: Normalized username (lowercase, stripped).
    """
    return username.strip().lower()


async def get_ha_user_details(
    mass: MusicAssistant, ha_user_id: str, wait_timeout: float = 10.0
) -> tuple[str | None, str | None, str | None]:
    """
    Get user username, display name and picture path from Home Assistant.

    Uses the existing HA provider connection (which has admin access) to fetch
    user details from config/auth/list and the person entity.

    :param mass: MusicAssistant instance.
    :param ha_user_id: Home Assistant user ID.
    :param wait_timeout: Maximum time to wait for HA provider to become available (default 10s).
    :return: Tuple of (username, display_name, picture_path) or all None if not found.
    """
    # Wait for the HA provider to become available using event-based signaling
    try:
        await asyncio.wait_for(mass.get_provider_ready_event("hass").wait(), timeout=wait_timeout)
    except TimeoutError:
        LOGGER.debug(
            "HA provider not available after %.1fs, cannot fetch user details", wait_timeout
        )
        return None, None, None

    hass_prov = mass.get_provider("hass")
    if hass_prov is None or not hass_prov.available:
        LOGGER.debug("HA provider not available, cannot fetch user details")
        return None, None, None

    hass_prov = cast("HomeAssistantProvider", hass_prov)
    return await hass_prov.get_user_details(ha_user_id)


async def get_ha_user_role(
    mass: MusicAssistant, ha_user_id: str, wait_timeout: float = 10.0
) -> UserRole:
    """
    Get user role based on Home Assistant admin status.

    :param mass: MusicAssistant instance.
    :param ha_user_id: The Home Assistant user ID to check.
    :param wait_timeout: Maximum time to wait for HA provider to become available (default 10s).
    """
    try:
        # Wait for the HA provider to become available using event-based signaling
        try:
            await asyncio.wait_for(
                mass.get_provider_ready_event("hass").wait(), timeout=wait_timeout
            )
        except TimeoutError:
            raise RuntimeError(f"Home Assistant provider not available after {wait_timeout}s")

        hass_prov = mass.get_provider("hass")
        if hass_prov is None or not hass_prov.available:
            raise RuntimeError("Home Assistant provider not available")  # noqa: TRY301 - converted to AuthenticationFailed below

        if TYPE_CHECKING:
            hass_prov = cast("HomeAssistantProvider", hass_prov)
        # Query HA for user list to check admin status
        try:
            result = await hass_prov.hass.send_command("config/auth/list")
        except NotConnected as err:
            # its own message is empty
            raise RuntimeError("the Home Assistant plugin is not connected") from err
        if not result:
            raise RuntimeError("Failed to retrieve user list from Home Assistant")  # noqa: TRY301 - converted to AuthenticationFailed below
        for ha_user in result:
            if ha_user.get("id") == ha_user_id:
                # User is admin if they have "system-admin" in their group_ids
                group_ids = ha_user.get("group_ids", [])
                if "system-admin" in group_ids:
                    LOGGER.debug("HA user %s is admin, granting ADMIN role", ha_user_id)
                    return UserRole.ADMIN
                return UserRole.USER
        raise RuntimeError(f"HA user ID {ha_user_id} not found in user list")  # noqa: TRY301 - converted to AuthenticationFailed below
    except Exception as err:
        msg = f"Failed to check HA admin status: {err}"
        raise AuthenticationFailed(msg) from err


async def get_or_create_ha_user(
    mass: MusicAssistant,
    ha_user_id: str,
    username: str,
    display_name: str | None,
    picture_path: str | None,
    *,
    allow_create: bool,
) -> User | None:
    """
    Get the user of a Home Assistant account, linking or creating it as needed.

    A user not yet linked to the Home Assistant account is matched by username. An enabled
    user gets its display name refreshed from the given details, a disabled user is returned
    untouched for the caller to refuse.

    An enabled user without a picture gets the one of Home Assistant, which is stored in the
    background: the returned user does not have it yet.

    :param mass: MusicAssistant instance.
    :param ha_user_id: Home Assistant user ID.
    :param username: Username to match an unlinked user by, and to create a new user with.
    :param display_name: Display name from Home Assistant, if any.
    :param picture_path: Path of the user's picture on Home Assistant, if any.
    :param allow_create: Whether to create a user when none matches.
    :return: The user, which may be a disabled one, or None if none matches and
        allow_create is False.
    :raises AuthenticationFailed: If the role of a new user can not be read from Home Assistant.
    :raises HomeAssistantLinkRefused: If the user matched by username may not be linked to the
        Home Assistant account, or the username is reserved.
    """
    auth = mass.webserver.auth
    # Check if user already linked to HA
    user = await auth.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT, ha_user_id, include_disabled=True
    )
    linked = user is not None
    if not user:
        # Check if a user with this username already exists (from built-in provider)
        user = await auth.get_user_by_username(username, include_disabled=True)
    if user:
        # A disabled user is left untouched, the caller refuses its sign-in
        if not user.enabled:
            return user
        if not linked:
            # User exists with this username - link them to HA provider
            await _ensure_ha_username_link_allowed(mass, user, ha_user_id)
            await auth.link_user_to_provider(user, AuthProviderType.HOME_ASSISTANT, ha_user_id)
            LOGGER.info(
                "Linked Home Assistant user %s to Music Assistant user %s by username",
                ha_user_id,
                user.user_id,
            )
        # Update user with HA details if available (HA is source of truth)
        if display_name:
            user = await auth.update_user(user, display_name=display_name)
        _schedule_ha_picture(mass, user, picture_path)
        return user

    if not allow_create:
        return None

    username = normalize_username(username)
    if username == HOMEASSISTANT_SYSTEM_USER:
        LOGGER.warning(
            "Refused to create a user for Home Assistant user %s: the username is reserved",
            ha_user_id,
        )
        raise HomeAssistantLinkRefused(
            HA_LINK_REFUSED_MESSAGE, translation_key="home_assistant_link_refused"
        )

    # Determine role based on HA admin status
    role = await get_ha_user_role(mass, ha_user_id)

    # Create new user
    user = await auth.create_user(
        username=username,
        role=role,
        display_name=display_name or username,
    )

    # Link to Home Assistant
    await auth.link_user_to_provider(user, AuthProviderType.HOME_ASSISTANT, ha_user_id)

    _schedule_ha_picture(mass, user, picture_path)
    return user


class LoginRateLimiter:
    """Rate limiter for login attempts to prevent brute force attacks."""

    def __init__(
        self,
        delay_tiers: Sequence[tuple[int, int]] = DEFAULT_DELAY_TIERS,
        tracking_window: timedelta = DEFAULT_TRACKING_WINDOW,
        warn_threshold: int = 10,
        alert_threshold: int = 20,
        subject: str = "username",
    ) -> None:
        """
        Initialize the rate limiter.

        :param delay_tiers: (failed attempts, delay in seconds) pairs in ascending order of
            attempts. The highest tier whose attempt count is reached sets the delay.
        :param tracking_window: How long a failed attempt keeps counting towards the tiers.
        :param warn_threshold: Failed attempts for one key before suspicious activity is logged.
        :param alert_threshold: Failed attempts for one key before a stronger warning is logged.
        :param subject: What the keys of this limiter identify, used in log messages.
        """
        # Track failed attempts per key: {key: [timestamp1, timestamp2, ...]}
        self._failed_attempts: dict[str, list[datetime]] = {}
        self._delay_tiers = tuple(delay_tiers)
        self._tracking_window = tracking_window
        self._warn_threshold = warn_threshold
        self._alert_threshold = alert_threshold
        self._subject = subject
        # Lock for thread-safe access to _failed_attempts
        self._lock = asyncio.Lock()

    def get_attempt_count(self, key: str) -> int:
        """
        Get the number of failed attempts for a key inside the tracking window.

        :param key: The key to count failed attempts for.
        :return: Number of failed attempts still being tracked.
        """
        cutoff_time = utc() - self._tracking_window
        return sum(1 for timestamp in self._failed_attempts.get(key, ()) if timestamp > cutoff_time)

    def get_delay(self, key: str) -> int:
        """
        Get the delay in seconds before the next attempt for a key is allowed.

        :param key: The key attempting to authenticate.
        :return: Delay in seconds (0 if no delay needed).
        """
        attempt_count = self.get_attempt_count(key)
        delay = 0
        for tier_attempts, tier_delay in self._delay_tiers:
            if attempt_count >= tier_attempts:
                delay = tier_delay
        return delay

    async def check_rate_limit(self, key: str) -> tuple[bool, int]:
        """
        Check if an attempt is allowed and apply delay if needed.

        :param key: The key attempting to authenticate.
        :return: Tuple of (allowed, delay_seconds). If not allowed, includes remaining delay.
        """
        async with self._lock:
            return self._check_limit(key)

    async def start_attempt(self, key: str) -> tuple[bool, int]:
        """
        Check if an attempt is allowed and, if so, count it as failed from this moment on.

        Call clear_attempts when the attempt succeeds. A refused attempt is not counted.

        :param key: The key attempting to authenticate.
        :return: Tuple of (allowed, delay_seconds). If not allowed, includes remaining delay.
        """
        async with self._lock:
            allowed, remaining_delay = self._check_limit(key)
            if allowed:
                self._add_failed_attempt(key)
            return allowed, remaining_delay

    async def record_failed_attempt(self, key: str) -> None:
        """
        Record a failed attempt.

        :param key: The key that failed to authenticate.
        """
        async with self._lock:
            self._add_failed_attempt(key)

    async def clear_attempts(self, key: str) -> None:
        """
        Clear failed attempts for a key (called after a successful attempt).

        :param key: The key to clear.
        """
        async with self._lock:
            if key in self._failed_attempts:
                del self._failed_attempts[key]

    def _check_limit(self, key: str) -> tuple[bool, int]:
        """
        Check if an attempt is allowed, to be called with the lock held.

        :param key: The key attempting to authenticate.
        :return: Tuple of (allowed, delay_seconds). If not allowed, includes remaining delay.
        """
        self._cleanup_old_attempts(key)

        if key not in self._failed_attempts or not self._failed_attempts[key]:
            return True, 0

        # Get the most recent failed attempt
        last_attempt = self._failed_attempts[key][-1]
        required_delay = self.get_delay(key)

        if required_delay == 0:
            return True, 0

        # Calculate how much time has passed since last attempt
        time_since_last = (utc() - last_attempt).total_seconds()

        if time_since_last < required_delay:
            # Still in cooldown period
            remaining_delay = int(required_delay - time_since_last)
            return False, remaining_delay

        return True, 0

    def _add_failed_attempt(self, key: str) -> None:
        """
        Add a failed attempt, to be called with the lock held.

        :param key: The key to count the attempt for.
        """
        self._cleanup_old_attempts(key)

        if key not in self._failed_attempts:
            self._failed_attempts[key] = []

        self._failed_attempts[key].append(utc())

        # Log warning for suspicious activity
        attempt_count = len(self._failed_attempts[key])
        if attempt_count == self._warn_threshold:
            LOGGER.warning(
                "Suspicious activity: %d failed attempts (%s=%s)",
                attempt_count,
                self._subject,
                key,
            )
        elif attempt_count == self._alert_threshold:
            LOGGER.warning(
                "High suspicious activity: %d failed attempts (%s=%s). "
                "Manual intervention may be needed.",
                attempt_count,
                self._subject,
                key,
            )

        # A key is only cleaned up when it is used again, and most keys (a one-off
        # connection, a made-up username) never come back, so sweep the whole map once
        # it grows past what any legitimate burst of callers produces.
        if len(self._failed_attempts) > PRUNE_THRESHOLD:
            for tracked_key in list(self._failed_attempts):
                self._cleanup_old_attempts(tracked_key)

    def _cleanup_old_attempts(self, key: str) -> None:
        """
        Remove failed attempts outside the tracking window.

        :param key: The key to clean up.
        """
        if key not in self._failed_attempts:
            return

        cutoff_time = utc() - self._tracking_window
        self._failed_attempts[key] = [
            timestamp for timestamp in self._failed_attempts[key] if timestamp > cutoff_time
        ]

        # Remove key if no attempts left
        if not self._failed_attempts[key]:
            del self._failed_attempts[key]


class LoginProviderConfig(TypedDict, total=False):
    """Base configuration for login providers."""


class HomeAssistantProviderConfig(LoginProviderConfig):
    """Configuration for Home Assistant OAuth provider."""

    ha_url: str


@dataclass
class AuthResult:
    """Result of an authentication attempt."""

    success: bool
    user: User | None = None
    error: str | None = None
    # the key of the error in the common errors strings
    translation_key: str | None = None
    access_token: str | None = None
    return_url: str | None = None


@dataclass
class AuthFailure(DataClassDictMixin):
    """A failed sign-in, as returned by the sign-in commands of the API."""

    success: bool = field(default=False, init=False)
    # in English; an API result carries it in the language of the client
    error: str
    # the key of the error in the common errors strings, also sent to the client
    translation_key: str | None = None
    translation_args: list[Any] = field(
        default_factory=list, metadata=field_options(serialize="omit"), repr=False
    )

    def __post_serialize__(self, d: dict[str, Any]) -> dict[str, Any]:
        """Localize the error when a resolver for the language of the client is active."""
        if self.translation_key:
            localized = resolve_translation(
                f"errors.{self.translation_key}",
                params=[str(arg) for arg in self.translation_args] or None,
            )
            if localized is not None:
                d["error"] = localized
        return d


class LoginProvider(ABC):
    """Base class for login providers."""

    def __init__(self, mass: MusicAssistant, provider_id: str, config: LoginProviderConfig) -> None:
        """
        Initialize login provider.

        :param mass: MusicAssistant instance.
        :param provider_id: Unique identifier for this provider instance.
        :param config: Provider-specific configuration.
        """
        self.mass = mass
        self.provider_id = provider_id
        self.config = config
        self.logger = LOGGER

    @property
    def allow_self_registration(self) -> bool:
        """Return whether self-registration is allowed for this provider."""
        return False

    @property
    def auth_manager(self) -> AuthenticationManager:
        """Get auth manager from webserver."""
        return self.mass.webserver.auth

    @property
    @abstractmethod
    def provider_type(self) -> AuthProviderType:
        """Return the provider type."""

    @property
    @abstractmethod
    def requires_redirect(self) -> bool:
        """Return True if this provider requires OAuth redirect."""

    @abstractmethod
    async def authenticate(self, credentials: dict[str, Any]) -> AuthResult:
        """
        Authenticate user with provided credentials.

        :param credentials: Provider-specific credentials (username/password, OAuth code, etc).
        """

    async def supports_remote_app(self) -> bool:
        """Return whether a sign-in can return to the remote app (app.music-assistant.io)."""
        return False

    async def build_authorization_url(self, pending: PendingLogin) -> str | None:
        """
        Return the URL the browser opens to sign in, or None when the provider is unreachable.

        :param pending: The started sign-in.
        """
        return None

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> User:
        """
        Complete a sign-in with the parameters the browser returned with and return its user.

        :param pending: The started sign-in.
        :param params: The query parameters of the callback.
        :raises AuthenticationFailed: If the sign-in can not be completed.
        """
        raise AuthenticationFailed("OAuth not supported by this provider")


class BuiltinLoginProvider(LoginProvider):
    """Built-in username/password login provider."""

    def __init__(self, mass: MusicAssistant, provider_id: str, config: LoginProviderConfig) -> None:
        """
        Initialize built-in login provider.

        :param mass: MusicAssistant instance.
        :param provider_id: Unique identifier for this provider instance.
        :param config: Provider-specific configuration.
        """
        super().__init__(mass, provider_id, config)
        self._rate_limiter = LoginRateLimiter()
        # Bounds concurrent password hashing, so a flood of logins cannot saturate the CPU
        self._hash_semaphore = asyncio.Semaphore(2)

    @property
    def provider_type(self) -> AuthProviderType:
        """Return the provider type."""
        return AuthProviderType.BUILTIN

    @property
    def requires_redirect(self) -> bool:
        """Return False - built-in provider doesn't need redirect."""
        return False

    async def authenticate(self, credentials: dict[str, Any]) -> AuthResult:
        """
        Authenticate user with username and password.

        :param credentials: Dict containing 'username' and 'password'.
        """
        username = credentials.get("username")
        password = credentials.get("password")

        if not username or not password:
            return AuthResult(success=False, error="Username and password required")

        # Refused before the username is kept by the rate limiter or logged
        if len(username) > CREDENTIAL_MAX_LENGTH or len(password) > CREDENTIAL_MAX_LENGTH:
            return AuthResult(
                success=False,
                error="Invalid username or password",
                translation_key="login_failed",
            )

        username = normalize_username(username)

        # The attempt counts as failed until it succeeds, so attempts that arrive at the same
        # time share one limit
        allowed, remaining_delay = await self._rate_limiter.start_attempt(username)
        if not allowed:
            self.logger.warning(
                "Rate limit exceeded for username '%s'. %d seconds remaining.",
                username,
                remaining_delay,
            )
            return AuthResult(
                success=False,
                error=f"Too many failed attempts. Please try again in {remaining_delay} seconds.",
                translation_key=RateLimited.translation_key,
            )

        # First, look up user by username to get user_id
        # This is needed to create the password hash with user_id in the salt
        user_row = await self.auth_manager.database.get_row("users", {"username": username})
        # Hash and verify for an unknown username too, so the response time does not
        # reveal whether a username exists
        user_id = user_row["user_id"] if user_row else UNKNOWN_USER_ID
        password_hash = await self._hash_password(password, user_id)

        # Verify the password by checking if provider link exists
        user = await self.auth_manager.get_user_by_provider_link(
            AuthProviderType.BUILTIN, password_hash, include_disabled=True
        )

        if not user_row or not user:
            return AuthResult(
                success=False,
                error="Invalid username or password",
                translation_key="login_failed",
            )

        # Check if user is enabled
        if not user.enabled:
            return AuthResult(
                success=False,
                error="User account is disabled",
                translation_key="user_account_disabled",
            )

        # Successful login - clear any failed attempts
        await self._rate_limiter.clear_attempts(username)
        return AuthResult(success=True, user=user)

    async def create_user_with_password(
        self,
        username: str,
        password: str,
        role: str = UserRole.USER,
        display_name: str | None = None,
        player_filter: list[str] | None = None,
    ) -> User:
        """
        Create a new built-in user with password.

        :param username: The username.
        :param password: The password (will be hashed).
        :param role: The id of the (builtin or custom) role to assign (default: user).
        :param display_name: Optional display name.
        :param player_filter: Optional list of player IDs user has access to.
        """
        # Create the user
        user = await self.auth_manager.create_user(
            username=username,
            role=role,
            display_name=display_name,
            player_filter=player_filter,
        )

        # Hash password using user_id for enhanced security
        password_hash = await self._hash_password(password, user.user_id)
        await self.auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, password_hash)

        return user

    async def change_password(self, user: User, old_password: str, new_password: str) -> bool:
        """
        Change user password.

        :param user: The user.
        :param old_password: Current password for verification.
        :param new_password: The new password.
        """
        # Verify old password first using user_id
        old_password_hash = await self._hash_password(old_password, user.user_id)
        existing_user = await self.auth_manager.get_user_by_provider_link(
            AuthProviderType.BUILTIN, old_password_hash
        )

        if not existing_user or existing_user.user_id != user.user_id:
            return False

        # Update password link with new hash using user_id
        new_password_hash = await self._hash_password(new_password, user.user_id)
        await self.auth_manager.update_provider_link(
            user, AuthProviderType.BUILTIN, new_password_hash
        )

        return True

    async def reset_password(self, user: User, new_password: str) -> None:
        """
        Reset user password (admin only - no old password verification).

        :param user: The user whose password to reset.
        :param new_password: The new password.
        """
        # Hash new password using user_id and update provider link
        new_password_hash = await self._hash_password(new_password, user.user_id)
        await self.auth_manager.update_provider_link(
            user, AuthProviderType.BUILTIN, new_password_hash
        )

    async def _hash_password(self, password: str, user_id: str) -> str:
        """
        Hash password with salt combining user ID and server ID.

        :param password: Plain text password.
        :param user_id: User ID to include in salt (random token for high entropy).
        """
        # Combine user_id (random) and server_id for maximum security
        salt = f"{user_id}:{self.mass.server_id}"
        await self._hash_semaphore.acquire()
        hash_task = asyncio.ensure_future(
            asyncio.to_thread(
                hashlib.pbkdf2_hmac, "sha256", password.encode(), salt.encode(), 100000
            )
        )
        # the slot stays taken until the hash is done, also when the caller is cancelled
        hash_task.add_done_callback(lambda _: self._hash_semaphore.release())
        return (await join_task(hash_task)).hex()


class HomeAssistantOAuthProvider(LoginProvider):
    """Home Assistant OAuth login provider."""

    def __init__(self, mass: MusicAssistant, provider_id: str, config: LoginProviderConfig) -> None:
        """
        Initialize Home Assistant OAuth provider.

        :param mass: MusicAssistant instance.
        :param provider_id: Unique identifier for this provider instance.
        :param config: Provider-specific configuration.
        """
        super().__init__(mass, provider_id, config)
        self._network_urls: dict[str, str | None] = {}
        self._network_urls_expires_at = 0.0
        self._network_urls_lock = asyncio.Lock()

    @property
    def allow_self_registration(self) -> bool:
        """Return whether self-registration is allowed, read dynamically from config."""
        return bool(self.mass.webserver.config.get_value(CONF_AUTH_ALLOW_SELF_REGISTRATION))

    @property
    def provider_type(self) -> AuthProviderType:
        """Return the provider type."""
        return AuthProviderType.HOME_ASSISTANT

    @property
    def requires_redirect(self) -> bool:
        """Return True - Home Assistant OAuth requires redirect."""
        return True

    async def authenticate(self, credentials: dict[str, Any]) -> AuthResult:
        """
        Not used for OAuth providers - use complete_authorization instead.

        :param credentials: Not used.
        """
        return AuthResult(success=False, error="Use OAuth flow for Home Assistant authentication")

    async def supports_remote_app(self) -> bool:
        """Return whether Home Assistant is reachable from outside the home network."""
        return await self._get_public_ha_url() is not None

    async def build_authorization_url(self, pending: PendingLogin) -> str | None:
        """
        Return the Home Assistant URL the browser opens to sign in.

        Returns None when Home Assistant is not reachable from where the browser returns to.

        :param pending: The started sign-in.
        """
        external_url = self.mass.webserver.external_url
        if pending.redirect_target == "app":
            # the remote browser opens this URL, so it must reach Home Assistant from anywhere
            ha_url = await self._get_public_ha_url()
        elif external_url and pending.redirect_uri.startswith(f"{external_url}/"):
            # the browser returns to the External URL, so it may be away from home. Without a
            # public Home Assistant URL the sign-in keeps the URL that works from home
            ha_url = await self._get_public_ha_url()
            if not ha_url:
                ha_url = await self._get_server_target_ha_url()
        else:
            ha_url = await self._get_server_target_ha_url()
        if not ha_url:
            return None
        # Use base_url of callback as client_id (same as HA provider does)
        return cast(
            "str",
            get_auth_url(
                ha_url,
                pending.redirect_uri,
                client_id=base_url(pending.redirect_uri),
                state=pending.state,
                code_challenge=pkce_challenge(pending.idp_code_verifier),
            ),
        )

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> User:
        """
        Exchange the Home Assistant code of a sign-in and return the user it signs in.

        :param pending: The started sign-in.
        :param params: The query parameters of the callback, with the authorization code.
        :raises AuthenticationFailed: If the sign-in can not be completed or the user may not
            sign in.
        """
        if not (code := params.get("code")):
            raise AuthenticationFailed("No authorization code received")

        try:
            # Use base_url of callback as client_id (same as HA provider does)
            client_id = base_url(pending.redirect_uri)
            ha_url, token_details = await self._exchange_code(
                code, client_id, pending.idp_code_verifier
            )

            access_token = token_details.get("access_token")
            if not access_token:
                raise AuthenticationFailed("No access token received from HA")  # noqa: TRY301 - passed through below

            # Get the HA user ID from the OAuth token via WebSocket
            ha_user_id = await self._fetch_ha_user_id_via_websocket(ha_url, access_token)
            if not ha_user_id:
                raise AuthenticationFailed("Failed to get user ID from Home Assistant")  # noqa: TRY301 - passed through below

            # Get username, display name and picture path from HA provider (has admin access)
            username, display_name, picture_path = await get_ha_user_details(self.mass, ha_user_id)

            # Fall back to HA user ID as username if not found
            if not username:
                self.logger.warning("Could not get username from HA, using user ID as fallback")
                username = ha_user_id

            # Get or create user
            user = await self._get_or_create_user(username, display_name, ha_user_id, picture_path)
        except AuthenticationFailed:
            raise
        except Exception as err:
            self.logger.exception("Error during Home Assistant OAuth callback")
            raise AuthenticationFailed("The Home Assistant sign-in could not be completed") from err

        if not user:
            raise AuthenticationFailed(
                "Self-registration is disabled. Please contact an administrator.",
                translation_key="self_registration_disabled",
            )
        if not user.enabled:
            raise AuthenticationFailed(
                "User account is disabled", translation_key="user_account_disabled"
            )
        return user

    async def _get_server_target_ha_url(self) -> str | None:
        """Return the Home Assistant URL for a sign-in that returns to this server."""
        # Get the correct HA URL (external URL if running as add-on)
        ha_url = await self._get_external_ha_url()
        if not ha_url:
            return None

        # If HA URL is still the internal supervisor URL (no external_url in HA config),
        # infer from MA's base URL (the add-on runs on the HA host)
        if "supervisor" in ha_url.lower():
            # Extract scheme and host from the base URL to build external HA URL
            parsed = urlparse(self.mass.webserver.base_url)
            # HA typically runs on port 8123, but use default ports for HTTPS (443) or HTTP (80)
            if parsed.scheme == "https":
                # HTTPS - use default port 443 (no port in URL)
                inferred_ha_url = f"{parsed.scheme}://{parsed.hostname}"
            else:
                # HTTP - assume HA runs on default port 8123
                inferred_ha_url = f"{parsed.scheme}://{parsed.hostname}:8123"

            self.logger.debug(
                "HA external_url not configured, inferring from base URL: %s",
                inferred_ha_url,
            )
            ha_url = inferred_ha_url
        return ha_url

    async def _get_public_ha_url(self) -> str | None:
        """Return a Home Assistant URL that is reachable from the internet, if any."""
        network_urls = await self._get_network_urls()
        candidates = (network_urls.get("external"), network_urls.get("cloud"), self._ha_url)
        return next((url for url in candidates if url and is_public_url(url)), None)

    async def _get_external_ha_url(self) -> str | None:
        """
        Get the external URL for Home Assistant from the config API.

        This is needed when MA runs as HA add-on and connects via internal docker network
        (http://supervisor/api) but needs the external URL for OAuth redirects.

        :return: External URL if available, otherwise None.
        """
        ha_url = self._ha_url
        if not ha_url:
            return None

        # Check if we're using the internal supervisor URL
        if "supervisor" not in ha_url.lower():
            # Not using internal URL, return as-is
            return ha_url

        # External goes before cloud, cloud before internal
        # External is the manually configured external URL
        # Cloud is the Nabu Casa cloud URL
        # Internal is the local network URL
        network_urls = await self._get_network_urls()
        if final_url := (
            network_urls.get("external")
            or network_urls.get("cloud")
            or network_urls.get("internal")
        ):
            self.logger.debug(
                "Using HA URL for OAuth: %s (from network/url, configured: %s)",
                final_url,
                ha_url,
            )
            return final_url

        # Fallback to configured URL
        return ha_url

    async def _get_code_exchange_ha_urls(self) -> list[str]:
        """Return the Home Assistant URLs this server exchanges a sign-in code on, in order."""
        if not (ha_url := self._ha_url):
            return []
        if "supervisor" not in ha_url.lower():
            return [ha_url]
        # the add-on runs on the Home Assistant host, where the internal URL is reachable
        network_urls = await self._get_network_urls()
        candidates = (
            network_urls.get("internal"),
            network_urls.get("external"),
            network_urls.get("cloud"),
        )
        return list(dict.fromkeys(url for url in candidates if url))

    @property
    def _ha_url(self) -> str | None:
        """Return the Home Assistant URL the hass provider is configured with."""
        ha_url = cast("str | None", self.config.get("ha_url"))
        return ha_url.strip() if ha_url else None

    async def _get_network_urls(self) -> dict[str, str | None]:
        """Return the internal, external and cloud URLs Home Assistant reports for itself."""
        if time.monotonic() < self._network_urls_expires_at:
            return self._network_urls
        ha_provider = self.mass.get_provider("hass")
        if not ha_provider:
            return {}
        # the hass provider only creates its client during setup
        hass_client = getattr(cast("HomeAssistantProvider", ha_provider), "hass", None)
        if not hass_client or not hass_client.connected:
            return {}
        # auth/providers is public, so concurrent calls share one lookup
        async with self._network_urls_lock:
            if time.monotonic() < self._network_urls_expires_at:
                return self._network_urls
            try:
                # Get network URLs from Home Assistant using WebSocket API
                network_urls = await hass_client.send_command("network/url") or {}
            except Exception as err:
                self.logger.warning("Failed to fetch HA network URLs: %s", err, exc_info=True)
                self._network_urls = {}
                self._network_urls_expires_at = time.monotonic() + HA_NETWORK_URLS_RETRY
                return {}
            self._network_urls = {
                key: url.strip() if isinstance(url, str) and url.strip() else None
                for key, url in network_urls.items()
            }
            self._network_urls_expires_at = time.monotonic() + HA_NETWORK_URLS_TTL
            return self._network_urls

    async def _exchange_code(
        self, code: str, client_id: str, code_verifier: str
    ) -> tuple[str, TokenDetails]:
        """
        Exchange the code of a sign-in for Home Assistant tokens.

        :param code: The authorization code of the sign-in.
        :param client_id: The client_id the code was issued to.
        :param code_verifier: The PKCE code verifier of the sign-in.
        :return: The Home Assistant URL that accepted the code and the tokens it returned.
        :raises AuthenticationFailed: If no Home Assistant URL is known or Home Assistant does
            not accept the code.
        """
        ha_urls = await self._get_code_exchange_ha_urls()
        for ha_url in ha_urls:
            try:
                # Use hass_client's get_token utility - no client_secret needed!
                token_details = await get_token(
                    ha_url, code, client_id=client_id, code_verifier=code_verifier
                )
            except Exception as token_error:
                # a failed connection never reached Home Assistant, so the code is still unused
                if isinstance(token_error, ClientConnectorError) and ha_url != ha_urls[-1]:
                    self.logger.debug("Cannot reach Home Assistant on %s: %s", ha_url, token_error)
                    continue
                self.logger.error(
                    "Failed to get token from HA: %s (client_id: %s, ha_url: %s)",
                    token_error,
                    client_id,
                    ha_url,
                )
                raise AuthenticationFailed(
                    "Home Assistant did not accept the sign-in"
                ) from token_error
            return ha_url, token_details
        raise AuthenticationFailed("Home Assistant URL not configured")

    async def _fetch_ha_user_id_via_websocket(self, ha_url: str, access_token: str) -> str | None:
        """
        Fetch the HA user ID from Home Assistant via WebSocket using OAuth token.

        :param ha_url: Home Assistant URL.
        :param access_token: Access token for WebSocket authentication.
        :return: The HA user ID or None if fetch fails.
        """
        ws_url = get_websocket_url(ha_url)

        try:
            # Use context manager to automatically handle connect/disconnect
            async with HomeAssistantClient(ws_url, access_token, self.mass.http_session) as client:
                # Use the auth/current_user command to get user ID
                result = await client.send_command("auth/current_user")
                if result and (user_id := result.get("id")):
                    return str(user_id)
                self.logger.warning("auth/current_user returned no user data or missing id")
                return None
        except BaseHassClientError as ws_error:
            self.logger.error("Failed to fetch HA user via WebSocket: %s", ws_error)
            return None

    async def _get_or_create_user(
        self,
        username: str,
        display_name: str | None,
        ha_user_id: str,
        picture_path: str | None = None,
    ) -> User | None:
        """
        Get or create the user signing in with a Home Assistant account.

        :param username: Username from Home Assistant.
        :param display_name: Display name from Home Assistant.
        :param ha_user_id: Home Assistant user ID.
        :param picture_path: Path of the user's picture on Home Assistant, if any.
        :return: The user, which may be a disabled one, or None if a new user may not register.
        """
        return await get_or_create_ha_user(
            self.mass,
            ha_user_id,
            username,
            display_name,
            picture_path,
            allow_create=self.allow_self_registration,
        )


async def _ensure_ha_username_link_allowed(
    mass: MusicAssistant, user: User, ha_user_id: str
) -> None:
    """
    Raise when the user matched by username may not be linked to the Home Assistant account.

    :param mass: MusicAssistant instance.
    :param user: The enabled, not yet linked user whose username matches.
    :param ha_user_id: Home Assistant user ID.
    :raises HomeAssistantLinkRefused: If the link is refused.
    """
    reason: str | None = None
    if user.role == UserRole.SERVICE or user.username == HOMEASSISTANT_SYSTEM_USER:
        reason = "the account is a service account"
    else:
        links = await mass.webserver.auth.database.get_rows(
            "user_auth_providers", {"user_id": user.user_id}
        )
        if any(link["provider_type"] != AuthProviderType.BUILTIN.value for link in links):
            # this Home Assistant user is not linked to anyone, so any such link is someone else's
            reason = "the account is already linked to another external account"
        elif (
            user.role == UserRole.ADMIN
            and await get_ha_user_role(mass, ha_user_id) != UserRole.ADMIN
        ):
            reason = "the account is an administrator and the Home Assistant user is not"
    if reason is None:
        return
    LOGGER.warning(
        "Refused to link Home Assistant user %s to Music Assistant user %s by username: %s",
        ha_user_id,
        user.user_id,
        reason,
    )
    raise HomeAssistantLinkRefused(
        HA_LINK_REFUSED_MESSAGE, translation_key="home_assistant_link_refused"
    )


def _schedule_ha_picture(mass: MusicAssistant, user: User, picture_path: str | None) -> None:
    """
    Store the Home Assistant picture of a user in the background, if the user needs one.

    :param mass: MusicAssistant instance.
    :param user: The user that signs in.
    :param picture_path: Path of the user's picture on Home Assistant, if any.
    """
    if not picture_path or not _takes_ha_picture(user, picture_path):
        return
    # this runs on every Ingress request, so a picture that can not be stored has to wait
    if time.monotonic() < mass.webserver.auth.ha_picture_retry_at.get(user.user_id, 0):
        return
    mass.create_task(
        _store_ha_picture(mass, user.user_id, picture_path),
        task_id=f"ha_picture.{user.user_id}",
        task_name="store Home Assistant picture",
    )


async def _store_ha_picture(mass: MusicAssistant, user_id: str, picture_path: str) -> None:
    """
    Read the picture of a user from Home Assistant and store it with the user.

    :param mass: MusicAssistant instance.
    :param user_id: The ID of the user.
    :param picture_path: Path of the user's picture on Home Assistant.
    """
    auth = mass.webserver.auth
    try:
        picture = await _read_ha_picture(mass, picture_path)
        # the user may have set another picture during the read
        user = await auth.get_user(user_id)
        if user and _takes_ha_picture(user, picture_path):
            await auth.update_user(user, avatar_url=picture)
        auth.ha_picture_retry_at.pop(user_id, None)
    except Exception as err:  # noqa: BLE001 - the picture is optional, a sign-in works without
        auth.ha_picture_retry_at[user_id] = time.monotonic() + HA_PICTURE_RETRY_DELAY
        LOGGER.debug("Could not store the Home Assistant picture of user %s: %s", user_id, err)


async def _read_ha_picture(mass: MusicAssistant, picture_path: str) -> str:
    """
    Return a picture on the connected Home Assistant as the data URL of a small JPEG.

    :param mass: MusicAssistant instance.
    :param picture_path: Path of the picture on Home Assistant.
    :raises InvalidDataError: If the picture does not become a JPEG within the size limit.
    """
    # a file in the www folder of Home Assistant can be replaced under the same path
    await invalidate_cached_image(mass, "hass", picture_path)
    thumb = await get_image_thumb(
        mass, picture_path, HA_PICTURE_SIZE, "hass", "JPEG", flatten_transparency=True
    )
    if detect_image_content_format(thumb) != "jpg":
        raise InvalidDataError("the picture can not be converted to JPEG")
    data_url = f"data:image/jpeg;base64,{b64encode(thumb).decode('ascii')}"
    if len(data_url) > HA_PICTURE_MAX_LENGTH:
        raise InvalidDataError("the picture is too large")
    return data_url


def _takes_ha_picture(user: User, picture_path: str) -> bool:
    """
    Return whether the user has no picture, or only the address of one on Home Assistant.

    :param user: The user.
    :param picture_path: Path of the user's picture on Home Assistant.
    """
    if not user.avatar_url:
        return True
    if not (url := HTTP_URL_RE.fullmatch(user.avatar_url)):
        return False
    return url["path"] == picture_path or url["path"].startswith(HA_UPLOADED_PICTURE_PREFIX)
