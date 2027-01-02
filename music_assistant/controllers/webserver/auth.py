"""Authentication manager for Music Assistant webserver."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from sqlite3 import IntegrityError, OperationalError
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

import jwt as pyjwt
from music_assistant_models.auth import (
    AuthPolicy,
    AuthProviderType,
    AuthToken,
    DeviceSignIn,
    DeviceSignInRequest,
    PasskeyInfo,
    Role,
    Scope,
    SignInOptions,
    User,
    UserAuthProvider,
    UserIdentity,
    UserRole,
)
from music_assistant_models.enums import EventType
from music_assistant_models.errors import (
    AuthenticationFailed,
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidDataError,
    RateLimited,
    SetupFailedError,
)

from music_assistant.constants import (
    DB_TABLE_BOOKMARKS,
    DB_TABLE_LISTENING_SESSIONS,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
    HOMEASSISTANT_SYSTEM_USER,
    MASS_LOGGER_NAME,
)
from music_assistant.controllers.webserver.device_sign_in import (
    DeviceSignInFailure,
    DeviceSignInManager,
    DeviceSignInStatus,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    CUSTOM_ROLE_FORBIDDEN_SCOPES,
    ROLE_SCOPES,
    custom_role_scopes,
    get_current_client_id,
    get_current_peer_address,
    get_current_token,
    get_current_user,
    has_scope,
    set_custom_role_scopes,
)
from music_assistant.controllers.webserver.helpers.auth_providers import (
    USERNAME_MIN_LENGTH,
    AuthFailure,
    AuthResult,
    BuiltinLoginProvider,
    LoginProvider,
    LoginRateLimiter,
    normalize_username,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    AUTH_CODE_RE,
    SHORT_CODE_CHARSET,
    AuthorizationCodeStore,
    AuthTransport,
    ExternalIdentity,
    LoginFlowError,
    LoginPurpose,
    PendingLogin,
    PendingLoginStore,
    RedirectTarget,
    SignInAuthorizer,
    SignInTest,
    is_valid_code_challenge,
    verify_pkce,
)
from music_assistant.controllers.webserver.identities import (
    IDENTITY_FREE_ROLES,
    PASSKEY_SIGN_IN_METHOD_ID,
    RESERVED_SIGN_IN_METHOD_IDS,
    IdentityManager,
    can_have_identities,
    user_disabled_error,
)
from music_assistant.controllers.webserver.passkeys import APP_SIGN_IN_PAGE_URL, PasskeyManager
from music_assistant.controllers.webserver.sign_in_policy import SignInPolicyManager
from music_assistant.helpers.api import api_command
from music_assistant.helpers.database import DatabaseConnection
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.jwt_auth import JWTHelper
from music_assistant.helpers.provider_access import own_music_sources, with_derived_provider_filter
from music_assistant.helpers.redirect_validation import (
    NATIVE_APP_CALLBACK_URL,
    build_query_redirect_url,
    is_allowed_redirect_url,
)
from music_assistant.models.auth_provider import AuthProvider

if TYPE_CHECKING:
    from music_assistant.controllers.webserver import WebserverController
    from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.auth")

PREF_SIDEBAR_SHORTCUTS = "sidebar.shortcuts"

# Database schema version
DB_SCHEMA_VERSION = 7

# Token expiration constants (in days)
TOKEN_SHORT_LIVED_EXPIRATION = 30  # Short-lived tokens (auto-renewing on use)
TOKEN_LONG_LIVED_EXPIRATION = 365  # Long-lived tokens (1 year, no auto-renewal)
# Max days a sliding short-lived session may live from creation before re-auth.
TOKEN_ABSOLUTE_MAX_EXPIRATION = 90
TOKEN_GUEST_EXPIRATION = 1  # Guest sessions: short fixed lifetime, no renewal
# Days before the absolute cap at which the HA integration token is rotated
HA_TOKEN_ROTATION_MARGIN = 7
# Minimum age of a token's stored last_used_at before token activity is persisted again
TOKEN_ACTIVITY_PERSIST_INTERVAL = timedelta(hours=1)
# Max number of (newest first) tokens returned by the auth/tokens command
TOKEN_LIST_LIMIT = 100

HA_TOKEN_SETTING_KEY = "ha_integration_token"  # noqa: S105 - config key
HA_TOKEN_NAME = "Home Assistant Integration"  # noqa: S105 - display name

# English names of the builtin user roles, in the order the roles are listed
BUILTIN_ROLE_NAMES = {
    UserRole.ADMIN: "Administrator",
    UserRole.USER: "User",
    UserRole.GUEST: "Guest",
    UserRole.SERVICE: "Service",
}
ROLE_NAME_MAX_LENGTH = 50

# Join code constants (short codes for QR/link-based login)
JOIN_CODE_LENGTH = 12
JOIN_CODE_DEFAULT_EXPIRY_HOURS = 8
# Failed exchanges are throttled per calling websocket connection, so one guest fumbling a
# stale QR code cannot lock out every other guest at a party. Callers that reach the API
# without a connection identity (the JSON RPC endpoint, in-process callers) share one bucket.
JOIN_CODE_ANONYMOUS_RATE_LIMIT_KEY = "no-connection"
# Second, server-wide bucket that backstops the per-connection buckets, since a client can
# start a new connection (and thus a new bucket) at will. The join code itself is what makes
# guessing infeasible (12 chars over a 32 symbol alphabet is ~2^60, valid for hours), so this
# ceiling is deliberately far above any plausible party-scale burst of legitimate failures.
JOIN_CODE_GLOBAL_RATE_LIMIT_KEY = "all-connections"
JOIN_CODE_GLOBAL_FAILURE_CEILING = 1000
JOIN_CODE_GLOBAL_COOLDOWN_SECONDS = 60
# Shown to the user when the browser returns for a sign-in that is not pending (any more)
SIGN_IN_EXPIRED_MESSAGE = "This sign-in has expired or was already used. Please sign in again."

# The tables that hold rows of a user, by its user_id
USER_LINKED_TABLES = (
    "auth_tokens",
    "join_codes",
    "user_auth_providers",
    "user_identities",
    "webauthn_credentials",
)

# The rows a User is built from: a user has a password when it has a builtin auth provider row.
# The + keeps SQLite on the user_id index, else it reads the builtin rows of all users per user.
USER_ROWS_QUERY = f"""
    SELECT users.*, EXISTS(
        SELECT 1 FROM user_auth_providers AS link
        WHERE link.user_id = users.user_id
        AND +link.provider_type = '{AuthProviderType.BUILTIN.value}'
    ) AS has_password
    FROM users
"""


type PreferencesChangedCallback = Callable[[str, dict[str, Any] | None, dict[str, Any]], None]


class AuthenticationManager:
    """Manager for authentication and user management (part of webserver controller)."""

    def __init__(self, webserver: WebserverController) -> None:
        """
        Initialize the authentication manager.

        :param webserver: WebserverController instance.
        """
        self.webserver = webserver
        self.mass = webserver.mass
        self.database: DatabaseConnection = None  # type: ignore[assignment]
        self.login_providers: dict[str, LoginProvider] = {}
        self.logger = LOGGER
        self._has_users: bool = False
        self.jwt_helper: JWTHelper = None  # type: ignore[assignment]
        self._join_code_rate_limiter = LoginRateLimiter(subject="client")
        self._join_code_global_rate_limiter = LoginRateLimiter(
            delay_tiers=((JOIN_CODE_GLOBAL_FAILURE_CEILING, JOIN_CODE_GLOBAL_COOLDOWN_SECONDS),),
            warn_threshold=JOIN_CODE_GLOBAL_FAILURE_CEILING,
            alert_threshold=JOIN_CODE_GLOBAL_FAILURE_CEILING * 2,
            subject="join_codes",
        )
        # Stops concurrent exchanges from passing the rate limit check before failures land
        self._join_code_exchange_lock = asyncio.Lock()
        self.pending_logins = PendingLoginStore()
        self.authorization_codes = AuthorizationCodeStore()
        self.identities = IdentityManager(self)
        self.passkeys = PasskeyManager(self)
        self.device_sign_ins = DeviceSignInManager(self)
        self.policy = SignInPolicyManager(self)
        # The sign-ins that setup flows wait for, by state
        self._sign_in_tests: dict[
            str, tuple[SignInAuthorizer, asyncio.Future[ExternalIdentity]]
        ] = {}
        self._auth_exchange_rate_limiter = LoginRateLimiter(subject="client")
        self._passkey_rate_limiter = LoginRateLimiter(subject="client")
        # When (monotonic) a Home Assistant picture that could not be stored may be read again,
        # by user id
        self.ha_picture_retry_at: dict[str, float] = {}
        # Serialises the read-modify-write of the user access filters
        self._user_filter_lock = asyncio.Lock()
        # Holds the last-admin check and the write that takes admin access away together, so
        # two admins removing each other at once cannot both pass the check
        self._last_admin_lock = asyncio.Lock()
        self._custom_roles: dict[str, Role] = {}
        self._access_revoked_callbacks: list[Callable[[User], None]] = []
        self._preferences_changed_callbacks: list[PreferencesChangedCallback] = []

    async def setup(self) -> None:
        """Initialize the authentication manager."""
        # Setup database
        db_path = self.mass.storage_path + "/auth.db"
        self.database = DatabaseConnection(db_path)
        await self.database.setup()

        # Create database schema and handle migrations
        await self._setup_database()
        await self._load_custom_roles()
        await self.policy.load()

        # Initialize JWT helper with secret key
        jwt_secret = await self._get_or_create_jwt_secret()
        self.jwt_helper = JWTHelper(jwt_secret)

        # Setup login providers
        await self._setup_login_providers()

        self._has_users = await self._has_non_system_users()

        # migrate the Home Assistant system user of pre-existing installs to the service role
        await self._migrate_system_user_role()

        # clear rows left behind by user deletions from before those were cleaned up
        await self._prune_orphaned_user_rows()

        self._schedule_periodic_cleanup()

        self.logger.info(
            "Authentication manager initialized (providers=%d)", len(self.login_providers)
        )

    async def close(self) -> None:
        """Cleanup on exit."""
        set_custom_role_scopes({})
        if self.database:
            await self.database.close()

    @property
    def has_users(self) -> bool:
        """Check if any users exist in the system."""
        return self._has_users

    async def authenticate_with_credentials(
        self, provider_id: str, credentials: dict[str, Any]
    ) -> AuthResult:
        """
        Authenticate a user with credentials.

        :param provider_id: The login provider ID.
        :param credentials: Provider-specific credentials.
        """
        provider = self.login_providers.get(provider_id)
        if not provider:
            return AuthResult(success=False, error="Invalid provider")

        return await provider.authenticate(credentials)

    async def authenticate_with_token(self, token: str, resource: str | None = None) -> User | None:
        """
        Authenticate a user with an access token (JWT or legacy).

        Supports both JWT tokens and legacy hash-based tokens for backward compatibility.

        :param token: The access token (JWT or legacy hash token).
        :param resource: The URL of the resource the token is used for. A token that was created for
            one resource only works with that one, any other token works with or without it.
        """
        # Try to decode as JWT first
        try:
            payload = self.jwt_helper.decode_token(token, verify_exp=True)
            token_id = payload.get("jti")
            token_user_id = payload.get("sub")

            if not token_id or not token_user_id:
                return None

            if "resource" in payload and payload["resource"] != resource:
                return None

            token_row = await self.database.get_row("auth_tokens", {"token_id": token_id})
            if not token_row:
                return None

            # Database is source of truth for token metadata, not the (immutable) JWT payload.
            # A payload/row mismatch means a tampered or stale token: reject rather than trust it.
            if token_user_id != token_row["user_id"]:
                return None
            is_long_lived = bool(token_row["is_long_lived"])

            # Database expiration is source of truth
            if token_row["expires_at"]:
                db_expires_at = datetime.fromisoformat(token_row["expires_at"])
                if utc() > db_expires_at:
                    await self.database.delete("auth_tokens", {"token_id": token_id})
                    return None

            user = await self.get_user(token_row["user_id"])
            if not user:
                return None

            updates = await self._refresh_token_expiration(token_row, user, is_long_lived)
            if updates is None:
                return None
            if updates:
                await self.database.update("auth_tokens", {"token_id": token_id}, updates)

            return user

        except pyjwt.ExpiredSignatureError:
            if token_id := self.jwt_helper.get_token_id(token):
                await self.database.delete("auth_tokens", {"token_id": token_id})
            return None
        except pyjwt.InvalidTokenError:
            self.logger.debug("Token is not a valid JWT, trying legacy hash lookup")
        except ValueError as err:
            self.logger.debug("Error decoding JWT token: %s, trying legacy hash lookup", err)

        # Fallback to legacy hash-based token lookup
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        token_row = await self.database.get_row("auth_tokens", {"token_hash": token_hash})
        if not token_row:
            return None

        # Check if token is expired
        if token_row["expires_at"]:
            expires_at = datetime.fromisoformat(token_row["expires_at"])
            if utc() > expires_at:
                # Token expired, delete it
                await self.database.delete("auth_tokens", {"token_id": token_row["token_id"]})
                return None

        user = await self.get_user(token_row["user_id"])
        if not user:
            return None

        is_long_lived = bool(token_row["is_long_lived"])
        legacy_updates = await self._refresh_token_expiration(token_row, user, is_long_lived)
        if legacy_updates is None:
            return None
        if legacy_updates:
            await self.database.update(
                "auth_tokens", {"token_id": token_row["token_id"]}, legacy_updates
            )

        return user

    async def get_token_id_from_token(self, token: str) -> str | None:
        """
        Get token_id from a token string (for tracking revocation).

        :param token: The access token (JWT or legacy hash token).
        :return: The token_id or None if token not found.
        """
        # Try to extract from JWT first
        if token_id := self.jwt_helper.get_token_id(token):
            return token_id

        # Fallback: Hash-based lookup for legacy tokens
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        token_row = await self.database.get_row("auth_tokens", {"token_hash": token_hash})
        if not token_row:
            return None
        return str(token_row["token_id"])

    @api_command("auth/user", required_scope=Scope.USERS_READ)
    async def get_user_info(self, user_id: str) -> User | None:
        """
        Get user by ID (requires the users.read scope).

        The login_methods are the ways the user can sign in: "password", "passkey" when it has a
        usable one, and for each linked identity whose auth provider is loaded the provider_id
        that auth/authorization_url takes.

        :param user_id: The user ID.
        :return: User object or None if not found.
        """
        if user := await self.get_user(user_id):
            await self.identities.fill_login_methods([user])
            return with_derived_provider_filter(self.mass, user)
        return None

    async def get_user(self, user_id: str, *, include_disabled: bool = False) -> User | None:
        """
        Get user by ID, or None if it does not exist (or is disabled, unless included).

        :param user_id: The user ID.
        :param include_disabled: Also return a disabled user.
        """
        user_row = await self._get_user_row(user_id)
        if not user_row or not (user_row["enabled"] or include_disabled):
            return None

        return _user_from_row(user_row)

    async def get_user_by_username(
        self, username: str, *, include_disabled: bool = False
    ) -> User | None:
        """
        Get user by username.

        :param username: The username.
        :param include_disabled: Also return a disabled user.
        :return: User object or None if not found.
        """
        username = normalize_username(username)

        user_row = await self.database.get_row("users", {"username": username})
        if not user_row:
            return None

        return await self.get_user(user_row["user_id"], include_disabled=include_disabled)

    async def get_user_by_email(self, email: str, *, include_disabled: bool = False) -> User | None:
        """
        Get the user that holds an email address, whatever the case it is given in.

        :param email: The email address.
        :param include_disabled: Also return a disabled user.
        """
        normalized_email = _normalize_email(email)
        if not normalized_email:
            return None
        user_row = await self.database.get_row("users", {"email": normalized_email})
        if not user_row:
            return None
        return await self.get_user(user_row["user_id"], include_disabled=include_disabled)

    async def get_user_by_provider_link(
        self,
        provider_type: AuthProviderType,
        provider_user_id: str,
        *,
        include_disabled: bool = False,
    ) -> User | None:
        """
        Get user by their provider link.

        :param provider_type: The auth provider type.
        :param provider_user_id: The user ID from the provider.
        :param include_disabled: Also return a disabled user.
        """
        if provider_type == AuthProviderType.UNKNOWN:
            return None
        link_row = await self.database.get_row(
            "user_auth_providers",
            {
                "provider_type": provider_type.value,
                "provider_user_id": provider_user_id,
            },
        )
        if not link_row:
            return None

        return await self.get_user(link_row["user_id"], include_disabled=include_disabled)

    async def ensure_valid_username(self, username: str, user_id: str | None = None) -> None:
        """
        Raise when the given username is too short, reserved or held by another user.

        A disabled user still holds its name, and a user can always keep its own.

        :param username: The username to check.
        :param user_id: The id of the user the name is for, None for a new user.
        """
        username = normalize_username(username)
        user_row = await self.database.get_row("users", {"username": username})
        if user_row and user_row["user_id"] == user_id:
            return
        if len(username) < USERNAME_MIN_LENGTH:
            raise InvalidDataError(
                f"Username must be at least {USERNAME_MIN_LENGTH} characters",
                translation_key="username_too_short",
                translation_args=[USERNAME_MIN_LENGTH],
            )
        if user_row or username == HOMEASSISTANT_SYSTEM_USER:
            raise InvalidDataError(
                f"The username {username} is already in use", translation_key="username_taken"
            )

    async def create_user(
        self,
        username: str,
        role: str = UserRole.USER,
        display_name: str | None = None,
        avatar_url: str | None = None,
        preferences: dict[str, Any] | None = None,
        player_filter: list[str] | None = None,
        email: str | None = None,
    ) -> User:
        """
        Create a new user.

        :param username: The username.
        :param role: The id of the (builtin or custom) role to assign (default: user).
        :param display_name: Optional display name.
        :param avatar_url: Optional avatar URL.
        :param preferences: Optional user preferences dict.
        :param player_filter: Optional list of player IDs user has access to.
        :param email: Optional email address (must not be in use by another user).
        """
        normalized_username = normalize_username(username)

        # Check if this is the first non-system user
        is_first_user = not await self._has_non_system_users()

        user_id = secrets.token_urlsafe(32)
        created_at = utc()
        if preferences is None:
            preferences = {}
        if player_filter is None:
            player_filter = []
        normalized_email = _normalize_email(email) if email else None

        user_data = {
            "user_id": user_id,
            "username": normalized_username,
            "role": role,
            "enabled": True,
            "created_at": created_at.isoformat(),
            "display_name": display_name,
            "avatar_url": avatar_url,
            "preferences": json_dumps(preferences),
            "player_filter": json_dumps(player_filter),
            "provider_filter": "[]",
            "email": normalized_email,
        }

        await self.database.insert("users", user_data)

        user = User(
            user_id=user_id,
            username=normalized_username,
            role=role,
            enabled=True,
            created_at=created_at,
            display_name=display_name,
            avatar_url=avatar_url,
            preferences=preferences,
            player_filter=player_filter,
            email=normalized_email,
            has_password=False,
        )

        # If this is the first non-system user, migrate playlog entries to them
        if is_first_user and normalized_username != HOMEASSISTANT_SYSTEM_USER:
            self._has_users = True
            await self._migrate_playlog_to_first_user(user_id)

        return user

    async def get_homeassistant_system_user(self) -> User:
        """
        Get or create the Home Assistant system user.

        This is a special system user created automatically for Home Assistant integration.
        It bypasses normal authentication but is restricted to the ingress webserver.

        :return: The Home Assistant system user.
        """
        username = HOMEASSISTANT_SYSTEM_USER
        display_name = "Home Assistant Integration"
        role = UserRole.SERVICE

        normalized_username = normalize_username(username)

        # Try to find existing user by username
        user_row = await self.database.get_row("users", {"username": normalized_username})
        if user_row:
            # Use get_user to ensure preferences are parsed correctly
            user = await self.get_user(user_row["user_id"])
            assert user is not None  # User exists in DB, so get_user must return it
            return user

        # Create new system user
        user = await self.create_user(
            username=username,
            role=role,
            display_name=display_name,
        )
        self.logger.debug("Created Home Assistant system user: %s (role: %s)", username, role.value)
        return user

    async def get_homeassistant_system_user_token(self) -> str:
        """
        Get the auth token to announce to the Home Assistant integration.

        Returns the same (still valid) token on repeated calls so re-announcing it via
        Supervisor discovery is idempotent for the HA integration. A replacement is only
        minted when the current token is missing, expired or revoked, or shortly before
        it reaches its absolute lifetime cap - allowing seamless rotation as HA reloads
        with the newly announced token while the old one is still accepted.

        :return: Authentication token for the Home Assistant system user.
        """
        system_user = await self.get_homeassistant_system_user()

        # Keep the plain token in settings for re-announcing; the jwt_secret next to it can mint any token anyway
        if token_row := await self.database.get_row("settings", {"key": HA_TOKEN_SETTING_KEY}):
            token = str(token_row["value"])
            if await self._can_reuse_ha_integration_token(token, system_user):
                return token

        # A superseded token stays valid until expiry, so HA keeps working until it reloads
        token = await self.create_token(
            user=system_user,
            name=HA_TOKEN_NAME,
            is_long_lived=False,
        )
        await self.database.insert_or_replace(
            "settings",
            {"key": HA_TOKEN_SETTING_KEY, "value": token, "type": "string"},
        )
        now = utc()
        for old_row in await self.database.get_rows(
            "auth_tokens", {"user_id": system_user.user_id, "name": HA_TOKEN_NAME}
        ):
            if old_row["expires_at"] and datetime.fromisoformat(old_row["expires_at"]) <= now:
                await self.database.delete("auth_tokens", {"token_id": old_row["token_id"]})
        await self.database.commit()
        return token

    async def link_user_to_provider(
        self,
        user: User,
        provider_type: AuthProviderType,
        provider_user_id: str,
    ) -> UserAuthProvider:
        """
        Link a user to an authentication provider.

        If a link already exists for this provider/provider_user_id, returns the existing link.

        :param user: The user to link.
        :param provider_type: The provider type.
        :param provider_user_id: The user ID from the provider (e.g., password hash, OAuth ID).
        :raises InvalidDataError: If the provider type is unknown.
        """
        if provider_type == AuthProviderType.UNKNOWN:
            raise InvalidDataError("Can not link a user to an unknown auth provider type")
        # Check if a link already exists for this provider/provider_user_id
        existing_link = await self.database.get_row(
            "user_auth_providers",
            {
                "provider_type": provider_type.value,
                "provider_user_id": provider_user_id,
            },
        )

        if existing_link:
            # Link already exists - return it
            return UserAuthProvider(
                link_id=existing_link["link_id"],
                user_id=existing_link["user_id"],
                provider_type=provider_type,
                provider_user_id=existing_link["provider_user_id"],
                created_at=datetime.fromisoformat(existing_link["created_at"]),
            )

        # Create new link
        link_id = secrets.token_urlsafe(32)
        created_at = utc()
        link_data = {
            "link_id": link_id,
            "user_id": user.user_id,
            "provider_type": provider_type.value,
            "provider_user_id": provider_user_id,
            "created_at": created_at.isoformat(),
        }

        await self.database.insert("user_auth_providers", link_data)

        return UserAuthProvider(
            link_id=link_id,
            user_id=user.user_id,
            provider_type=provider_type,
            provider_user_id=provider_user_id,
            created_at=created_at,
        )

    async def update_user(
        self,
        user: User,
        username: str | None = None,
        display_name: str | None = None,
        avatar_url: str | None = None,
        email: str | None = None,
    ) -> User:
        """
        Update a user's profile information.

        :param user: The user to update.
        :param username: New username (optional).
        :param display_name: New display name, an empty string clears it (optional).
        :param avatar_url: New avatar URL, an empty string clears it (optional).
        :param email: New email address, an empty string clears it (optional).
        :raises InvalidDataError: If the email address is not one, or another user holds it.
        """
        updates: dict[str, str | None] = {}
        if username is not None:
            # Normalize username for case-insensitive authentication
            updates["username"] = normalize_username(username)
        if display_name is not None:
            updates["display_name"] = display_name or None
        if avatar_url is not None:
            updates["avatar_url"] = avatar_url or None
        if email is not None:
            normalized_email = _normalize_email(email)
            if normalized_email:
                await self._ensure_valid_email(normalized_email, user.user_id)
            updates["email"] = normalized_email

        if updates:
            await self.database.update("users", {"user_id": user.user_id}, updates)

        # Return updated user
        updated_user = await self.get_user(user.user_id)
        assert updated_user is not None  # User exists, so get_user must return it
        self.webserver.update_active_user(updated_user)
        return updated_user

    def subscribe_user_preferences_changed(
        self, callback: PreferencesChangedCallback
    ) -> Callable[[], None]:
        """
        Subscribe to changes in stored user preferences.

        :param callback: Called with the user ID, previous preferences and saved preferences.
        :return: Callable that removes the subscription.
        """
        self._preferences_changed_callbacks.append(callback)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._preferences_changed_callbacks.remove(callback)

        return _unsubscribe

    async def update_user_preferences(
        self,
        user: User,
        preferences: dict[str, Any],
    ) -> User:
        """
        Update a user's preferences.

        :param user: The user to update.
        :param preferences: New preferences dict (completely replaces existing preferences).
        """
        # Verify user exists
        current_user = await self.get_user(user.user_id)
        if not current_user:
            raise ValueError(f"User {user.user_id} not found")

        # Update database with new preferences (complete replacement)
        await self.database.update(
            "users",
            {"user_id": user.user_id},
            {"preferences": json_dumps(preferences)},
        )

        # Return updated user
        updated_user = await self.get_user(user.user_id)
        assert updated_user is not None  # User exists, so get_user must return it
        self.webserver.update_active_user(updated_user)
        if current_user.preferences != preferences:
            for callback in tuple(self._preferences_changed_callbacks):
                callback(user.user_id, current_user.preferences, preferences)
        return updated_user

    async def update_provider_link(
        self,
        user: User,
        provider_type: AuthProviderType,
        provider_user_id: str,
    ) -> None:
        """
        Update a user's provider link (e.g., change password).

        :param user: The user.
        :param provider_type: The provider type.
        :param provider_user_id: The new provider user ID (e.g., new password hash).
        """
        # Find existing link
        link_row = await self.database.get_row(
            "user_auth_providers",
            {
                "user_id": user.user_id,
                "provider_type": provider_type.value,
            },
        )

        if link_row:
            # Update existing link
            await self.database.update(
                "user_auth_providers",
                {"link_id": link_row["link_id"]},
                {"provider_user_id": provider_user_id},
            )
        else:
            # Create new link
            await self.link_user_to_provider(user, provider_type, provider_user_id)

    async def create_token(
        self, user: User, name: str, is_long_lived: bool = False, resource: str | None = None
    ) -> str:
        """
        Create a new JWT access token for a user.

        :param user: The user to create the token for.
        :param name: A name/description for the token (e.g., device name).
        :param is_long_lived: Whether this is a long-lived token (default: False).
            Short-lived tokens (False): Auto-renewing on use, expire after 30 days of inactivity,
            capped at an absolute maximum lifetime from creation (see TOKEN_ABSOLUTE_MAX_EXPIRATION).
            Tokens for guest users get a short fixed lifetime instead and never renew.
            Long-lived tokens (True): No auto-renewal, expire after 1 year.
        :param resource: The URL of the only resource the token works with, None for all of the
            server (see authenticate_with_token).
        :return: JWT token string.
        """
        # Generate unique token ID
        token_id = secrets.token_urlsafe(32)

        # Calculate expiration based on token type
        created_at = utc()
        if is_long_lived:
            # Long-lived tokens expire after 1 year (no auto-renewal)
            expires_at = created_at + timedelta(days=TOKEN_LONG_LIVED_EXPIRATION)
            jwt_expires_at = expires_at
        elif user.role == UserRole.GUEST:
            expires_at = created_at + timedelta(days=TOKEN_GUEST_EXPIRATION)
            jwt_expires_at = expires_at
        else:
            # Short-lived tokens expire after 30 days (with auto-renewal on use)
            expires_at = created_at + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
            # The exp claim must carry the absolute cap, or it would cut off sliding renewals
            jwt_expires_at = created_at + timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION)

        # Generate JWT token
        token = self.jwt_helper.encode_token(
            user=user,
            token_id=token_id,
            token_name=name,
            expires_at=jwt_expires_at,
            is_long_lived=is_long_lived,
            resource=resource,
        )

        # Store token hash in database for revocation checking. A token for one resource is
        # accepted by its claims only, so its row is not found by the hash of the token itself.
        hash_input = token if resource is None else f"{resource} {token}"
        token_hash = hashlib.sha256(hash_input.encode()).hexdigest()
        token_data = {
            "token_id": token_id,
            "user_id": user.user_id,
            "token_hash": token_hash,
            "name": name,
            "created_at": created_at.isoformat(),
            "expires_at": expires_at.isoformat(),
            "is_long_lived": 1 if is_long_lived else 0,
        }
        await self.database.insert("auth_tokens", token_data)

        return token

    @api_command("auth/token/revoke")
    async def revoke_token(self, token_id: str) -> None:
        """
        Revoke an auth token.

        :param token_id: The token ID to revoke.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")

        token_row = await self.database.get_row("auth_tokens", {"token_id": token_id})
        if not token_row:
            raise InvalidDataError("Token not found")

        # Check permissions - users can only revoke their own tokens
        # unless they hold the users.manage scope
        if token_row["user_id"] != user.user_id and not has_scope(user, Scope.USERS_MANAGE):
            raise InsufficientPermissions("You can only revoke your own tokens")

        await self.database.delete("auth_tokens", {"token_id": token_id})

        # Disconnect any WebSocket connections using this token
        self.webserver.disconnect_websockets_for_token(token_id)

        self.logger.info(
            "Token revoked by user '%s' (token_id=%s)",
            user.username,
            token_id,
        )

    def subscribe_user_access_revoked(self, callback: Callable[[User], None]) -> Callable[[], None]:
        """
        Subscribe to a user's access being withdrawn.

        Fires on deliberate access withdrawal: bulk token revocation
        (revoke_tokens_for_user), account disable, and account deletion. Revoking a
        single token (e.g. a logout) does not fire it, so credentials bound to the
        account survive a plain logout.

        :param callback: Called with the affected user.
        :return: Callable that removes the subscription.
        """
        self._access_revoked_callbacks.append(callback)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._access_revoked_callbacks.remove(callback)

        return _unsubscribe

    async def revoke_tokens_for_user(self, user: User) -> int:
        """
        Revoke all auth tokens for a user and disconnect their active connections.

        This is an internal method for programmatic use (e.g., when disabling guest access).
        Unlike revoke_token(), this does not require an authenticated user context.

        :param user: The user whose tokens should be revoked.
        :return: Number of tokens revoked.
        """
        cursor = await self.database.execute(
            "DELETE FROM auth_tokens WHERE user_id = :user_id",
            {"user_id": user.user_id},
        )
        await self.database.commit()
        self.webserver.disconnect_websockets_for_user(user.user_id)

        count = int(cursor.rowcount)
        if count > 0:
            self.logger.info("Revoked %d token(s) for user '%s'", count, user.username)

        # Notify even with no tokens left: subscribers may hold credentials tied to
        # this user's access that must be withdrawn regardless.
        self._notify_user_access_revoked(user)

        return count

    @api_command("auth/tokens")
    async def get_user_tokens(self, user_id: str | None = None) -> list[AuthToken]:
        """
        Get current user's auth tokens or another user's tokens (admin only).

        The last_used_at timestamp is persisted at most once per hour, so it may lag
        actual token usage by up to an hour.

        :param user_id: Optional user ID to get tokens for (admin only).
        :return: The user's newest tokens first, capped at TOKEN_LIST_LIMIT, with an empty
            token_hash.
        """
        current_user = get_current_user()
        if not current_user:
            return []

        # If user_id is provided and different from current user,
        # require the users.manage scope
        if user_id and user_id != current_user.user_id:
            if not has_scope(current_user, Scope.USERS_MANAGE):
                return []
            target_user = await self.get_user(user_id)
            if not target_user:
                return []
        else:
            target_user = current_user

        token_rows = await self.database.get_rows(
            "auth_tokens",
            {"user_id": target_user.user_id},
            order_by="created_at DESC",
            limit=TOKEN_LIST_LIMIT,
        )
        return [AuthToken.from_dict({**dict(row), "token_hash": ""}) for row in token_rows]

    @api_command("auth/users", required_scope=Scope.USERS_READ)
    async def list_users(self) -> list[User]:
        """
        Get all users (requires the users.read scope).

        The Home Assistant system user is listed as well, with the service role. The
        login_methods of a user are the ways it can sign in: "password", "passkey" when it has a
        usable one, and for each linked identity whose auth provider is loaded the provider_id
        that auth/authorization_url takes.

        :return: List of user objects.
        """
        user_rows = await self.database.get_rows_from_query(USER_ROWS_QUERY, limit=1000)
        users = [_user_from_row(row) for row in user_rows]
        await self.identities.fill_login_methods(users)
        return [with_derived_provider_filter(self.mass, user) for user in users]

    async def update_user_role(self, user_id: str, new_role: str, admin_user: User) -> bool:
        """
        Update a user's role (requires the users.manage scope).

        The live sessions of the user are closed when its role changes, so its clients
        reconnect with the scopes of the new role.

        :param user_id: The user ID to update.
        :param new_role: The id of the (builtin or custom) role to assign.
        :param admin_user: The user performing the action.
        :raises InvalidDataError: If the role does not exist, if the user is the last enabled
            administrator, if the user owns music sources and the new role can not own a
            music source (it lacks the config.providers.own scope), or if the user can only be
            found by its email address and that does not sign in a user with the new role.
        """
        if not has_scope(admin_user, Scope.USERS_MANAGE):
            return False

        self._ensure_role_exists(new_role)
        user_row = await self._get_user_row(user_id)
        if not user_row:
            return False

        old_role = user_row["role"]
        if new_role == old_role:
            return True
        user = _user_from_row(user_row)
        user_with_new_role = replace(user, role=new_role)
        self._ensure_can_own_its_music_sources(user_with_new_role)
        await self.identities.fill_login_methods([user_with_new_role])
        if not user_with_new_role.login_methods:
            _ensure_role_signs_in_by_email(new_role)
        async with self._last_admin_lock:
            await self._ensure_not_last_admin(user)
            await self.database.update(
                "users",
                {"user_id": user_id},
                {"role": new_role},
            )

        # a session holds the User it authenticated with, so it must reconnect to get the new role
        self.webserver.disconnect_websockets_for_user(user_id)
        self.logger.info(
            "User role changed: '%s' from '%s' to '%s' by admin '%s'",
            user_row["username"],
            old_role,
            new_role,
            admin_user.username,
        )
        return True

    @api_command("auth/user/enable", required_scope=Scope.USERS_MANAGE)
    async def enable_user(self, user_id: str) -> None:
        """
        Enable user account (admin only).

        :param user_id: The user ID.
        """
        await self.database.update(
            "users",
            {"user_id": user_id},
            {"enabled": 1},
        )
        self.logger.info("User account enabled (user_id=%s)", user_id)

    @api_command("auth/user/disable", required_scope=Scope.USERS_MANAGE)
    async def disable_user(self, user_id: str) -> None:
        """
        Disable user account (admin only).

        The Home Assistant system user can not be disabled.

        :param user_id: The user ID.
        :raises InvalidDataError: If the user is the last enabled administrator.
        """
        admin_user = get_current_user()
        if not admin_user:
            raise AuthenticationRequired("Not authenticated")

        # Cannot disable yourself
        if user_id == admin_user.user_id:
            raise InvalidDataError("Cannot disable your own account")

        async with self._last_admin_lock:
            # Look up the user before disabling (get_user hides disabled accounts)
            user_row = await self._get_user_row(user_id)
            if not user_row:
                raise InvalidDataError("User not found")
            _refuse_system_user(user_row["username"])
            await self._ensure_not_last_admin(_user_from_row(user_row))

            await self.database.update(
                "users",
                {"user_id": user_id},
                {"enabled": 0},
            )

        # Disconnect all WebSocket connections for this user
        self.webserver.disconnect_websockets_for_user(user_id)

        # A disabled account's tokens stop authenticating, so credentials bound to its
        # access must be withdrawn with them (they return on the next login after enable).
        self._notify_user_access_revoked(_user_from_row(user_row))

        self.logger.info("User account disabled (user_id=%s)", user_id)

    async def get_login_providers(self) -> list[dict[str, Any]]:
        """
        Get list of available login providers, including the usable auth providers.

        The username and password sign-in comes first, then Home Assistant, then the other auth
        providers by name.
        """
        providers = []
        for provider_id, provider in list(self.login_providers.items()):
            providers.append(
                {
                    "provider_id": provider_id,
                    "provider_type": provider.provider_type.value,
                    "requires_redirect": provider.requires_redirect,
                    "supports_remote_app": await provider.supports_remote_app(),
                }
            )
        # the mobile apps know only the first two and use the list index as the selected tab
        for auth_provider in self.list_auth_providers():
            if not auth_provider.sign_in_available:
                continue
            method = await auth_provider.get_sign_in_method()
            providers.append(
                {
                    "provider_id": method.provider_id,
                    "provider_type": method.provider_type,
                    "name": method.name,
                    "icon": method.icon,
                    "requires_redirect": method.requires_redirect,
                    "supports_remote_app": method.supports_remote_app,
                }
            )
        return providers

    def list_auth_providers(self) -> list[AuthProvider]:
        """
        Return the loaded auth providers in the order the login page offers them.

        Home Assistant comes first, then the others by the label of their button. One whose
        sign-in is unavailable right now is listed too.
        """
        return sorted(
            self._get_auth_providers(),
            key=lambda provider: (
                provider.login_provider_type != AuthProviderType.HOME_ASSISTANT.value,
                provider.sign_in_label.casefold(),
                provider.instance_id,
            ),
        )

    def get_auth_provider(self, sign_in_method_id: str) -> AuthProvider | None:
        """
        Return the loaded auth provider of a sign-in method, if any.

        :param sign_in_method_id: The id clients start the sign-in with.
        """
        return next(
            (p for p in self._get_auth_providers() if p.sign_in_method_id == sign_in_method_id),
            None,
        )

    def get_sign_in_label(self, provider_id: str) -> str | None:
        """
        Return the label of the sign-in button of an auth provider, None if it is not loaded.

        :param provider_id: The instance id of the auth provider, or the id clients start a
            sign-in with.
        """
        provider = self._get_linked_auth_provider(provider_id)
        return provider.sign_in_label if provider else None

    def get_sign_in_method_id(self, provider_id: str) -> str | None:
        """
        Return the id clients start a sign-in with at an auth provider, None if it is not loaded.

        :param provider_id: The instance id of the auth provider, or the id clients start a
            sign-in with.
        """
        provider = self._get_linked_auth_provider(provider_id)
        return provider.sign_in_method_id if provider else None

    def on_auth_provider_changed(self, instance_id: str, loaded: bool) -> None:
        """
        Handle an auth provider that was loaded or unloaded.

        :param instance_id: The instance id of the auth provider.
        :param loaded: True if the provider was loaded, False if it was unloaded.
        """
        if not loaded:
            # a sign-in started with a provider that is gone can no longer complete
            self.pending_logins.drop_provider(instance_id)
            self.authorization_codes.drop_provider(instance_id)
        # carries no data: websocket clients only receive events once authenticated, and
        # the methods are fetched by the login page itself
        self.mass.signal_event(EventType.AUTH_SIGNIN_METHODS_UPDATED)

    @api_command("auth/login", authenticated=False)
    async def login(
        self,
        username: str | None = None,
        password: str | None = None,
        provider_id: str = "builtin",
        device_name: str | None = None,
        **extra_credentials: Any,
    ) -> dict[str, Any] | AuthFailure:
        """
        Authenticate user with credentials via WebSocket.

        This command allows clients to authenticate over the WebSocket connection
        using username/password or other provider-specific credentials.

        :param username: Username for authentication (for builtin provider).
        :param password: Password for authentication (for builtin provider).
        :param provider_id: The login provider ID (defaults to "builtin").
        :param device_name: Optional device name for the token (e.g., "iPhone 15", "Desktop PC").
        :param extra_credentials: Additional provider-specific credentials.
        :return: Authentication result with access token if successful.
        """
        # Build credentials dict from parameters
        credentials: dict[str, Any] = {}
        if username is not None:
            credentials["username"] = username
        if password is not None:
            credentials["password"] = password
        credentials.update(extra_credentials)

        auth_result = await self.authenticate_with_credentials(provider_id, credentials)

        if not auth_result.success:
            self.logger.warning(
                "Login failed for username '%s' via provider '%s'",
                username or "<not provided>",
                provider_id,
            )
            return AuthFailure(
                auth_result.error or "Authentication failed", auth_result.translation_key
            )

        if not auth_result.user:
            return AuthFailure("Authentication failed: no user returned")

        session = await self._create_session(auth_result.user, device_name)
        self.logger.info(
            "User '%s' logged in via provider '%s'",
            auth_result.user.username,
            provider_id,
        )
        return session

    @api_command("auth/providers", authenticated=False)
    async def get_providers(self) -> list[dict[str, Any]]:
        """
        Get list of available authentication providers.

        Returns information about all available login providers including
        whether they require OAuth redirect flow and whether a sign-in can
        return to the remote app. A provider that signs in elsewhere also
        has the name and the icon of its button.
        """
        return await self.get_login_providers()

    @api_command("auth/signin_methods", authenticated=False)
    async def get_sign_in_options(self) -> SignInOptions:
        """
        Get what a login page offers: the sign-in methods and whether passwords work.

        The methods are the loaded auth providers, Home Assistant first and then by name. One
        that can not be used right now is listed with the reason. password_enabled tells whether
        every user can sign in with a password; an administrator always can. The method in
        auto_launch_provider_id is the one to start right away, None to show the login page.

        passkey_rp_id is the host name that passkeys work on over this connection, None when they
        do not. When a user has a passkey for it, the method "passkey" comes first. On a page of
        that host, start it with auth/passkey/login/options. Any other client starts it like a
        redirect method, with auth/authorization_url, when it has requires_redirect true. Over
        Remote Access that is false, but the mobile app can start it there with redirect_target
        "app".
        """
        return await self.policy.get_sign_in_options(self._get_calling_transport())

    @api_command("auth/policy", required_scope=Scope.USERS_READ)
    async def get_policy(self) -> AuthPolicy:
        """
        Get the sign-in policy as it is set (requires the users.read scope).

        The auto_launch_provider_id is also returned while its auth provider is not loaded;
        auth/signin_methods tells what the login page opens right now.
        can_disable_password_login tells whether password sign-in can be switched off right now or,
        while it is switched off, whether that is in force.
        """
        return await self.policy.get_policy()

    @api_command("auth/policy/update", required_scope=Scope.USERS_MANAGE)
    async def update_policy(
        self, password_login_enabled: bool, auto_launch_provider_id: str | None
    ) -> AuthPolicy:
        """
        Set the sign-in policy (requires the users.manage scope).

        :param password_login_enabled: Let every user sign in with a password. It can only be
            switched off while can_disable_password_login of the policy is true, and
            administrators keep signing in with their password.
        :param auto_launch_provider_id: The provider_id of the sign-in method that the login
            page starts right away, None to show the login page.
        :return: The new policy.
        :raises InvalidDataError: If password sign-in can not be switched off, or another
            sign-in method is chosen that is unknown or does not sign in through the browser.
        """
        await self.policy.update_policy(password_login_enabled, auto_launch_provider_id)
        return await self.policy.get_policy()

    @api_command("auth/authorization_url", authenticated=False)
    async def get_auth_url(
        self,
        provider_id: str,
        return_url: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
        redirect_target: str = "server",
        purpose: str = "login",
    ) -> dict[str, str | None]:
        """
        Get OAuth authorization URL for authentication.

        For OAuth providers (like Home Assistant), this returns the URL that
        the user should visit in their browser to authorize the application.

        :param provider_id: The provider ID (e.g., "hass"), or "passkey" for a page that signs
            in with a passkey, with purpose "login" only: the page of this server on a direct
            connection, or that of the remote app with redirect_target "app", which only returns
            to "musicassistant://auth/callback".
        :param return_url: URL to redirect to after OAuth completes, with the result in its
            query. With a code_challenge that is a one-time code (code) and the state of the
            sign-in (state), to complete it with auth/exchange within 5 minutes, or the
            reason it failed (error, a translation key, and error_description) and the state.
            Without one, code is the access token.
        :param code_challenge: PKCE code challenge (unpadded base64url SHA-256) of the
            client's code verifier, which auth/exchange checks. Requires a return_url, unless
            redirect_target is "app".
        :param code_challenge_method: Method of code_challenge, only "S256" is supported.
        :param redirect_target: Where the browser returns to: "server" (default), or "app"
            for the remote app, which is only allowed over Remote Access, requires a
            code_challenge and is completed with auth/exchange.
        :param purpose: What the sign-in is for: "login" (default) signs a user in, "link"
            adds the identity to the user of this (authenticated) connection, which requires
            a code_challenge and is completed with auth/exchange on a connection of that user.
        :return: Dictionary with authorization_url, the state of the sign-in and when it
            expires (ISO 8601), or authorization_url None plus an error when the request is
            invalid or the provider does not support it. A sign-in that can not be started
            adds the translation_key of its reason.
        :raises RateLimited: If too many sign-ins are pending.
        """
        if return_url:
            is_valid, _ = is_allowed_redirect_url(
                return_url,
                base_url=self.webserver.base_url,
                external_url=self.webserver.external_url,
            )
            if not is_valid:
                return {"authorization_url": None, "error": "Invalid return_url"}
        if (code_challenge or code_challenge_method) and not is_valid_code_challenge(
            code_challenge, code_challenge_method
        ):
            return {"authorization_url": None, "error": "Invalid code_challenge"}
        if redirect_target not in ("server", "app"):
            return {"authorization_url": None, "error": "Invalid redirect_target"}
        if purpose not in ("login", "link"):
            return {"authorization_url": None, "error": "Invalid purpose"}
        if purpose == "link" and not code_challenge:
            return {"authorization_url": None, "error": "purpose link requires a code_challenge"}
        link_user = get_current_user() if purpose == "link" else None
        if purpose == "link" and not (link_user and can_have_identities(link_user)):
            return {
                "authorization_url": None,
                "error": "purpose link requires the connection of a user who can link a sign-in",
            }
        if code_challenge and redirect_target == "server" and not return_url:
            return {
                "authorization_url": None,
                "error": "code_challenge requires a return_url with redirect_target server",
            }

        client = self._get_calling_client()
        transport = client.auth_transport if client else AuthTransport.DIRECT
        if redirect_target == "app":
            if transport is not AuthTransport.REMOTE or not code_challenge:
                return {
                    "authorization_url": None,
                    "error": "redirect_target app requires Remote Access and a code_challenge",
                }
            if provider_id == PASSKEY_SIGN_IN_METHOD_ID:
                supports_app = purpose == "login" and return_url == NATIVE_APP_CALLBACK_URL
            else:
                provider = self.get_auth_provider(provider_id)
                supports_app = bool(provider and await provider.supports_remote_app())
            if not supports_app:
                return {
                    "authorization_url": None,
                    "error": "Provider does not support the remote app",
                }

        try:
            started = await self.get_authorization_url(
                provider_id,
                return_url,
                transport=transport,
                request_host=client.request_host if client else None,
                redirect_target=cast("RedirectTarget", redirect_target),
                code_challenge=code_challenge,
                link_user_id=link_user.user_id if link_user else None,
            )
        except LoginFlowError as err:
            return {
                "authorization_url": None,
                "error": str(err),
                "translation_key": err.translation_key,
            }
        if not started:
            return {
                "authorization_url": None,
                "error": "Provider does not support OAuth or does not exist",
            }
        auth_url, pending = started
        return {
            "authorization_url": auth_url,
            "state": pending.state,
            "expires_at": (
                utc() + timedelta(seconds=max(0.0, pending.expires_at - time.monotonic()))
            ).isoformat(),
        }

    async def get_authorization_url(
        self,
        provider_id: str,
        return_url: str | None = None,
        *,
        transport: AuthTransport = AuthTransport.DIRECT,
        request_host: str | None = None,
        redirect_target: RedirectTarget = "server",
        code_challenge: str | None = None,
        link_user_id: str | None = None,
        from_sign_in_page: bool = False,
    ) -> tuple[str, PendingLogin] | None:
        """
        Start a sign-in with a redirect provider and return its authorization URL.

        :param provider_id: The provider ID.
        :param return_url: Optional (validated) URL to redirect to after successful login.
        :param transport: How the client that starts the sign-in reaches the server.
        :param request_host: The host (and any port) the client used to reach the server.
        :param redirect_target: Where the browser returns to; "app" must be validated first.
        :param code_challenge: The client's (validated) PKCE S256 code challenge, if any.
        :param link_user_id: The id of the user to link the identity to, instead of signing in.
        :param from_sign_in_page: Whether it is started on the sign-in page of the server.
        :return: The authorization URL and the started sign-in, or None when the provider
            does not exist or needs no redirect.
        :raises LoginFlowError: If the sign-in can not be started, with the reason.
        :raises RateLimited: If too many sign-ins are pending.
        """
        if provider_id == PASSKEY_SIGN_IN_METHOD_ID:
            if link_user_id:
                return None
            if redirect_target == "app":
                return self._start_app_passkey_sign_in(return_url, code_challenge)
            page_url = self.passkeys.get_sign_in_page_url(transport)
            if not page_url:
                return None
            pending = self.pending_logins.start(
                provider_id,
                transport,
                page_url,
                return_url=return_url,
                client_code_challenge=code_challenge,
                from_sign_in_page=from_sign_in_page,
                idp_code_verifier="",
            )
            return build_query_redirect_url(page_url, {"state": pending.state}), pending

        provider = self.get_auth_provider(provider_id)
        if not provider or not provider.requires_redirect:
            return None

        redirect_uri = self._get_redirect_uri(
            transport,
            redirect_target=redirect_target,
            return_url=return_url,
            request_host=request_host,
            https_only=provider.requires_https_callback,
        )
        pending = self.pending_logins.start(
            provider.instance_id,
            transport,
            redirect_uri,
            purpose="link" if link_user_id else "login",
            link_user_id=link_user_id,
            redirect_target=redirect_target,
            return_url=return_url,
            client_code_challenge=code_challenge,
            from_sign_in_page=from_sign_in_page,
            idp_code_verifier=secrets.token_urlsafe(64),
            nonce=secrets.token_urlsafe(32) if provider.uses_nonce else None,
        )
        auth_url = await self._build_authorization_url(provider, pending)
        return (auth_url, pending) if auth_url else None

    async def start_sign_in_test(
        self, authorizer: SignInAuthorizer, *, uses_nonce: bool = True, https_only: bool = False
    ) -> SignInTest:
        """
        Start a sign-in that hands its verified identity to the caller and signs nobody in.

        The caller sends a browser to the authorization URL of the test, awaits its identity
        and ends the test afterwards, whatever came of it.

        :param authorizer: What signs in at the identity provider.
        :param uses_nonce: Whether a nonce is sent to the identity provider.
        :param https_only: Whether the identity provider only returns to an https address.
        :raises LoginFlowError: If the sign-in can not be started, with the reason.
        :raises RateLimited: If too many sign-ins are pending.
        """
        client = self._get_calling_client()
        # the result goes to the setup flow and not to the browser session, so a test works over
        # Ingress as well and returns to the address of the server itself
        if client is None or client.auth_transport is AuthTransport.INGRESS:
            transport, request_host = AuthTransport.DIRECT, None
        else:
            transport, request_host = client.auth_transport, client.request_host
        redirect_uri = self._get_redirect_uri(
            transport, request_host=request_host, https_only=https_only
        )
        pending = self.pending_logins.start(
            "",
            transport,
            redirect_uri,
            purpose="test",
            idp_code_verifier=secrets.token_urlsafe(64),
            nonce=secrets.token_urlsafe(32) if uses_nonce else None,
        )
        auth_url = await self._build_authorization_url(authorizer, pending)
        if not auth_url:
            raise LoginFlowError("authentication_failed", "The sign-in could not be started")
        identity: asyncio.Future[ExternalIdentity] = asyncio.get_running_loop().create_future()
        self._sign_in_tests[pending.state] = (authorizer, identity)
        return SignInTest(auth_url, pending.state, identity)

    def end_sign_in_test(self, test: SignInTest) -> None:
        """
        Stop waiting for the browser of a sign-in test.

        :param test: The test, as it was started.
        """
        self.pending_logins.pop(test.state)
        self._sign_in_tests.pop(test.state, None)
        if not test.identity.done():
            test.identity.cancel()

    def refuse_sign_in(self, state: str) -> AuthResult:
        """
        Drop the sign-in an identity provider returned an error for and return the failure.

        :param state: The state the browser returned with.
        """
        reason = LoginFlowError(
            "idp_refused", "The sign-in was cancelled or refused at the identity provider."
        )
        pending = self.pending_logins.pop(state)
        if test := self._sign_in_tests.pop(state, None):
            _, identity = test
            if not identity.done():
                identity.set_exception(reason)
        if not pending:
            return AuthResult(
                success=False, error=str(reason), translation_key=reason.translation_key
            )
        return _get_failed_sign_in(pending, str(reason), reason.translation_key)

    async def handle_oauth_callback(
        self, code: str, state: str, issuer: str | None = None
    ) -> AuthResult:
        """
        Handle OAuth callback, with the provider the sign-in was started with.

        A sign-in its client started with a code challenge signs nobody in here: the result
        has the one-time code that the client completes it with (auth/exchange).

        :param code: OAuth authorization code.
        :param state: OAuth state parameter.
        :param issuer: The issuer the identity provider names itself with (RFC 9207), if any.
        """
        pending = self.pending_logins.pop(state)
        # a sign-in that returns to the app is completed by the app itself (auth/exchange), and
        # one to link needs a one-time code: nothing here tells whether the browser is that of
        # the user to link to
        if (
            not pending
            or pending.redirect_target != "server"
            or (pending.purpose == "link" and not pending.uses_one_time_code)
        ):
            return AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
        params = {"code": code}
        if issuer is not None:
            params["iss"] = issuer
        if pending.purpose == "test":
            return await self._complete_sign_in_test(pending, code, params)
        provider = self._get_auth_provider_by_instance_id(pending.provider_id)
        if not provider:
            return _get_failed_sign_in(pending, "Invalid provider")
        if not AUTH_CODE_RE.fullmatch(code):
            return _get_failed_sign_in(pending, "Invalid authorization code")
        if pending.uses_one_time_code:
            return await self._issue_authorization_code(provider, pending, params)
        try:
            user = await self._complete_redirect_sign_in(provider, pending, params)
        except AuthenticationFailed as err:
            return _get_failed_sign_in(pending, str(err))
        return _get_completed_sign_in(pending, provider.sign_in_method_id, user)

    def get_passkey_page_sign_in(self, state: str) -> PendingLogin | None:
        """
        Return the sign-in that the passkey page of the server is opened for.

        :param state: The state of the sign-in.
        :return: The sign-in, None when it is unknown, expired, not one with a passkey or one
            that returns to the app.
        """
        pending = self.pending_logins.get(state)
        if (
            not pending
            or pending.provider_id != PASSKEY_SIGN_IN_METHOD_ID
            or pending.redirect_target != "server"
        ):
            return None
        return pending

    async def finish_passkey_page_sign_in(
        self, state: str, challenge_id: str, credential: dict[str, Any]
    ) -> AuthResult:
        """
        Finish a sign-in with what the passkey page of the server returned.

        The result is that of handle_oauth_callback. After a refused passkey the sign-in stays
        open, so the user can try again.

        :param state: The state of the sign-in.
        :param challenge_id: The challenge_id of auth/passkey/login/options.
        :param credential: The credential the browser returned (AuthenticationResponseJSON).
        """
        if not self.get_passkey_page_sign_in(state):
            return AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
        verified = await self._verify_passkey(challenge_id, credential, state)
        if (
            isinstance(verified, AuthFailure)
            and verified.translation_key != user_disabled_error().translation_key
        ):
            return AuthResult(
                success=False, error=verified.error, translation_key=verified.translation_key
            )
        # another answer may have used the sign-in up while this one was verified
        pending = self.pending_logins.pop(state)
        if not pending:
            return AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
        if isinstance(verified, AuthFailure):
            return _get_failed_sign_in(pending, verified.error, verified.translation_key)
        if pending.uses_one_time_code:
            return self._get_one_time_code_result(
                pending, PASSKEY_SIGN_IN_METHOD_ID, verified.user_id
            )
        return _get_completed_sign_in(pending, PASSKEY_SIGN_IN_METHOD_ID, verified)

    def issue_sign_in_code(
        self, provider_id: str, user: User, return_url: str, code_challenge: str
    ) -> tuple[str, str]:
        """
        Issue a one-time code for the client of a user who signed in with credentials.

        The client completes the sign-in with it (auth/exchange), like a redirect sign-in.

        :param provider_id: The id of the login provider that verified the credentials.
        :param user: The user who signed in.
        :param return_url: The (validated) URL the client gets the code at.
        :param code_challenge: The client's (validated) PKCE S256 code challenge.
        :return: The state of the sign-in and its one-time code.
        :raises RateLimited: If too many sign-ins are pending or waiting to be completed.
        """
        pending = self.pending_logins.start(
            provider_id,
            AuthTransport.DIRECT,
            redirect_uri="",
            return_url=return_url,
            client_code_challenge=code_challenge,
            from_sign_in_page=True,
            idp_code_verifier="",
        )
        # the user is verified already, so the browser does not return for this sign-in
        self.pending_logins.pop(pending.state)
        return pending.state, self.authorization_codes.issue(pending, user.user_id)

    async def redeem_sign_in_code(self, state: str, code: str, code_verifier: str) -> User:
        """
        Complete a sign-in for a caller inside the server and return its user, without a token.

        The code works once, as with auth/exchange: any attempt uses it up. Attempts are not
        throttled here.

        :param state: The state the browser returned with.
        :param code: The one-time code the browser returned with.
        :param code_verifier: The PKCE code verifier of the code_challenge the caller started the
            sign-in with.
        :raises AuthenticationFailed: If the sign-in can not be completed or the user may not
            sign in.
        """
        user, _ = await self._complete_exchange(state, code, code_verifier)
        return user

    @api_command("auth/exchange", authenticated=False)
    async def exchange_authorization_code(
        self, state: str, code: str, code_verifier: str, device_name: str | None = None
    ) -> dict[str, Any] | AuthFailure:
        """
        Complete a sign-in that was started with a code_challenge, for an access token.

        The code works once: after a failed attempt the sign-in has to be started again.
        A sign-in that was started to link an identity is completed by the connection of the
        user who started it, and only answers with success.

        :param state: The state of the sign-in, as returned by auth/authorization_url.
        :param code: The code the browser returned with to the return_url or to the remote app.
        :param code_verifier: The PKCE code verifier of the code_challenge the sign-in was
            started with.
        :param device_name: Optional device name for the token (e.g., "iPhone 15").
        :return: The same result as auth/login on success, else success False with an error
            and its translation_key.
        """
        rate_limit_key, key_is_exclusive = _client_rate_limit_key()
        if throttled := await self._get_throttled_failure(
            self._auth_exchange_rate_limiter, rate_limit_key, "Sign-in exchange"
        ):
            return throttled

        try:
            user, purpose = await self._complete_exchange(state, code, code_verifier)
        except AuthenticationFailed as err:
            await self._auth_exchange_rate_limiter.record_failed_attempt(rate_limit_key)
            self.logger.warning("Sign-in exchange failed: %s", err)
            return AuthFailure(str(err), err.translation_key, err.translation_args)
        if key_is_exclusive:
            await self._auth_exchange_rate_limiter.clear_attempts(rate_limit_key)
        if purpose == "link":
            return {"success": True}

        session = await self._create_session(user, device_name)
        self.logger.info("User '%s' completed a redirect sign-in", user.username)
        return session

    @api_command("auth/passkey/login/options", authenticated=False)
    async def start_passkey_sign_in(self) -> dict[str, Any]:
        """
        Start a sign-in with a passkey.

        On a direct connection the browser gets the options as they are. Over Remote Access the
        client first replaces the challenge in the options, so the answer counts for this server
        only: the new challenge is the SHA-256 digest of the bytes of the challenge (decoded from
        base64url) followed by the Remote ID the client connected to (26 ASCII characters).

        :return: The challenge_id for auth/passkey/login/verify, which takes the answer within
            5 minutes, and the options for the browser (PublicKeyCredentialRequestOptionsJSON).
        :raises InvalidDataError: If passkeys do not work over this connection.
        :raises RateLimited: If too many passkey prompts are open.
        """
        return self.passkeys.start_sign_in(self._get_calling_transport())

    @api_command("auth/passkey/login/verify", authenticated=False)
    async def finish_passkey_sign_in(
        self, challenge_id: str, credential: dict[str, Any], device_name: str | None = None
    ) -> dict[str, Any] | AuthFailure:
        """
        Sign in with the answer of the browser to auth/passkey/login/options.

        A challenge_id can be used once: after a refused passkey a new one is needed. An answer
        that says to wait (rate_limited) leaves it usable.

        :param challenge_id: The challenge_id of auth/passkey/login/options.
        :param credential: The credential the browser returned (AuthenticationResponseJSON).
        :param device_name: Optional device name for the token (e.g., "iPhone 15").
        :return: The same result as auth/login on success, else success False with an error
            and its translation_key.
        """
        user = await self._verify_passkey(challenge_id, credential)
        if isinstance(user, AuthFailure):
            return user
        session = await self._create_session(user, device_name)
        self.logger.info("User '%s' signed in with a passkey", user.username)
        return session

    @api_command("auth/device/start", authenticated=False)
    async def start_device_sign_in(self, device_name: str) -> DeviceSignIn:
        """
        Start signing in a device on which typing is hard, such as a TV.

        The device shows the user_code and the verification_url as a QR code. A user who is
        signed in on another device approves it there, and the device gets signed in as that
        user. Meanwhile the device asks for the outcome with auth/device/poll.

        :param device_name: The name of the device, 1 to 64 characters. The user who approves
            the sign-in gets to see it, and it becomes the name of the token.
        :return: The codes to go on with. They last for expires_in seconds.
        :raises InvalidDataError: If the name is not valid.
        :raises RateLimited: If too many sign-ins of devices are pending.
        """
        return self.device_sign_ins.start(device_name)

    @api_command("auth/device/poll", authenticated=False)
    async def poll_device_sign_in(self, device_code: str) -> dict[str, Any] | AuthFailure:
        """
        Get the outcome of a sign-in that was started with auth/device/start.

        The status is "pending" for as long as the user has not decided: ask again after the
        interval. Any other status is given once and ends the sign-in: "approved", "denied" or
        "expired", which is also the status of an unknown device_code.

        :param device_code: The device_code of auth/device/start.
        :return: The status with, when it is "approved", the same result as auth/login. For any
            other status success is False, and once the sign-in has ended there is an error and
            its translation_key.
        """
        sign_in = self.device_sign_ins.poll(device_code)
        if sign_in is None:
            return DeviceSignInFailure(
                "This sign-in is invalid or has expired",
                "sign_in_expired",
                status=DeviceSignInStatus.EXPIRED,
            )
        if sign_in.status is DeviceSignInStatus.PENDING:
            return {"success": False, "status": sign_in.status}
        if not sign_in.approved_by:
            return DeviceSignInFailure("This sign-in was denied", "device_sign_in_denied")
        try:
            user = await self._get_verified_user(sign_in.approved_by)
        except AuthenticationFailed as err:
            return DeviceSignInFailure(str(err), err.translation_key)
        session = await self._create_session(user, sign_in.device_name)
        self.logger.info("Device '%s' signed in as user '%s'", sign_in.device_name, user.username)
        return {**session, "status": sign_in.status}

    @api_command("auth/device/get")
    async def get_device_sign_in(self, user_code: str) -> DeviceSignInRequest:
        """
        Get the sign-in of a device that waits for approval, to show it to the current user.

        :param user_code: The code the device shows. Case, spaces and dashes do not matter.
        :raises InsufficientPermissions: If the user can not sign in a device, such as a guest.
        :raises InvalidDataError: If no sign-in with this code waits for approval.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        return await self.device_sign_ins.get_request(user, user_code)

    @api_command("auth/device/approve")
    async def approve_device_sign_in(self, user_code: str) -> None:
        """
        Sign in a device as the current user. This can not be taken back with auth/device/deny.

        :param user_code: The code the device shows. Case, spaces and dashes do not matter.
        :raises InsufficientPermissions: If the user can not sign in a device, such as a guest.
        :raises InvalidDataError: If no sign-in with this code waits for approval.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        await self.device_sign_ins.approve(user, user_code)

    @api_command("auth/device/deny")
    async def deny_device_sign_in(self, user_code: str) -> None:
        """
        Refuse the sign-in of a device.

        :param user_code: The code the device shows. Case, spaces and dashes do not matter.
        :raises InsufficientPermissions: If the user can not sign in a device, such as a guest.
        :raises InvalidDataError: If no sign-in with this code waits for approval.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        await self.device_sign_ins.deny(user, user_code)

    @api_command("auth/token/create")
    async def create_long_lived_token(self, name: str, user_id: str | None = None) -> str:
        """
        Create a new long-lived access token for current user or another user (admin only).

        Long-lived tokens are intended for external integrations and API access.
        They expire after 1 year and do NOT auto-renew on use.

        Short-lived tokens (for regular user sessions) are only created during login
        and auto-renew on each use (sliding 30-day expiration window).

        Long-lived tokens cannot be created for guest accounts.

        :param name: The name/description for the token (e.g., "Home Assistant", "Mobile App").
        :param user_id: Optional user ID to create token for (admin only).
        :return: The created token string.
        """
        current_user = get_current_user()
        if not current_user:
            raise AuthenticationRequired("Not authenticated")

        # If user_id is provided and different from current user,
        # require the users.manage scope
        if user_id and user_id != current_user.user_id:
            if not has_scope(current_user, Scope.USERS_MANAGE):
                raise InsufficientPermissions(
                    "The users.manage scope is required to create tokens for other users"
                )
            target_user = await self.get_user(user_id)
            if not target_user:
                raise InvalidDataError("User not found")
        else:
            target_user = current_user

        # Guest access is temporary by design, deny tokens that would outlive it
        if target_user.role == UserRole.GUEST:
            raise InsufficientPermissions("Long-lived tokens cannot be created for guest accounts")

        # Create a long-lived token (only long-lived tokens can be created via this command)
        token = await self.create_token(target_user, name, is_long_lived=True)
        self.logger.info("Created long-lived token '%s' for user '%s'", name, target_user.username)
        return token

    @api_command("auth/user/create", required_scope=Scope.USERS_MANAGE)
    async def create_user_with_api(
        self,
        username: str,
        password: str | None = None,
        role: str = "user",
        display_name: str | None = None,
        avatar_url: str | None = None,
        player_filter: list[str] | None = None,
        email: str | None = None,
    ) -> User:
        """
        Create a new user (admin only).

        A user without a password signs in at an identity provider: the first sign-in with the
        email address of the user, verified by that provider, is linked to it. That needs an
        email address and a role other than administrator, guest or service.

        :param username: The username (minimum 2 characters, must not be in use).
        :param password: The password (minimum 8 characters), None for a user without one.
        :param role: The id of the (builtin or custom) role to assign (default: "user").
        :param display_name: Optional display name.
        :param avatar_url: Optional avatar URL.
        :param player_filter: Optional list of player IDs user has access to.
        :param email: Email address (must not be in use by another user), only optional for a
            user with a password.
        :return: Created user object.
        """
        # Validation
        await self.ensure_valid_username(username)

        if password is not None and len(password) < 8:
            raise InvalidDataError("Password must be at least 8 characters")

        self._ensure_role_exists(role)
        email = _normalize_email(email) if email else None
        if email:
            await self._ensure_valid_email(email)

        if password is None:
            _ensure_role_signs_in_by_email(role)
            if not email:
                raise InvalidDataError(
                    "A user without a password needs an email address",
                    translation_key="email_or_password_required",
                )
            user = await self.create_user(
                username,
                role=role,
                display_name=display_name,
                avatar_url=avatar_url,
                player_filter=player_filter,
                email=email,
            )
            self.logger.info("User created by admin: %s (role: %s, no password)", username, role)
            return user

        # Get built-in provider
        builtin_provider = self.login_providers.get("builtin")
        if not builtin_provider or not isinstance(builtin_provider, BuiltinLoginProvider):
            raise InvalidDataError("Built-in auth provider not available")

        # Create user with password
        user = await builtin_provider.create_user_with_password(
            username,
            password,
            role=role,
            player_filter=player_filter,
        )

        # Update optional fields if provided
        if display_name or avatar_url or email:
            updated_user = await self.update_user(
                user, display_name=display_name, avatar_url=avatar_url, email=email
            )
            if updated_user:
                user = updated_user

        self.logger.info("User created by admin: %s (role: %s)", username, role)
        return user

    @api_command("auth/user/delete", required_scope=Scope.USERS_MANAGE)
    async def delete_user(self, user_id: str) -> None:
        """
        Delete user account (admin only).

        The Home Assistant system user can not be deleted.

        :param user_id: The user ID.
        :raises InvalidDataError: If the user is the last enabled administrator.
        """
        admin_user = get_current_user()
        if not admin_user:
            raise AuthenticationRequired("Not authenticated")

        # Don't allow deleting yourself
        if user_id == admin_user.user_id:
            raise InvalidDataError("Cannot delete your own account")

        async with self._last_admin_lock:
            # Look up the username before deleting
            user_row = await self._get_user_row(user_id)
            if not user_row:
                raise InvalidDataError("User not found")
            _refuse_system_user(user_row["username"])
            await self._ensure_not_last_admin(_user_from_row(user_row))

            # The ON DELETE CASCADE clauses on the dependent tables never fire, since foreign
            # key enforcement is off on our connections, so remove those rows here.
            for table in USER_LINKED_TABLES:
                await self.database.delete(table, {"user_id": user_id})
            await self.mass.music.database.delete(DB_TABLE_MEDIA_PROGRESS, {"userid": user_id})
            await self.mass.music.database.delete(DB_TABLE_PLAY_HISTORY, {"userid": user_id})
            await self.mass.music.database.delete(DB_TABLE_LISTENING_SESSIONS, {"userid": user_id})
            await self.mass.music.database.delete(DB_TABLE_BOOKMARKS, {"user_id": user_id})
            await self.mass.music.database.delete(
                DB_TABLE_STATISTICS_HIDDEN_TRACKS, {"user_id": user_id}
            )
            await self.database.delete("users", {"user_id": user_id})
            await self.database.commit()

        # the music sources this user owned or was given access to outlive it
        self.mass.config.release_user_sources(user_id)

        # Disconnect all WebSocket connections for this user
        self.webserver.disconnect_websockets_for_user(user_id)

        # The token rows are removed directly rather than through revoke_tokens_for_user,
        # so nothing else announces the withdrawal for credentials bound to this user.
        self._notify_user_access_revoked(_user_from_row(user_row))

        # the playlists it owned or was given access to outlive it as well; this comes last
        # so the sockets of the user are gone before the deletion first awaits
        await self.mass.music.playlists.release_user_playlists(user_id)
        # its favorites and dislikes do not outlive it
        await self.mass.music.favorites.release_user(user_id)

        self.logger.info(
            "User '%s' deleted by admin '%s'",
            user_row["username"],
            admin_user.username,
        )

    @api_command("auth/me")
    async def get_current_user_info(self) -> User:
        """Get current authenticated user information."""
        current_user_obj = get_current_user()
        if not current_user_obj:
            raise AuthenticationRequired("Not authenticated")
        return with_derived_provider_filter(self.mass, current_user_obj)

    @api_command("auth/scopes")
    async def get_role_scopes(self) -> dict[str, list[str]]:
        """Get the scopes granted by each of the builtin and custom user roles, by role id."""
        return {
            str(role.role_id): sorted(str(scope) for scope in role.scopes)
            for role in await self.get_roles()
        }

    @api_command("auth/roles")
    async def get_roles(self) -> list[Role]:
        """Get all user roles: the builtin roles first, then the custom roles by name."""
        return self._list_roles()

    def get_provisioning_roles(self) -> list[Role]:
        """Return the roles an auth provider can give to the users it creates."""
        return [role for role in self._list_roles() if role.role_id not in IDENTITY_FREE_ROLES]

    @api_command("auth/role/create", required_scope=Scope.USERS_MANAGE)
    async def create_role(self, name: str, scopes: list[Scope]) -> Role:
        """
        Create a custom user role (requires the users.manage scope).

        A custom role always browses, plays and controls players and queues, holds the scopes
        a granted scope is of no use without as well, and is never granted the scopes that
        stay with the admin role.

        :param name: The name of the role, unique among all roles.
        :param scopes: The scopes the role grants.
        :raises InvalidDataError: If the name is invalid or taken, or if a custom role can
            not be granted one of the scopes.
        """
        role = Role(
            role_id=secrets.token_urlsafe(32),
            name=self._validate_role_name(name),
            scopes=custom_role_scopes(scopes),
        )
        await self.database.insert(
            "roles",
            {
                "role_id": role.role_id,
                "name": role.name,
                "scopes": json_dumps(role.scopes),
                "created_at": utc().isoformat(),
            },
        )
        await self._load_custom_roles()
        self.logger.info("Custom role '%s' created", role.name)
        return role

    @api_command("auth/role/update", required_scope=Scope.USERS_MANAGE)
    async def update_role(
        self, role_id: str, name: str | None = None, scopes: list[Scope] | None = None
    ) -> Role:
        """
        Update a custom user role (requires the users.manage scope).

        When its scopes change, the live sessions of the users holding the role are closed,
        so their clients reconnect with the new scopes.

        :param role_id: The id of the custom role.
        :param name: The new name of the role (optional).
        :param scopes: The scopes the role grants from now on (optional).
        :raises InvalidDataError: If the role is builtin or does not exist, if the name is
            invalid or taken, or if a custom role can not be granted one of the scopes.
        """
        role = self._get_custom_role(role_id)
        updated_role = Role(
            role_id=role_id,
            name=role.name if name is None else self._validate_role_name(name, role_id),
            scopes=role.scopes if scopes is None else custom_role_scopes(scopes),
        )
        changes: dict[str, Any] = {"name": updated_role.name}
        # the stored scopes only change when new ones are given, so a rename keeps the
        # scopes of a newer version that this one ignores
        if scopes is not None:
            changes["scopes"] = json_dumps(updated_role.scopes)
        await self.database.update("roles", {"role_id": role_id}, changes)
        await self._load_custom_roles()

        if updated_role.scopes != role.scopes:
            # the new scopes apply right away, but a client holds its own copy of the scopes
            # of each role, which it only reloads when it reconnects
            for row in await self.database.get_rows("users", {"role": role_id}, limit=0):
                self.webserver.disconnect_websockets_for_user(row["user_id"])
        self.logger.info("Custom role '%s' updated", updated_role.name)
        return updated_role

    @api_command("auth/role/delete", required_scope=Scope.USERS_MANAGE)
    async def delete_role(self, role_id: str) -> None:
        """
        Delete a custom user role (requires the users.manage scope).

        :param role_id: The id of the custom role.
        :raises InvalidDataError: If the role is builtin or does not exist, or if a user
            (a disabled one included) still holds it.
        """
        role = self._get_custom_role(role_id)
        if await self.database.get_row("users", {"role": role_id}):
            raise InvalidDataError(
                f"The role {role.name} is still assigned to one or more users",
                translation_key="role_in_use",
            )
        await self.database.delete("roles", {"role_id": role_id})
        await self._load_custom_roles()
        self.logger.info("Custom role '%s' deleted", role.name)

    async def update_user_filters(
        self,
        target_user: User,
        player_filter: list[str] | None,
    ) -> User:
        """Update the player access filter of a user (helper method)."""
        if player_filter is None:
            return target_user
        # the lock the automatic rewrites take as well, so a player that is being removed
        # cannot overwrite the filter an admin just saved
        async with self._user_filter_lock:
            await self.database.update(
                "users",
                {"user_id": target_user.user_id},
                {"player_filter": json_dumps(player_filter)},
            )
            # Refresh target user to get updated filters
            refreshed_user = await self.get_user(target_user.user_id)
            if not refreshed_user:
                raise InvalidDataError("Failed to refresh user after filter update")
            self.webserver.update_active_user(refreshed_user)
        return refreshed_user

    async def remove_from_user_filters(self, player_ids: Collection[str] = ()) -> None:
        """
        Remove the given players from the access filters of all users.

        Call this when a player is permanently removed, so no user is left with an access
        filter that points at something that no longer exists.

        :param player_ids: IDs of the removed players.
        """
        await self._rewrite_user_filters(
            keep_player=(lambda x: x not in player_ids) if player_ids else None,
        )

    async def cleanup_user_shortcuts(
        self,
        rewrite: Callable[[str], Awaitable[str | None]],
    ) -> None:
        """
        Rewrite or remove sidebar shortcuts from all users' preferences.

        :param rewrite: Called for each shortcut URI. Return the URI to keep it,
            a different URI to rewrite it, or None to drop it.
        """
        async with self._user_filter_lock:
            for row in await self.database.get_rows("users", limit=0):
                prefs: dict[str, Any] = json_loads(row["preferences"]) if row["preferences"] else {}
                shortcuts: list[str] = prefs.get(PREF_SIDEBAR_SHORTCUTS, [])
                if not shortcuts:
                    continue
                remaining: list[str] = []
                dropped: list[str] = []
                rewritten: list[str] = []
                for uri in shortcuts:
                    new_uri = await rewrite(uri)
                    if new_uri is None:
                        dropped.append(uri)
                    elif new_uri != uri:
                        remaining.append(new_uri)
                        rewritten.append(f"{uri} -> {new_uri}")
                    else:
                        remaining.append(uri)
                if remaining == shortcuts:
                    continue
                prefs[PREF_SIDEBAR_SHORTCUTS] = remaining
                await self.database.update(
                    "users",
                    {"user_id": row["user_id"]},
                    {"preferences": json_dumps(prefs)},
                )
                if dropped:
                    LOGGER.info(
                        "Removed shortcuts from user '%s': %s",
                        row["username"],
                        ", ".join(dropped),
                    )
                if rewritten:
                    LOGGER.info(
                        "Rewrote shortcuts for user '%s': %s",
                        row["username"],
                        ", ".join(rewritten),
                    )

    async def replace_player_in_user_filters(
        self,
        old_player_id: str,
        new_player_id: str,
        removed_player_ids: Collection[str] = (),
    ) -> None:
        """
        Point the access filters of all users at the replacement of a removed player.

        Call this when a player is automatically replaced by another one, so a user that
        is restricted to the old player follows the replacement instead of silently
        ending up with access to every player.

        :param old_player_id: ID of the player that is replaced.
        :param new_player_id: ID of the player that takes its place, must not be one of
            the removed players.
        :param removed_player_ids: IDs of all players whose config is removed, which
            normally includes the replaced player itself.
        """
        await self._rewrite_user_filters(
            keep_player=(lambda x: x not in removed_player_ids) if removed_player_ids else None,
            map_player=lambda x: new_player_id if x == old_player_id else x,
        )

    @api_command("auth/user/update")
    async def update_user_profile(
        self,
        user_id: str | None = None,
        username: str | None = None,
        display_name: str | None = None,
        avatar_url: str | None = None,
        password: str | None = None,
        role: str | None = None,
        preferences: dict[str, Any] | None = None,
        player_filter: list[str] | None = None,
        email: str | None = None,
        current_password: str | None = None,
    ) -> User:
        """
        Update user profile information.

        Users can update their own profile. Admins can update any user including role and password.
        The username, role and password of the Home Assistant system user can not be changed.
        A guest can not change its own username or password.
        Users who have a password (admins included) need it to change their own password.
        Only a caller with the users.manage scope may set or change an email address.

        :param user_id: User ID to update (optional, defaults to current user).
        :param username: New username (optional, minimum 2 characters, must not be in use).
        :param display_name: New display name, an empty string clears it (optional).
        :param avatar_url: New avatar URL, an empty string clears it (optional).
        :param password: New password (optional, minimum 8 characters).
        :param role: The id of the (builtin or custom) role to assign (optional, set by admin only).
        :param preferences: User preferences dict (completely replaces existing, optional).
        :param player_filter: List of player IDs user has access to (set by admin only, optional).
        :param email: New email address (set by admin only, optional, an empty string clears it).
        :param current_password: The current password, required with a new password for the own
            account when it has one. Ignored otherwise.
        :return: Updated user object.
        :raises InvalidDataError: If a value is refused, or the current password is missing or
            wrong.
        :raises RateLimited: If a wrong current password was given too many times.
        """
        current_user_obj = get_current_user()
        if not current_user_obj:
            raise AuthenticationRequired("Not authenticated")

        # Determine target user
        may_manage_users = has_scope(current_user_obj, Scope.USERS_MANAGE)
        if user_id and user_id != current_user_obj.user_id:
            # Updating another user - requires the users.manage scope
            if not may_manage_users:
                raise InsufficientPermissions(
                    "The users.manage scope is required to update other users"
                )
            target_user = await self.get_user(user_id)
            if not target_user:
                raise InvalidDataError("User not found")
        else:
            # Updating own profile
            target_user = current_user_obj

        if username is not None or password or role:
            _refuse_system_user(target_user.username)
        # Guest access is temporary by design, deny a guest credentials that would outlive it
        if (
            (username is not None or password)
            and target_user.role == UserRole.GUEST
            and not may_manage_users
        ):
            raise InsufficientPermissions(
                "A guest account can not change its own username or password"
            )
        if username is not None:
            await self.ensure_valid_username(username, target_user.user_id)
        if email is not None and not may_manage_users:
            raise InsufficientPermissions(
                "The users.manage scope is required to set an email address"
            )
        if role and not may_manage_users:
            raise InsufficientPermissions("The users.manage scope is required to update user roles")
        if player_filter is not None and not may_manage_users:
            raise InsufficientPermissions(
                "The users.manage scope is required to update player filters"
            )
        if role:
            await self._ensure_role_change_allowed(target_user, role)
        if email and (normalized_email := _normalize_email(email)):
            await self._ensure_valid_email(normalized_email, target_user.user_id)

        # The first write, so a missing or wrong current password leaves everything as it was
        if password:
            target_user = await self._update_profile_password(
                target_user, password, current_password, current_user_obj
            )

        # Update role
        if role:
            success = await self.update_user_role(target_user.user_id, role, current_user_obj)
            if not success:
                raise InvalidDataError("Failed to update role")

            # Refresh target user to get updated role
            refreshed_user = await self.get_user(target_user.user_id)
            if not refreshed_user:
                raise InvalidDataError("Failed to refresh user after role update")
            target_user = refreshed_user

        # Update basic profile fields
        if (
            username is not None
            or display_name is not None
            or avatar_url is not None
            or email is not None
        ):
            updated_user = await self.update_user(
                target_user,
                username=username,
                display_name=display_name,
                avatar_url=avatar_url,
                email=email,
            )
            if not updated_user:
                raise InvalidDataError("Failed to update user profile")
            target_user = updated_user

        # Update preferences if provided
        if preferences is not None:
            target_user = await self.update_user_preferences(target_user, preferences)

        # Update player_filter
        if player_filter is not None:
            target_user = await self.update_user_filters(target_user, player_filter)

        return with_derived_provider_filter(self.mass, target_user)

    @api_command("auth/logout")
    async def logout(self) -> None:
        """Logout current user by revoking the current token."""
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")

        # Get current token from context
        token = get_current_token()
        if not token:
            raise InvalidDataError("No token in context")

        # Find and revoke the token
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        token_row = await self.database.get_row("auth_tokens", {"token_hash": token_hash})
        if token_row:
            await self.database.delete("auth_tokens", {"token_id": token_row["token_id"]})

            # Disconnect any WebSocket connections using this token
            self.webserver.disconnect_websockets_for_token(token_row["token_id"])

        self.logger.info("User '%s' logged out", user.username)

    @api_command("auth/user/providers", alias=True)
    async def get_my_providers(self) -> list[dict[str, Any]]:
        """
        Get current user's linked authentication providers.

        Kept for older clients: auth/user/identities lists what a user signs in with, also
        at identity providers.

        :return: List of provider links, the builtin link with an empty provider_user_id.
        """
        user = get_current_user()
        if not user:
            return []

        # Get provider links from database
        rows = await self.database.get_rows("user_auth_providers", {"user_id": user.user_id})
        providers = [UserAuthProvider.from_dict(dict(row)) for row in rows]
        for provider in providers:
            # the builtin link stores the password hash as its provider user id, and a link
            # of a type this server does not know may hold a credential just as well
            if provider.provider_type in (AuthProviderType.BUILTIN, AuthProviderType.UNKNOWN):
                provider.provider_user_id = ""
        return [p.to_dict() for p in providers]

    @api_command("auth/user/unlink_provider", required_scope=Scope.USERS_MANAGE, alias=True)
    async def unlink_provider(self, user_id: str, provider_type: str) -> bool:
        """
        Unlink authentication provider from user (admin only).

        Kept for older clients: auth/user/identity/unlink unlinks one sign-in of a user.
        The own account is refused: users unlink their own sign-ins with that command and
        change their own password with auth/user/update.

        :param user_id: The user ID.
        :param provider_type: Provider type to unlink.
        :return: True if successful.
        :raises InvalidDataError: If the user is the caller.
        """
        current_user = get_current_user()
        if current_user and current_user.user_id == user_id:
            raise InvalidDataError(
                "A sign-in of the own account can not be unlinked with this command",
                translation_key="own_sign_in_unlink_refused",
            )
        await self.database.delete(
            "user_auth_providers", {"user_id": user_id, "provider_type": provider_type}
        )
        await self.database.commit()
        if user := await self.get_user(user_id):
            self.webserver.update_active_user(user)

        self.logger.info(
            "Auth provider '%s' unlinked from user (user_id=%s)",
            provider_type,
            user_id,
        )
        return True

    @api_command("auth/user/identities")
    async def get_identities(self, user_id: str | None = None) -> list[UserIdentity]:
        """
        Get the accounts at identity providers and Home Assistant that a user signs in with.

        The profile of an identity is the one its provider gave at the last sign-in. A Home
        Assistant account has provider_id "homeassistant" and no profile. A password is not an
        identity, so it is not listed.

        :param user_id: The user to get the identities of, defaults to the current user.
            Another user requires the users.read scope.
        :return: The identities of the user, oldest first.
        :raises InsufficientPermissions: If the caller may not read other users.
        :raises InvalidDataError: If the user does not exist.
        """
        user = await self._get_identity_user(user_id, Scope.USERS_READ)
        return await self.identities.get_linked_identities(user.user_id)

    @api_command("auth/user/identity/unlink")
    async def unlink_identity(self, identity_id: str, user_id: str | None = None) -> None:
        """
        Unlink an identity from a user, so it no longer signs that user in.

        Sessions that are signed in stay signed in: use auth/token/revoke or
        auth/user/disable to end them. The next sign-in with an unlinked account is handled
        as that of a new one: it may be linked to this user again (by its verified email
        address, or for Home Assistant by its username), get a user of its own, or be
        refused. An administrator is never linked again by email address.

        Users can not unlink their own last way to sign in: they keep a password they can
        sign in with, another identity whose auth provider is loaded, or a usable passkey. That
        does not hold for unlinking an identity of another user.

        :param identity_id: The identity_id of the identity, as auth/user/identities returns it.
        :param user_id: The user the identity is linked to, defaults to the current user.
            Another user requires the users.manage scope.
        :raises InsufficientPermissions: If the caller may not manage other users.
        :raises InvalidDataError: If the user does not exist, has no such identity, or would
            lose its own last way to sign in.
        """
        user = await self._get_identity_user(user_id, Scope.USERS_MANAGE)
        current_user = get_current_user()
        assert current_user is not None  # the lookup above raises without a user
        identity = await self.identities.unlink_identity(
            user.user_id, identity_id, keep_last=user.user_id == current_user.user_id
        )
        self.logger.info(
            "Sign-in with '%s' unlinked from user '%s' by user '%s'",
            identity.provider_id,
            user.username,
            current_user.username,
        )

    @api_command("auth/passkey/register/options")
    async def start_passkey_registration(self) -> dict[str, Any]:
        """
        Start adding a passkey to the current user.

        The passkey works on the address of this connection: the domain of the External URL, or
        the remote app for a connection over Remote Access.

        :return: The challenge_id for auth/passkey/register/verify, which takes the answer within
            5 minutes, and the options for the browser (PublicKeyCredentialCreationOptionsJSON).
        :raises InsufficientPermissions: If the user can not add a passkey, such as a guest.
        :raises InvalidDataError: If passkeys do not work over this connection.
        :raises RateLimited: If too many passkey prompts are open.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        return await self.passkeys.start_registration(user, self._get_calling_transport())

    @api_command("auth/passkey/register/verify")
    async def finish_passkey_registration(
        self, challenge_id: str, credential: dict[str, Any], name: str | None = None
    ) -> PasskeyInfo:
        """
        Add the passkey that the browser made to the current user.

        A challenge_id can be used once: after a refused passkey a new one is needed. Only a
        refused name leaves it usable.

        :param challenge_id: The challenge_id of auth/passkey/register/options, asked for by the
            same user.
        :param credential: The credential the browser made (RegistrationResponseJSON).
        :param name: The name of the passkey, 1 to 64 characters. Defaults to "Passkey".
        :return: The new passkey.
        :raises InvalidDataError: If the name is not valid or the passkey can not be added.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        return await self.passkeys.finish_registration(user, challenge_id, credential, name)

    @api_command("auth/passkey/addresses")
    async def get_passkey_addresses(self) -> list[str]:
        """
        Get the addresses that passkeys of this server work on right now.

        :return: The origin of the External URL when passkeys work there, and that of the remote
            app while Remote Access is enabled.
        """
        return self.passkeys.get_addresses()

    @api_command("auth/passkey/list")
    async def get_passkeys(self, user_id: str | None = None) -> list[PasskeyInfo]:
        """
        Get the passkeys of a user.

        A passkey only works on the host name in its rp_id. One that is not usable was made for
        an address that this server does not have right now.

        :param user_id: The user to get the passkeys of, defaults to the current user.
            Another user requires the users.read scope.
        :return: The passkeys of the user, oldest first.
        :raises InsufficientPermissions: If the caller may not read other users.
        :raises InvalidDataError: If the user does not exist.
        """
        user = await self._get_identity_user(user_id, Scope.USERS_READ)
        return await self.passkeys.list_passkeys(user.user_id)

    @api_command("auth/passkey/rename")
    async def rename_passkey(self, credential_id: str, name: str) -> None:
        """
        Give a passkey of the current user another name.

        :param credential_id: The credential_id of the passkey, as auth/passkey/list returns it.
        :param name: The new name, 1 to 64 characters.
        :raises InvalidDataError: If the name is not valid or the user has no such passkey.
        """
        user = get_current_user()
        if not user:
            raise AuthenticationRequired("Not authenticated")
        await self.passkeys.rename_passkey(user.user_id, credential_id, name)

    @api_command("auth/passkey/delete")
    async def delete_passkey(self, credential_id: str, user_id: str | None = None) -> None:
        """
        Remove a passkey from a user, so it no longer signs that user in.

        Sessions that are signed in stay signed in: use auth/token/revoke or
        auth/user/disable to end them.

        Users can not remove their own last way to sign in, by the rule of
        auth/user/identity/unlink. That does not hold for a passkey of another user.

        :param credential_id: The credential_id of the passkey, as auth/passkey/list returns it.
        :param user_id: The user that has the passkey, defaults to the current user.
            Another user requires the users.manage scope.
        :raises InsufficientPermissions: If the caller may not manage other users.
        :raises InvalidDataError: If the user does not exist, has no such passkey, or would lose
            its own last way to sign in.
        """
        user = await self._get_identity_user(user_id, Scope.USERS_MANAGE)
        current_user = get_current_user()
        assert current_user is not None  # the lookup above raises without a user
        await self.passkeys.delete_passkey(
            user.user_id, credential_id, keep_last=user.user_id == current_user.user_id
        )
        self.logger.info(
            "Passkey removed from user '%s' by user '%s'", user.username, current_user.username
        )

    # ==================== Join Code Methods ====================

    async def generate_join_code(
        self,
        user: User,
        expires_in_hours: int = JOIN_CODE_DEFAULT_EXPIRY_HOURS,
        max_uses: int = 1,
        device_name: str = "Short Code Login",
    ) -> tuple[str, datetime]:
        """
        Generate a short join code for link/QR-based login.

        This creates a short alphanumeric code that can be exchanged for a JWT token.
        Used for features like the party provider guest access, device pairing,
        or other short-code authentication flows.

        :param user: The guest user that tokens created from this code will belong to.
        :param expires_in_hours: Hours until code expires (default: 8).
        :param max_uses: Maximum number of uses (0 = unlimited).
        :param device_name: Device name for tokens created with this code.
        :return: Tuple of (code, expires_at datetime).
        """
        if expires_in_hours <= 0:
            raise ValueError("expires_in_hours must be positive")
        if max_uses < 0:
            raise ValueError("max_uses must be non-negative (0 = unlimited)")
        if user.role != UserRole.GUEST:
            raise ValueError("Join codes can only be generated for guest accounts")

        now = utc()
        expires_at = now + timedelta(hours=expires_in_hours)

        for _ in range(3):  # Try up to 3 times to avoid code collisions
            code = "".join(secrets.choice(SHORT_CODE_CHARSET) for _ in range(JOIN_CODE_LENGTH))
            code_data = {
                "code_id": secrets.token_urlsafe(32),
                "code": code,
                "user_id": user.user_id,
                "created_at": now.isoformat(),
                "expires_at": expires_at.isoformat(),
                "max_uses": max_uses,
                "use_count": 0,
                "device_name": device_name,
            }
            try:
                await self.database.insert("join_codes", code_data)
                await self.database.commit()
                self.logger.info(
                    "Join code generated for user %s (expires: %s, max_uses: %s)",
                    user.username,
                    expires_at,
                    max_uses,
                )
                return code, expires_at
            except IntegrityError:
                self.logger.warning("Join code collision, retrying...")
                continue

        raise RuntimeError("Failed to generate a unique join code after 3 attempts")

    async def revoke_join_codes(self, user: User) -> int:
        """
        Revoke all join codes for a user.

        :param user: The user whose join codes should be revoked.
        :return: Number of codes revoked.
        """
        cursor = await self.database.execute(
            "DELETE FROM join_codes WHERE user_id = :user_id",
            {"user_id": user.user_id},
        )
        await self.database.commit()

        count = int(cursor.rowcount)
        if count > 0:
            self.logger.info("Revoked %d join code(s) for user %s", count, user.username)
        return count

    async def get_active_join_code(self, user: User) -> str | None:
        """
        Get the most recently created, non-expired join code for a user.

        :param user: The user to look up codes for.
        :return: The join code string if found, None otherwise.
        """
        now = utc()
        cursor = await self.database.execute(
            """
            SELECT code FROM join_codes
            WHERE user_id = :user_id
            AND expires_at > :now
            AND (max_uses = 0 OR use_count < max_uses)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            {"user_id": user.user_id, "now": now.isoformat()},
        )
        row = await cursor.fetchone()
        return str(row["code"]) if row else None

    async def get_join_code_expiry(self, code: str, user: User | None = None) -> datetime | None:
        """
        Get the expiry datetime for an active join code.

        :param code: The join code to look up.
        :param user: Optional user that must own the join code.
        :return: The expiry datetime if the code is active, None otherwise.
        """
        query = """
            SELECT expires_at FROM join_codes
            WHERE code = :code
            AND expires_at > :now
            AND (max_uses = 0 OR use_count < max_uses)
            """
        params: dict[str, Any] = {"code": code.upper(), "now": utc().isoformat()}
        if user is not None:
            query += "AND user_id = :user_id "
            params["user_id"] = user.user_id
        cursor = await self.database.execute(query + "LIMIT 1", params)
        row = await cursor.fetchone()
        return datetime.fromisoformat(str(row["expires_at"])) if row else None

    @api_command("auth/join_code/exchange", authenticated=False)
    async def exchange_join_code(self, code: str) -> dict[str, Any] | AuthFailure:
        """
        Exchange a join code for an access token (public API).

        This is the public API endpoint for short-code authentication.
        Clients call this with a code (e.g., from QR scan or link) to receive a JWT token.

        :param code: The short join code.
        :return: Authentication result with access token if successful.
        """
        rate_limit_key, key_is_exclusive = _client_rate_limit_key()
        async with self._join_code_exchange_lock:
            if throttled := await self._check_join_code_rate_limit(rate_limit_key):
                return throttled

            exchanged = await self._exchange_join_code(code)

            if not exchanged:
                await self._join_code_rate_limiter.record_failed_attempt(rate_limit_key)
                await self._join_code_global_rate_limiter.record_failed_attempt(
                    JOIN_CODE_GLOBAL_RATE_LIMIT_KEY
                )
                return AuthFailure("Invalid or expired join code", "join_code_invalid")

            # A bucket is only cleared when it belongs to one caller alone, so presenting a
            # valid code never lifts the throttle for anyone else.
            if key_is_exclusive:
                await self._join_code_rate_limiter.clear_attempts(rate_limit_key)

        token, user = exchanged
        return {
            "success": True,
            "access_token": token,
            "user": {
                "user_id": user.user_id,
                "username": user.username,
                "role": user.role,
                "has_password": user.has_password,
            },
        }

    @api_command("auth/join_codes", required_scope=Scope.USERS_MANAGE)
    async def list_join_codes(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """
        List join codes, optionally filtered by user (admin only).

        :param user_id: Optional user ID to filter codes for.
        :return: List of join code records.
        """
        filter_args = {"user_id": user_id} if user_id else None
        rows = await self.database.get_rows("join_codes", filter_args, limit=100)
        return [dict(row) for row in rows]

    @api_command("auth/join_code/revoke", required_scope=Scope.USERS_MANAGE)
    async def revoke_join_code(self, code_id: str) -> None:
        """
        Revoke a specific join code (admin only).

        :param code_id: The code ID to revoke.
        """
        code_row = await self.database.get_row("join_codes", {"code_id": code_id})
        if not code_row:
            raise InvalidDataError("Join code not found")

        await self.database.delete("join_codes", {"code_id": code_id})
        await self.database.commit()
        self.logger.info("Join code revoked (code_id=%s)", code_id)

    async def _setup_database(self) -> None:
        """Set up database schema and handle migrations."""
        # Always create tables if they don't exist
        await self._create_database_tables()

        # Check current schema version
        try:
            if db_row := await self.database.get_row("settings", {"key": "schema_version"}):
                prev_version = int(db_row["value"])
            else:
                # a new database, or one whose first start ended before the version was stored
                prev_version = DB_SCHEMA_VERSION if await self._has_user_email_column() else 6
        except (TypeError, ValueError, sqlite3.Error) as err:
            # migrating from an unknown version could delete all users, so stop instead
            msg = (
                "Could not read the schema version of the auth database "
                f"({self.database.db_path}): {err}. Nothing was changed."
            )
            raise SetupFailedError(msg) from err

        # Perform migration if needed
        if prev_version < DB_SCHEMA_VERSION:
            self.logger.warning(
                "Performing database migration from schema version %s to %s",
                prev_version,
                DB_SCHEMA_VERSION,
            )
            await self._migrate_database(prev_version)

        # Store current schema version
        await self.database.insert_or_replace(
            "settings",
            {"key": "schema_version", "value": str(DB_SCHEMA_VERSION), "type": "int"},
        )

        # Create indexes
        await self._create_database_indexes()
        await self.database.commit()

    async def _create_database_tables(self) -> None:
        """Create database tables."""
        # Settings table (for schema version and other settings)
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                type TEXT
            )
            """
        )
        # Users table
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                display_name TEXT,
                avatar_url TEXT,
                preferences json NOT NULL DEFAULT '{}',
                player_filter json NOT NULL DEFAULT '[]',
                -- no longer read, kept only to avoid a schema bump
                provider_filter json NOT NULL DEFAULT '[]',
                email TEXT
            )
            """
        )
        # User auth provider links (many-to-many)
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS user_auth_providers (
                link_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                provider_user_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(provider_type, provider_user_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        # Auth tokens table
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_tokens (
                token_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT,
                last_used_at TEXT,
                is_long_lived INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        # Join codes table (for short code to JWT exchange, used by providers like party)
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS join_codes (
                code_id TEXT PRIMARY KEY,
                code TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                max_uses INTEGER DEFAULT 0,
                use_count INTEGER DEFAULT 0,
                last_used_at TEXT,
                device_name TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        # Custom user roles (the builtin roles are defined in code and never stored)
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS roles (
                role_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                scopes json NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )
            """
        )
        # External identities (OIDC and other identity providers) linked to a user
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS user_identities (
                identity_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                issuer TEXT NOT NULL,
                subject TEXT NOT NULL,
                email TEXT,
                email_verified INTEGER NOT NULL DEFAULT 0,
                display_name TEXT,
                username_hint TEXT,
                claims json NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                last_login_at TEXT,
                refresh_token TEXT,
                UNIQUE(issuer, subject)
            )
            """
        )
        # Passkeys of users
        await self.database.execute(
            """
            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                credential_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                rp_id TEXT NOT NULL,
                -- AttestedCredentialData of the fido2 library, which holds the public key
                public_key BLOB NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                transports json NOT NULL DEFAULT '[]',
                name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            )
            """
        )
        await self.database.commit()

    async def _create_database_indexes(self) -> None:
        """Create database indexes."""
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_auth_providers_user "
            "ON user_auth_providers(user_id)"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_auth_providers_provider "
            "ON user_auth_providers(provider_type, provider_user_id)"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_tokens_user ON auth_tokens(user_id)"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_tokens_hash ON auth_tokens(token_hash)"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_join_codes_user ON join_codes(user_id)"
        )
        await self.database.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) "
            "WHERE email IS NOT NULL"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_identities_user ON user_identities(user_id)"
        )
        await self.database.execute(
            "CREATE INDEX IF NOT EXISTS idx_webauthn_credentials_user "
            "ON webauthn_credentials(user_id)"
        )

    async def _migrate_database(self, from_version: int) -> None:
        """
        Perform database migration.

        :param from_version: The schema version to migrate from.
        """
        self.logger.info(
            "Migrating auth database from version %s to %s", from_version, DB_SCHEMA_VERSION
        )
        # Migration to version 2: Recreate tables due to password salt breaking change
        if from_version < 2:
            # Drop all auth-related tables
            await self.database.execute("DROP TABLE IF EXISTS auth_tokens")
            await self.database.execute("DROP TABLE IF EXISTS user_auth_providers")
            await self.database.execute("DROP TABLE IF EXISTS users")
            await self.database.commit()

            # Recreate tables with current schema
            await self._create_database_tables()

        # Migration to version 3: Add player_filter and provider_filter columns
        if from_version < 3:
            with contextlib.suppress(OperationalError):
                # Column(s) may already exist
                await self.database.execute(
                    "ALTER TABLE users ADD COLUMN player_filter json NOT NULL DEFAULT '[]'"
                )
                await self.database.execute(
                    "ALTER TABLE users ADD COLUMN provider_filter json NOT NULL DEFAULT '[]'"
                )
            await self.database.commit()

        # Migration to version 4: Make usernames case-insensitive by converting to lowercase
        if from_version < 4:
            await self.database.execute("UPDATE users SET username = LOWER(username)")
            await self.database.commit()

        # Migration to version 5: Add join codes table
        if from_version < 5:
            await self.database.execute(
                """
                CREATE TABLE IF NOT EXISTS join_codes (
                    code_id TEXT PRIMARY KEY,
                    code TEXT NOT NULL UNIQUE,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    max_uses INTEGER DEFAULT 0,
                    use_count INTEGER DEFAULT 0,
                    last_used_at TEXT,
                    device_name TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                )
                """
            )
            await self.database.commit()

        # Migration to version 6: the shared guest accounts of party, music quiz and the
        # dashboard viewer only sign in with a join code. Their builtin login link holds the
        # password hash (provider_user_id), so deleting the link removes the password.
        if from_version < 6:
            await self.database.execute(
                "DELETE FROM user_auth_providers WHERE provider_type = :provider_type "
                "AND user_id IN (SELECT user_id FROM users WHERE role = :role AND username IN "
                "('party_guest', 'music_quiz_guest', 'dashboard_viewer'))",
                {"provider_type": AuthProviderType.BUILTIN.value, "role": UserRole.GUEST.value},
            )
            await self.database.commit()

        # Migration to version 7: Add the user email and the external identities table
        if from_version < 7:
            if not await self._has_user_email_column():
                await self.database.execute("ALTER TABLE users ADD COLUMN email TEXT")
            await self._create_database_tables()
            await self._create_database_indexes()
            await self.database.commit()

    async def _has_user_email_column(self) -> bool:
        """Return whether the users table has the email column of schema version 7."""
        return bool(
            await self.database.get_count_from_query(
                "SELECT name FROM pragma_table_info('users') WHERE name = 'email'"
            )
        )

    async def _get_or_create_jwt_secret(self) -> str:
        """
        Get or create JWT secret key from database.

        :return: JWT secret key for signing tokens.
        """
        # Try to get existing secret
        if secret_row := await self.database.get_row("settings", {"key": "jwt_secret"}):
            return str(secret_row["value"])

        # Generate new secret
        jwt_secret = JWTHelper.generate_secret_key()

        # Store in database
        await self.database.insert_or_replace(
            "settings",
            {"key": "jwt_secret", "value": jwt_secret, "type": "string"},
        )
        await self.database.commit()

        self.logger.info("Generated new JWT secret key")
        return jwt_secret

    async def _setup_login_providers(self) -> None:
        """Set up the built-in login provider."""
        self.login_providers["builtin"] = BuiltinLoginProvider(self.mass, "builtin", {})

    def _get_auth_providers(self) -> list[AuthProvider]:
        """Return the loaded auth providers, also those whose sign-in is unavailable right now."""
        return [
            provider
            for provider in self.mass.providers
            if isinstance(provider, AuthProvider)
            and provider.available
            and not provider.unloading
            and provider.sign_in_method_id not in RESERVED_SIGN_IN_METHOD_IDS
        ]

    def _get_auth_provider_by_instance_id(self, instance_id: str) -> AuthProvider | None:
        """
        Return the loaded auth provider with a provider instance id, if any.

        :param instance_id: The instance id of the auth provider.
        """
        return next((p for p in self._get_auth_providers() if p.instance_id == instance_id), None)

    def _get_linked_auth_provider(self, provider_id: str) -> AuthProvider | None:
        """
        Return the loaded auth provider of a linked identity, if any.

        :param provider_id: The provider_id of the identity: the instance id of the auth
            provider, or the id clients start a sign-in with.
        """
        return self._get_auth_provider_by_instance_id(provider_id) or self.get_auth_provider(
            provider_id
        )

    async def _complete_redirect_sign_in(
        self, provider: AuthProvider, pending: PendingLogin, params: Mapping[str, str]
    ) -> User:
        """
        Complete a redirect sign-in with its auth provider and return the user it signs in.

        :param provider: The auth provider the sign-in was started with.
        :param pending: The sign-in the browser returned for.
        :param params: The parameters the browser returned with.
        :raises AuthenticationFailed: If the sign-in can not be completed or the user may not
            sign in.
        """
        try:
            identity = await provider.complete_authorization(pending, params)
        except LoginFlowError as err:
            raise AuthenticationFailed(
                str(err), translation_key=err.translation_key, translation_args=err.translation_args
            ) from err
        return await provider.resolve_user(identity, pending)

    async def _issue_authorization_code(
        self, provider: AuthProvider, pending: PendingLogin, params: Mapping[str, str]
    ) -> AuthResult:
        """
        Verify who a redirect sign-in is of and return a one-time code for its client.

        :param provider: The auth provider the sign-in was started with.
        :param pending: The sign-in the browser returned for.
        :param params: The parameters the browser returned with.
        """
        try:
            identity = await provider.complete_authorization(pending, params)
        except LoginFlowError as err:
            return _get_failed_sign_in(pending, str(err), err.translation_key)
        return self._get_one_time_code_result(pending, provider.sign_in_method_id, identity)

    def _get_one_time_code_result(
        self, pending: PendingLogin, provider_id: str, signed_in: ExternalIdentity | str
    ) -> AuthResult:
        """
        Return the result of a verified redirect sign-in with a one-time code for its client.

        :param pending: The sign-in.
        :param provider_id: The id clients start the sign-in with.
        :param signed_in: The verified identity, or the user_id of the user who signed in.
        """
        try:
            authorization_code = self.authorization_codes.issue(pending, signed_in)
        except RateLimited as err:
            return _get_failed_sign_in(pending, str(err), err.translation_key)
        return AuthResult(
            success=True,
            authorization_code=authorization_code,
            return_url=pending.return_url,
            provider_id=provider_id,
            purpose=pending.purpose,
        )

    async def _complete_sign_in_test(
        self, pending: PendingLogin, code: str, params: Mapping[str, str]
    ) -> AuthResult:
        """
        Hand the identity of a sign-in test to the setup flow that waits for it.

        :param pending: The sign-in the browser returned for.
        :param code: The authorization code the browser returned with.
        :param params: The parameters the browser returned with.
        """
        test = self._sign_in_tests.pop(pending.state, None)
        if not test:
            return AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
        authorizer, waiting = test
        error: LoginFlowError | None = None
        identity: ExternalIdentity | None = None
        if not AUTH_CODE_RE.fullmatch(code):
            error = LoginFlowError("authentication_failed", "Invalid authorization code")
        else:
            try:
                identity = await authorizer.complete_authorization(pending, params)
            except LoginFlowError as err:
                error = err
            except Exception:
                if not waiting.done():
                    waiting.set_exception(
                        LoginFlowError(
                            "authentication_failed", "The sign-in could not be completed"
                        )
                    )
                raise
        # the setup flow may have stopped waiting while the identity provider was asked
        if waiting.done():
            return AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
        if identity is None:
            assert error is not None  # for type checking
            waiting.set_exception(error)
            return AuthResult(success=False, error=str(error), purpose="test")
        waiting.set_result(identity)
        return AuthResult(success=True, purpose="test")

    def _get_redirect_uri(
        self,
        transport: AuthTransport,
        *,
        redirect_target: RedirectTarget = "server",
        return_url: str | None = None,
        request_host: str | None = None,
        https_only: bool = False,
    ) -> str:
        """
        Return the callback URL a sign-in sends to the identity provider.

        :param transport: How the client that starts the sign-in reaches the server.
        :param redirect_target: Where the browser returns to.
        :param return_url: The URL the client returns to after signing in, if any.
        :param request_host: The host (and any port) the client used to reach the server.
        :param https_only: Whether the identity provider only returns to an https address.
        :raises LoginFlowError: If the browser has no address to return to.
        """
        callback_base_url = self.webserver.get_auth_callback_base(
            transport,
            redirect_target=redirect_target,
            return_url=return_url,
            request_host=request_host,
            https_only=https_only,
        )
        if callback_base_url is None:
            if transport is AuthTransport.INGRESS:
                raise LoginFlowError(
                    "authentication_failed", "Sign-in with a redirect is not available over Ingress"
                )
            raise LoginFlowError(
                "https_external_url_required",
                "This sign-in needs an External URL that starts with https",
            )
        # the provider is found from the state, so one callback URL serves every provider
        if transport is AuthTransport.REMOTE and redirect_target == "app":
            return f"{callback_base_url}/auth/callback/"
        return f"{callback_base_url}/auth/callback"

    async def _build_authorization_url(
        self, authorizer: SignInAuthorizer, pending: PendingLogin
    ) -> str | None:
        """
        Return the URL the browser opens for a sign-in, dropping the sign-in without one.

        :param authorizer: What signs in at the identity provider.
        :param pending: The sign-in that was started.
        """
        auth_url = None
        try:
            auth_url = await authorizer.build_authorization_url(pending)
        finally:
            if not auth_url:
                self.pending_logins.pop(pending.state)
        return auth_url

    def _start_app_passkey_sign_in(
        self, return_url: str | None, code_challenge: str | None
    ) -> tuple[str, PendingLogin]:
        """
        Start a sign-in with a passkey that returns to the mobile app over Remote Access.

        :param return_url: The (validated) URL the page of the remote app returns to.
        :param code_challenge: The (validated) PKCE S256 code challenge of the app.
        :return: The URL of the page, and the started sign-in.
        :raises RateLimited: If too many sign-ins are pending or too many passkey prompts are open.
        """
        pending = self.pending_logins.start(
            PASSKEY_SIGN_IN_METHOD_ID,
            AuthTransport.REMOTE,
            APP_SIGN_IN_PAGE_URL,
            redirect_target="app",
            return_url=return_url,
            client_code_challenge=code_challenge,
            idp_code_verifier="",
        )
        try:
            started = self.passkeys.start_sign_in(AuthTransport.REMOTE)
        except Exception:
            self.pending_logins.pop(pending.state)
            raise
        pending.passkey_challenge_id = started["challenge_id"]
        values = urlencode(
            {
                "state": pending.state,
                "challenge": started["options"]["challenge"],
                "remote_id": self.webserver.remote_access.remote_id,
            }
        )
        # a browser keeps the fragment to itself, so the web host never receives the values
        return f"{APP_SIGN_IN_PAGE_URL}#{values}", pending

    async def _has_non_system_users(self) -> bool:
        """Check if any non-system users exist."""
        user_rows = await self.database.get_rows("users", limit=10)
        return any(row["username"] != HOMEASSISTANT_SYSTEM_USER for row in user_rows)

    async def _migrate_system_user_role(self) -> None:
        """Migrate the Home Assistant system user of pre-existing installs to the service role."""
        user_row = await self.database.get_row(
            "users", {"username": normalize_username(HOMEASSISTANT_SYSTEM_USER)}
        )
        if user_row and user_row["role"] != UserRole.SERVICE.value:
            await self.database.update(
                "users", {"user_id": user_row["user_id"]}, {"role": UserRole.SERVICE.value}
            )
            self.logger.info(
                "Updated Home Assistant system user role to %s", UserRole.SERVICE.value
            )

    async def _load_custom_roles(self) -> None:
        """Load the custom roles from the database, without scopes a custom role can not hold."""
        custom_roles: dict[str, Role] = {}
        for row in await self.database.get_rows("roles", limit=0):
            try:
                stored_values = {str(value) for value in json_loads(row["scopes"])}
            except ValueError, TypeError:
                # the role stays listed, so an admin can still give it its scopes again
                self.logger.warning("Custom role '%s' has unreadable scopes", row["name"])
                stored_values = set()
            # an unknown scope (of a newer version) or one a custom role may not hold
            # grants nothing, so only that scope is dropped instead of the entire role
            if refused := {v for v in stored_values if Scope(v) in CUSTOM_ROLE_FORBIDDEN_SCOPES}:
                self.logger.warning(
                    "Ignoring scopes %s of custom role '%s'",
                    ", ".join(sorted(refused)),
                    row["name"],
                )
            custom_roles[row["role_id"]] = Role(
                role_id=row["role_id"],
                name=row["name"],
                scopes=custom_role_scopes(Scope(value) for value in stored_values - refused),
            )
        self._custom_roles = custom_roles
        set_custom_role_scopes({role.role_id: role.scopes for role in custom_roles.values()})

    def _get_custom_role(self, role_id: str) -> Role:
        """Return the custom role with the given id, raise for a builtin or unknown role."""
        if role_id in ROLE_SCOPES:
            raise InvalidDataError(
                f"The builtin role {role_id} can not be changed or removed",
                translation_key="builtin_role_readonly",
            )
        if role := self._custom_roles.get(role_id):
            return role
        raise InvalidDataError(f"Unknown role: {role_id}", translation_key="role_not_found")

    def _list_roles(self) -> list[Role]:
        """Return all user roles: the builtin roles first, then the custom roles by name."""
        builtin_roles = [
            Role(role_id=role_id, name=name, scopes=sorted(ROLE_SCOPES[role_id]), builtin=True)
            for role_id, name in BUILTIN_ROLE_NAMES.items()
        ]
        custom_roles = sorted(self._custom_roles.values(), key=lambda role: role.name.casefold())
        return [*builtin_roles, *custom_roles]

    def _ensure_role_exists(self, role_id: str) -> None:
        """Raise when neither a builtin nor a custom role has the given id."""
        if role_id not in ROLE_SCOPES and role_id not in self._custom_roles:
            raise InvalidDataError(f"Unknown role: {role_id}", translation_key="role_not_found")

    async def _ensure_role_change_allowed(self, user: User, new_role: str) -> None:
        """
        Raise when a user can not be given a role.

        Nothing is written, so a caller with more to save can refuse the whole update first.

        :param user: The user.
        :param new_role: The id of the (builtin or custom) role to assign.
        :raises InvalidDataError: If the role does not exist, if the user owns music sources the
            role can not own, or if the user is the last enabled administrator.
        """
        self._ensure_role_exists(new_role)
        if new_role != user.role:
            self._ensure_can_own_its_music_sources(replace(user, role=new_role))
            await self._ensure_not_last_admin(user)

    def _ensure_can_own_its_music_sources(self, user: User) -> None:
        """
        Raise when a user owns music sources that its role can not own.

        :param user: The user, with the role it has or is about to get.
        """
        # config.providers.own is the scope a member needs to manage the sources it owns. A user
        # that owns one is not given a role without it, or it would keep the source with no way
        # left to manage it.
        if not has_scope(user, Scope.CONFIG_PROVIDERS_OWN) and own_music_sources(self.mass, user):
            raise InvalidDataError(
                "This role can not own a music source.",
                translation_key="role_can_not_own_music_sources",
            )

    def _validate_role_name(self, name: str, role_id: str | None = None) -> str:
        """
        Return the given role name without surrounding whitespace, raise if a role can not have it.

        :param name: The name to validate.
        :param role_id: The id of the custom role the name is for, None for a new role.
        """
        name = name.strip()
        if not name or len(name) > ROLE_NAME_MAX_LENGTH:
            raise InvalidDataError(
                f"A role name must be between 1 and {ROLE_NAME_MAX_LENGTH} characters long",
                translation_key="role_name_invalid",
                translation_args=[ROLE_NAME_MAX_LENGTH],
            )
        taken = {role.name for role in self._custom_roles.values() if role.role_id != role_id}
        taken.update(ROLE_SCOPES, BUILTIN_ROLE_NAMES.values())
        if name.casefold() in {taken_name.casefold() for taken_name in taken}:
            raise InvalidDataError(
                f"A role named {name} already exists", translation_key="role_name_taken"
            )
        return name

    async def _ensure_valid_email(self, email: str, user_id: str | None = None) -> None:
        """
        Raise when a user can not get the given (normalized) email address.

        :param email: The email address to check, in its stored form.
        :param user_id: The id of the user the address is for, None for a new user.
        :raises InvalidDataError: If it is no email address, or another user holds it.
        """
        if "@" not in email:
            raise InvalidDataError(
                f"{email} is not an email address", translation_key="email_invalid"
            )
        user_row = await self.database.get_row("users", {"email": email})
        if user_row and user_row["user_id"] != user_id:
            raise InvalidDataError(
                f"The email address {email} is already in use", translation_key="email_taken"
            )

    async def _get_user_row(self, user_id: str) -> Mapping[str, Any] | None:
        """
        Return the row a user is built from, None if there is no such user.

        :param user_id: The user ID.
        """
        rows = await self.database.get_rows_from_query(
            f"{USER_ROWS_QUERY} WHERE users.user_id = :user_id", {"user_id": user_id}, limit=1
        )
        return rows[0] if rows else None

    async def _get_identity_user(self, user_id: str | None, scope: Scope) -> User:
        """
        Return the user whose identities or passkeys the current user asks for.

        :param user_id: The ID of the user, None for the current user.
        :param scope: The scope the current user needs when it asks for another user.
        :raises AuthenticationRequired: If there is no current user.
        :raises InsufficientPermissions: If the current user lacks the scope.
        :raises InvalidDataError: If the user does not exist.
        """
        current_user = get_current_user()
        if not current_user:
            raise AuthenticationRequired("Not authenticated")
        if not user_id or user_id == current_user.user_id:
            return current_user
        if not has_scope(current_user, scope):
            raise InsufficientPermissions(
                f"The {scope} scope is required for the sign-ins of other users"
            )
        user = await self.get_user(user_id, include_disabled=True)
        if not user:
            raise InvalidDataError("User not found")
        return user

    async def _ensure_not_last_admin(self, user: User) -> None:
        """
        Raise when the given user is the last enabled administrator.

        :param user: The user that is about to lose its admin rights.
        """
        if user.role != UserRole.ADMIN or not user.enabled:
            return
        if not await self.database.get_count_from_query(
            "SELECT user_id FROM users WHERE role = :role AND enabled = 1 AND user_id != :user_id",
            {"role": UserRole.ADMIN.value, "user_id": user.user_id},
        ):
            raise InvalidDataError(
                "Music Assistant needs at least one enabled administrator",
                translation_key="last_admin",
            )

    async def _prune_orphaned_user_rows(self) -> None:
        """Drop rows in the user-linked tables whose user no longer exists."""
        # this is optional hygiene, so a failure must never take the server down with it
        try:
            total = 0
            for table in USER_LINKED_TABLES:
                cursor = await self.database.execute(
                    f"DELETE FROM {table} WHERE user_id NOT IN (SELECT user_id FROM users)"
                )
                total += int(cursor.rowcount)
            await self.database.commit()
            if total > 0:
                self.logger.info("Cleaned up %d row(s) of deleted user(s)", total)
        except Exception as err:  # noqa: BLE001 - optional hygiene, see the comment above
            self.logger.warning("Failed to clean up rows of deleted users: %s", err)

    async def _rewrite_user_filters(
        self,
        keep_player: Callable[[str], bool] | None,
        map_player: Callable[[str], str] | None = None,
    ) -> None:
        """
        Rewrite the access filters of all users.

        :param keep_player: Returns False for the player entries that must be dropped.
        :param map_player: Maps a player entry onto its replacement, applied before keep_player.
        """
        if keep_player is None and map_player is None:
            return
        # removing a provider wipes the config of its players one by one, so without the lock
        # those rewrites would read the same filter and each undo the other's removal
        async with self._user_filter_lock:
            for row in await self.database.get_rows("users", limit=0):
                current: list[str] = json_loads(row["player_filter"])
                remaining: list[str] = []
                dropped: list[str] = []
                for entry in current:
                    mapped = map_player(entry) if map_player else entry
                    if keep_player and not keep_player(mapped):
                        dropped.append(entry)
                    elif mapped not in remaining:
                        remaining.append(mapped)
                if remaining == current:
                    continue
                if not dropped:
                    self.logger.info(
                        "Updated the player_filter of user '%s' to %s",
                        row["username"],
                        ", ".join(remaining),
                    )
                elif remaining:
                    self.logger.info(
                        "Removed %s from the player_filter of user '%s'",
                        ", ".join(dropped),
                        row["username"],
                    )
                else:
                    # An empty filter means unrestricted. A user whose entries are all gone is
                    # deliberately left unrestricted, the alternative being an account that
                    # can see nothing at all.
                    self.logger.warning(
                        "Removed the last entries (%s) from the player_filter of user '%s'. "
                        "This user is no longer restricted, adjust the access settings if needed.",
                        ", ".join(dropped),
                        row["username"],
                    )
                await self.database.update(
                    "users",
                    {"user_id": row["user_id"]},
                    {"player_filter": json_dumps(remaining)},
                )
                # a session holds its own copy of the User object, so the live ones have to
                # follow or they keep applying the filter that was just rewritten
                if user := await self.get_user(row["user_id"]):
                    self.webserver.update_active_user(user)

    async def _migrate_playlog_to_first_user(self, user_id: str) -> None:
        """
        Migrate all existing playlog entries to the first user.

        This is called automatically when the first non-system user is created.
        All existing playlog entries (which have NULL userid) will be updated
        to belong to this first user.

        :param user_id: The user ID of the first user.
        """
        try:
            # Update all playlog entries with NULL userid to this user
            await self.mass.music.database.execute(
                f"UPDATE {DB_TABLE_MEDIA_PROGRESS} SET userid = :userid WHERE userid IS NULL",
                {"userid": user_id},
            )
            await self.mass.music.database.commit()
            self.logger.info("Migrated existing playlog entries to first user: %s", user_id)
        except Exception as err:  # noqa: BLE001 - best effort, must not block creating the first user
            self.logger.warning("Failed to migrate playlog entries: %s", err)

    async def _update_profile_password(
        self,
        target_user: User,
        password: str,
        current_password: str | None,
        current_user: User,
    ) -> User:
        """
        Set the password of a user and return the updated user.

        :param target_user: The user to set the password of.
        :param password: The new password.
        :param current_password: The current password, which a user who has one needs to change
            it for itself.
        :param current_user: The user performing the action.
        :raises InvalidDataError: If the new password is too short, or the current password is
            missing or wrong.
        :raises RateLimited: If a wrong current password was given too many times.
        """
        if len(password) < 8:
            raise InvalidDataError("Password must be at least 8 characters")

        builtin_provider = self.login_providers.get("builtin")
        if not builtin_provider or not isinstance(builtin_provider, BuiltinLoginProvider):
            raise InvalidDataError("Built-in auth not available")

        is_own_password = target_user.user_id == current_user.user_id
        stored_user = await self.get_user(target_user.user_id)
        if is_own_password and stored_user and stored_user.has_password:
            if not current_password:
                raise InvalidDataError(
                    "The current password is required to change the password",
                    translation_key="current_password_required",
                )
            if not await builtin_provider.change_password(target_user, current_password, password):
                raise InvalidDataError(
                    "The current password is not correct",
                    translation_key="current_password_incorrect",
                )
        else:
            await builtin_provider.reset_password(target_user, password)

        if not is_own_password:
            self.logger.info(
                "Password reset for user %s by admin %s",
                target_user.username,
                current_user.username,
            )
        else:
            self.logger.info("Password changed for user %s", target_user.username)

        updated_user = await self.get_user(target_user.user_id)
        if not updated_user:
            raise InvalidDataError("Failed to refresh user after password update")
        self.webserver.update_active_user(updated_user)
        return updated_user

    async def _check_join_code_rate_limit(self, key: str) -> AuthFailure | None:
        """
        Check the join code exchange throttles that apply to the calling client.

        :param key: Rate limit key identifying the calling client.
        :return: The error result to return to the caller, or None if the attempt may proceed.
        """
        limiters = (
            ("client", self._join_code_rate_limiter, key),
            ("server", self._join_code_global_rate_limiter, JOIN_CODE_GLOBAL_RATE_LIMIT_KEY),
        )
        for scope, limiter, limiter_key in limiters:
            allowed, remaining_delay = await limiter.check_rate_limit(limiter_key)
            if allowed:
                continue
            # The attempted code is deliberately absent here: it has not been checked yet,
            # so it may well be a valid one. Each failure that filled the bucket already
            # logged its own (rejected, and therefore unusable) code.
            self.logger.warning(
                "Join code exchange throttled by the %s limit "
                "(client=%s, client_failures=%d, server_failures=%d). "
                "%d seconds remaining.",
                scope,
                key,
                self._join_code_rate_limiter.get_attempt_count(key),
                self._join_code_global_rate_limiter.get_attempt_count(
                    JOIN_CODE_GLOBAL_RATE_LIMIT_KEY
                ),
                remaining_delay,
            )
            return AuthFailure(
                f"Too many failed attempts. Please try again in {remaining_delay} seconds.",
                RateLimited.translation_key,
            )
        return None

    async def _exchange_join_code(self, code: str) -> tuple[str, User] | None:
        """
        Exchange a join code for a JWT access token.

        The token is created for the user associated with the join code.

        :param code: The short join code.
        :return: The JWT token and the user it signs in if the code is valid, None otherwise.
        """
        now = utc()

        cursor = await self.database.execute(
            """
            UPDATE join_codes
            SET use_count = use_count + 1,
                last_used_at = :now
            WHERE code = :code
            AND expires_at > :now
            AND (max_uses = 0 OR use_count < max_uses)
            RETURNING user_id, device_name
            """,
            {"now": now.isoformat(), "code": code.upper()},
        )
        row = await cursor.fetchone()
        await self.database.commit()

        if not row:
            self.logger.warning(
                "Join code exchange rejected (client=%s, code=%s)",
                get_current_client_id() or JOIN_CODE_ANONYMOUS_RATE_LIMIT_KEY,
                _mask_join_code(code),
            )
            return None

        user = await self.get_user(row["user_id"])
        if not user:
            self.logger.error("User not found for join code (user_id=%s)", row["user_id"])
            return None

        device_name = row["device_name"] or "Short Code Login"
        token = await self.create_token(
            user,
            device_name,
            is_long_lived=False,
        )

        self.logger.info(
            "Join code exchanged for token (user=%s)",
            user.username,
        )
        return token, user

    async def _cleanup_expired_join_codes(self) -> None:
        """Delete expired and exhausted join codes from the database."""
        now = utc()
        cursor = await self.database.execute(
            """
            DELETE FROM join_codes
            WHERE expires_at < :now
               OR (max_uses > 0 AND use_count >= max_uses)
            """,
            {"now": now.isoformat()},
        )
        await self.database.commit()
        count = int(cursor.rowcount)
        if count > 0:
            self.logger.debug("Cleaned up %d expired/exhausted join code(s)", count)

    async def _cleanup_expired_tokens(self) -> None:
        """Delete short-lived auth tokens that expired or outlived their absolute cap."""
        now = utc()
        # Both conditions mirror a deletion authenticate_with_token already performs when the
        # token is used: the sliding expiry, and the absolute cap, which a token renewed late
        # in its life outlives. Long-lived tokens are left to the user to revoke: they are few
        # and deliberately created, so they are not what grows this table.
        cursor = await self.database.execute(
            """
            DELETE FROM auth_tokens
            WHERE is_long_lived = 0
              AND (expires_at < :now OR created_at < :max_lifetime)
            """,
            {
                "now": now.isoformat(),
                "max_lifetime": (now - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION)).isoformat(),
            },
        )
        await self.database.commit()
        count = int(cursor.rowcount)
        if count > 0:
            self.logger.debug("Cleaned up %d expired auth token(s)", count)

    def _schedule_periodic_cleanup(self) -> None:
        """Schedule periodic cleanup of expired join codes and auth tokens."""
        self.mass.create_task(self._cleanup_expired_join_codes())
        self.mass.create_task(self._cleanup_expired_tokens())
        self.mass.call_later(86400, self._schedule_periodic_cleanup)

    async def _refresh_token_expiration(
        self, token_row: Mapping[str, Any], user: User, is_long_lived: bool
    ) -> dict[str, str] | None:
        """
        Build the on-use column updates for a token, enforcing the absolute lifetime cap.

        :param token_row: The auth_tokens row for the token being used.
        :param user: The user owning the token.
        :param is_long_lived: Whether the token is long-lived.
        :return: Column updates to apply (empty when the stored activity timestamp is
            still fresh, so callers can skip the write), or None if the token exceeded
            its max lifetime (in which case the token row is deleted).
        """
        now = utc()

        if not is_long_lived:
            created_at = datetime.fromisoformat(token_row["created_at"])
            if now > created_at + timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION):
                await self.database.delete("auth_tokens", {"token_id": token_row["token_id"]})
                return None

        # The HTTP API authenticates on every request, so persisting activity per use
        # would cost an UPDATE+commit (an fsync) per request. Skip the write while the
        # stored timestamp is fresh; last_used_at and the sliding expiration then lag
        # by at most this interval, which is negligible against the 30-day idle window.
        if last_used_at := token_row["last_used_at"]:
            if now - datetime.fromisoformat(last_used_at) < TOKEN_ACTIVITY_PERSIST_INTERVAL:
                return {}

        updates = {"last_used_at": now.isoformat()}
        if not is_long_lived and user.role != UserRole.GUEST:
            # Short-lived token: extend expiration on each use (sliding window)
            new_expires_at = now + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
            updates["expires_at"] = new_expires_at.isoformat()

        return updates

    async def _can_reuse_ha_integration_token(self, token: str, system_user: User) -> bool:
        """Check whether the stored HA integration token is valid and not yet due for rotation."""
        token_id = self.jwt_helper.get_token_id(token)
        if not token_id:
            return False
        token_row = await self.database.get_row("auth_tokens", {"token_id": token_id})
        if not token_row or token_row["user_id"] != system_user.user_id:
            return False
        now = utc()
        if token_row["expires_at"] and datetime.fromisoformat(token_row["expires_at"]) <= now:
            return False
        created_at = datetime.fromisoformat(token_row["created_at"])
        rotate_after = created_at + timedelta(
            days=TOKEN_ABSOLUTE_MAX_EXPIRATION - HA_TOKEN_ROTATION_MARGIN
        )
        return now < rotate_after

    def _notify_user_access_revoked(self, user: User) -> None:
        """Dispatch an access withdrawal to subscribers, isolating them from each other."""
        for callback in list(self._access_revoked_callbacks):
            self.mass.loop.call_soon(callback, user)

    def _get_calling_client(self) -> WebsocketClientHandler | None:
        """Return the websocket connection the current command came in on, if any."""
        client_id = get_current_client_id()
        return next((c for c in self.webserver.clients if c.client_id == client_id), None)

    def _get_calling_transport(self) -> AuthTransport:
        """Return how the client of the current command reaches the server."""
        client = self._get_calling_client()
        return client.auth_transport if client else AuthTransport.DIRECT

    async def _create_session(self, user: User, device_name: str | None) -> dict[str, Any]:
        """
        Create the access token of a user who signed in and return the answer for the client.

        :param user: The user.
        :param device_name: The name for the token, None for a default one.
        """
        token = await self.create_token(
            user, is_long_lived=False, name=device_name or f"WebSocket Session - {user.username}"
        )
        return {
            "success": True,
            "access_token": token,
            "user": {
                "user_id": user.user_id,
                "username": user.username,
                "display_name": user.display_name,
                "role": user.role,
                "has_password": user.has_password,
            },
        }

    async def _get_throttled_failure(
        self, limiter: LoginRateLimiter, key: str, action: str
    ) -> AuthFailure | None:
        """
        Return the failure for a client that has to wait after failed attempts, else None.

        :param limiter: The rate limiter that counts the failed attempts.
        :param key: The rate limit key of the client.
        :param action: What the client does, for the log.
        """
        allowed, remaining_delay = await limiter.check_rate_limit(key)
        if allowed:
            return None
        self.logger.warning(
            "%s throttled (client=%s). %d seconds remaining.", action, key, remaining_delay
        )
        return AuthFailure(
            f"Too many failed attempts. Please try again in {remaining_delay} seconds.",
            RateLimited.translation_key,
        )

    async def _complete_exchange(
        self, state: str, code: str, code_verifier: str
    ) -> tuple[User, LoginPurpose]:
        """
        Complete the sign-in of an exchange and return its user and what it was for.

        :param state: The state of the sign-in.
        :param code: The code the browser returned with to the client.
        :param code_verifier: The client's PKCE code verifier.
        :raises AuthenticationFailed: If the sign-in can not be completed.
        """
        # the browser of a remote app returns with the code of the identity provider, so its
        # sign-in is still pending; one that returned to the server has a one-time code
        identity: ExternalIdentity | None = None
        if pending := self.pending_logins.pop(state):
            if not AUTH_CODE_RE.fullmatch(code):
                raise AuthenticationFailed("Invalid authorization code")
            if pending.redirect_target != "app" or not pending.client_code_challenge:
                raise AuthenticationFailed("This sign-in can not be completed with auth/exchange")
            if not verify_pkce(code_verifier, pending.client_code_challenge):
                raise AuthenticationFailed("The code_verifier does not match the code_challenge")
            if pending.passkey_challenge_id:
                # the code is the answer of the passkey, which no auth provider has a part in
                user = await self.passkeys.finish_app_sign_in(pending.passkey_challenge_id, code)
                return user, pending.purpose
        elif verified := self.authorization_codes.redeem(code, state, code_verifier):
            pending = verified.pending
            if isinstance(verified.signed_in, str):
                return await self._get_verified_user(verified.signed_in), pending.purpose
            identity = verified.signed_in
        else:
            raise AuthenticationFailed(
                "This sign-in is invalid or has expired", translation_key="sign_in_expired"
            )
        current_user = get_current_user()
        if pending.purpose == "link" and (
            not current_user or current_user.user_id != pending.link_user_id
        ):
            raise AuthenticationFailed("This sign-in was started by another user")
        provider = self._get_auth_provider_by_instance_id(pending.provider_id)
        if not provider:
            raise AuthenticationFailed("The login provider of this sign-in is not available")
        if identity:
            user = await provider.resolve_user(identity, pending)
        else:
            user = await self._complete_redirect_sign_in(provider, pending, {"code": code})
        return user, pending.purpose

    async def _get_verified_user(self, user_id: str) -> User:
        """
        Return the user of a sign-in that was verified before, if it may still sign in.

        :param user_id: The ID of the user.
        :raises AuthenticationFailed: If the user is gone or disabled by now.
        """
        user = await self.get_user(user_id, include_disabled=True)
        if not user:
            raise AuthenticationFailed("The user of this sign-in does not exist")
        if not user.enabled:
            raise user_disabled_error()
        return user

    async def _verify_passkey(
        self, challenge_id: str, credential: dict[str, Any], state: str | None = None
    ) -> User | AuthFailure:
        """
        Return the user whose passkey answered a challenge, or why it is refused.

        :param challenge_id: The challenge_id of auth/passkey/login/options.
        :param credential: The credential the browser returned (AuthenticationResponseJSON).
        :param state: The state of the pending sign-in to count failed tries for, None to count
            them for the calling client.
        """
        if state:
            # hashed, as the log names the key of a throttled try
            rate_limit_key = f"page:{hashlib.sha256(state.encode()).hexdigest()[:16]}"
            key_is_exclusive = True
        else:
            rate_limit_key, key_is_exclusive = _client_rate_limit_key()
        if throttled := await self._get_throttled_failure(
            self._passkey_rate_limiter, rate_limit_key, "Sign-in with a passkey"
        ):
            return throttled
        try:
            user = await self.passkeys.finish_sign_in(challenge_id, credential)
        except AuthenticationFailed as err:
            await self._passkey_rate_limiter.record_failed_attempt(rate_limit_key)
            return AuthFailure(str(err), err.translation_key)
        if key_is_exclusive:
            await self._passkey_rate_limiter.clear_attempts(rate_limit_key)
        return user


def _get_completed_sign_in(pending: PendingLogin, provider_id: str, user: User) -> AuthResult:
    """
    Return the result of a redirect sign-in that signs a user in without a one-time code.

    :param pending: The sign-in.
    :param provider_id: The id clients start the sign-in with.
    :param user: The user who signed in.
    """
    return AuthResult(
        success=True, user=user, return_url=pending.return_url, provider_id=provider_id
    )


def _get_failed_sign_in(
    pending: PendingLogin, error: str, translation_key: str | None = None
) -> AuthResult:
    """
    Return the failure of a redirect sign-in, with where its client returns to.

    :param pending: The sign-in that failed.
    :param error: The reason in English.
    :param translation_key: The translation key of the reason, if any.
    """
    return AuthResult(
        success=False,
        error=error,
        translation_key=translation_key,
        return_url=pending.return_url,
        uses_one_time_code=pending.uses_one_time_code,
        from_sign_in_page=pending.from_sign_in_page,
        purpose=pending.purpose,
    )


def _client_rate_limit_key() -> tuple[str, bool]:
    """
    Work out which bucket the calling client's failed attempts belong to.

    :return: The rate limit key, and whether that key identifies a single caller
        exclusively (a shared key must never be cleared on a successful exchange).
    """
    if client_id := get_current_client_id():
        return client_id, True
    if peer_address := get_current_peer_address():
        return f"peer:{peer_address}", False
    return JOIN_CODE_ANONYMOUS_RATE_LIMIT_KEY, False


def _mask_join_code(code: str) -> str:
    """
    Mask a join code so support logs can correlate attempts without exposing a usable code.

    :param code: The join code as supplied by the client.
    :return: The code with everything past its prefix replaced by asterisks.
    """
    normalized = code.upper()
    return normalized[:4] + "*" * max(len(normalized) - 4, 0)


def _refuse_system_user(username: str) -> None:
    """
    Refuse a change to the Home Assistant system user.

    The Home Assistant integration signs in with this account, so it can not be deleted,
    disabled, renamed or given another role or password.

    :param username: The username of the account to change.
    :raises InvalidDataError: If the username is that of the Home Assistant system user.
    """
    if username == HOMEASSISTANT_SYSTEM_USER:
        raise InvalidDataError(
            "The Home Assistant system account can not be deleted, disabled, renamed "
            "or given another role or password.",
            translation_key="system_user_protected",
        )


def _ensure_role_signs_in_by_email(role: str) -> None:
    """
    Raise when a user with the given role is never found by its email address at a sign-in.

    :param role: The id of the role.
    :raises InvalidDataError: If an email address does not sign in a user with the role.
    """
    if role == UserRole.ADMIN or role in IDENTITY_FREE_ROLES:
        raise InvalidDataError(
            "A user with this role needs a password or a linked sign-in",
            translation_key="role_requires_password",
        )


def _user_from_row(row: Mapping[str, Any]) -> User:
    """
    Build a user from its row.

    :param row: A row of USER_ROWS_QUERY.
    """
    return User(
        user_id=row["user_id"],
        username=row["username"],
        role=row["role"],
        enabled=bool(row["enabled"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        display_name=row["display_name"],
        avatar_url=row["avatar_url"],
        preferences=json_loads(row["preferences"]),
        player_filter=json_loads(row["player_filter"]),
        email=row["email"],
        has_password=bool(row["has_password"]),
    )


def _normalize_email(email: str) -> str | None:
    """
    Return an email address in its stored form, or None when it is blank.

    :param email: The email address as given.
    """
    return email.strip().lower() or None
