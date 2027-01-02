"""Tests for webserver authentication and user management."""

import asyncio
import hashlib
import logging
import pathlib
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import partial
from sqlite3 import IntegrityError, OperationalError
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import SuccessResultMessage
from music_assistant_models.auth import AuthProviderType, Scope, User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import EventType, ProviderSharing
from music_assistant_models.errors import (
    AuthenticationFailed,
    InsufficientPermissions,
    InvalidDataError,
    RateLimited,
    SetupFailedError,
    UserNotFoundError,
)
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import (
    CONF_PROVIDERS,
    DB_TABLE_BOOKMARKS,
    DB_TABLE_LISTENING_SESSIONS,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
    HOMEASSISTANT_SYSTEM_USER,
)
from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.translations import TranslationController
from music_assistant.controllers.webserver import controller as webserver_controller
from music_assistant.controllers.webserver import websocket_client
from music_assistant.controllers.webserver.auth import (
    DB_SCHEMA_VERSION,
    JOIN_CODE_GLOBAL_FAILURE_CEILING,
    JOIN_CODE_GLOBAL_RATE_LIMIT_KEY,
    JOIN_CODE_LENGTH,
    TOKEN_ABSOLUTE_MAX_EXPIRATION,
    TOKEN_ACTIVITY_PERSIST_INTERVAL,
    TOKEN_GUEST_EXPIRATION,
    TOKEN_LIST_LIMIT,
    TOKEN_LONG_LIVED_EXPIRATION,
    TOKEN_SHORT_LIVED_EXPIRATION,
    AuthenticationManager,
    _mask_join_code,
)
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    ImpersonatedUser,
    get_current_user,
    has_scope,
    resolve_command_impersonation,
    set_current_client_id,
    set_current_peer_address,
    set_current_token,
    set_current_user,
    set_impersonated_user,
)
from music_assistant.controllers.webserver.helpers.auth_providers import (
    CREDENTIAL_MAX_LENGTH,
    DEFAULT_DELAY_TIERS,
    PRUNE_THRESHOLD,
    AuthFailure,
    AuthResult,
    BuiltinLoginProvider,
    LoginRateLimiter,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    AuthTransport,
    ExternalIdentity,
    LoginFlowError,
    PendingLogin,
)
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.mass import MusicAssistant
from music_assistant.models.auth_provider import AuthProvider, ProvisioningSettings
from tests.common import set_music_source_access

# the port of every stub websocket connection, so that one from the address the stub gateway
# dials from is the gateway's own connection
CLIENT_PORT = 54321
# the base URL and External URL of the callback tests
LAN_URL = "http://192.168.1.10:8095"
PUBLIC_URL = "https://ma.example.com"
# a client's PKCE pair, and the arguments of a valid sign-in for the remote app
CLIENT_VERIFIER = "client-verifier-" + "v" * 40
CLIENT_CHALLENGE = pkce_challenge(CLIENT_VERIFIER)
APP_SIGN_IN_ARGS = {
    "code_challenge": CLIENT_CHALLENGE,
    "code_challenge_method": "S256",
    "redirect_target": "app",
}


@pytest.fixture
async def mass_minimal(tmp_path: pathlib.Path) -> AsyncGenerator[MusicAssistant]:
    """
    Create a minimal Music Assistant instance for auth testing without starting the webserver.

    :param tmp_path: Temporary directory for test data.
    """
    storage_path = tmp_path / "data"
    cache_path = tmp_path / "cache"
    storage_path.mkdir(parents=True)
    cache_path.mkdir(parents=True)

    # Suppress aiosqlite debug logging
    logging.getLogger("aiosqlite").level = logging.INFO

    mass_instance = MusicAssistant(str(storage_path), str(cache_path))

    # Initialize the minimum required for auth testing
    mass_instance.loop = asyncio.get_running_loop()
    # fixture runs on the event loop thread, like MusicAssistant.start()
    mass_instance.loop_thread_id = threading.get_ident()

    # Create config controller
    mass_instance.config = ConfigController(mass_instance)
    await mass_instance.config.setup()

    # Create webserver controller (but don't start the actual server)
    webserver = WebserverController(mass_instance)
    mass_instance.webserver = webserver

    # Get webserver config and manually set it (avoids starting the server)
    webserver_config = await mass_instance.config.get_core_config("webserver")
    webserver.config = webserver_config

    # Setup auth manager only (not the full webserver with routes/sockets)
    await webserver.auth.setup()

    try:
        yield mass_instance
    finally:
        # Cleanup
        await webserver.auth.close()
        await mass_instance.config.close()


@pytest.fixture
async def auth_manager(mass_minimal: MusicAssistant) -> AuthenticationManager:
    """
    Get authentication manager from mass instance.

    :param mass_minimal: Minimal MusicAssistant instance.
    """
    # deleting a user releases its playlists and drops its favorites through the music
    # controller, which the minimal server does not run
    mass_minimal.music = MagicMock()
    music_database = MagicMock()
    music_database.delete = AsyncMock()
    mass_minimal.music.database = music_database
    mass_minimal.music.playlists.release_user_playlists = AsyncMock()
    mass_minimal.music.favorites = AsyncMock()
    return mass_minimal.webserver.auth


async def test_auth_manager_initialization(auth_manager: AuthenticationManager) -> None:
    """
    Test that the authentication manager initializes correctly.

    :param auth_manager: AuthenticationManager instance.
    """
    assert auth_manager is not None
    assert auth_manager.database is not None
    assert "builtin" in auth_manager.login_providers
    assert isinstance(auth_manager.login_providers["builtin"], BuiltinLoginProvider)


async def test_has_users_initially_empty(auth_manager: AuthenticationManager) -> None:
    """
    Test that has_users returns False when no users exist.

    :param auth_manager: AuthenticationManager instance.
    """
    has_users = auth_manager.has_users
    assert has_users is False


async def test_setup_database_stops_when_the_schema_version_can_not_be_read(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a failing read of the stored schema version stops the setup and keeps the users.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="keepme")

    with (
        patch.object(
            auth_manager.database,
            "get_row",
            AsyncMock(side_effect=OperationalError("database is locked")),
        ),
        pytest.raises(SetupFailedError, match="database is locked"),
    ):
        await auth_manager._setup_database()

    assert await auth_manager.get_user(user.user_id) is not None


@pytest.mark.parametrize("stored_version", ["not-a-number", None])
async def test_setup_database_stops_on_an_invalid_schema_version(
    auth_manager: AuthenticationManager, stored_version: str | None
) -> None:
    """
    Test that a stored schema version that is not a number stops the setup and changes nothing.

    :param auth_manager: AuthenticationManager instance.
    :param stored_version: The invalid value stored as schema version.
    """
    user = await auth_manager.create_user(username="keepme")
    await _store_auth_schema_version(auth_manager, stored_version)

    with pytest.raises(SetupFailedError, match="schema version"):
        await auth_manager._setup_database()

    assert await auth_manager.get_user(user.user_id) is not None
    row = await auth_manager.database.get_row("settings", {"key": "schema_version"})
    assert row is not None
    assert row["value"] == stored_version


@pytest.mark.parametrize("stored_version", [*range(2, DB_SCHEMA_VERSION + 1), "missing"])
async def test_setup_database_keeps_the_users_of_a_valid_schema_version(
    auth_manager: AuthenticationManager, stored_version: int | str
) -> None:
    """
    Test that the setup migrates from every valid stored schema version and keeps the users.

    :param auth_manager: AuthenticationManager instance.
    :param stored_version: The stored schema version, or "missing" when none is stored.
    """
    user = await auth_manager.create_user(username="keepme")
    if stored_version == "missing":
        await auth_manager.database.delete("settings", {"key": "schema_version"})
        await auth_manager.database.commit()
    else:
        await _store_auth_schema_version(auth_manager, str(stored_version))

    await auth_manager._setup_database()

    assert await auth_manager.get_user(user.user_id) is not None
    row = await auth_manager.database.get_row("settings", {"key": "schema_version"})
    assert row is not None
    assert row["value"] == str(DB_SCHEMA_VERSION)


async def test_create_user(auth_manager: AuthenticationManager) -> None:
    """
    Test creating a new user.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="testuser",
        role=UserRole.USER,
        display_name="Test User",
    )

    assert user is not None
    assert user.username == "testuser"
    assert user.role == UserRole.USER
    assert user.display_name == "Test User"
    assert user.enabled is True
    assert user.user_id is not None

    # Verify user exists in database
    has_users = auth_manager.has_users
    assert has_users is True


async def test_get_user(auth_manager: AuthenticationManager) -> None:
    """
    Test retrieving a user by ID.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create a user first
    created_user = await auth_manager.create_user(username="getuser", role=UserRole.USER)

    # Set current user for authorization (get_user requires admin role)
    admin_user = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    set_current_user(admin_user)

    # Retrieve the user
    retrieved_user = await auth_manager.get_user(created_user.user_id)

    assert retrieved_user is not None
    assert retrieved_user.user_id == created_user.user_id
    assert retrieved_user.username == created_user.username


async def test_create_user_with_builtin_provider(auth_manager: AuthenticationManager) -> None:
    """
    Test creating a user with built-in authentication.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert builtin_provider is not None
    assert isinstance(builtin_provider, BuiltinLoginProvider)

    user = await builtin_provider.create_user_with_password(
        username="testuser2",
        password="testpassword123",
        role=UserRole.USER,
    )

    assert user is not None
    assert user.username == "testuser2"


async def test_authenticate_with_password(auth_manager: AuthenticationManager) -> None:
    """
    Test authenticating with username and password.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert builtin_provider is not None
    assert isinstance(builtin_provider, BuiltinLoginProvider)

    # Create user with password
    await builtin_provider.create_user_with_password(
        username="authtest",
        password="secure_password_123",
        role=UserRole.USER,
    )

    # Test successful authentication
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "authtest", "password": "secure_password_123"},
    )

    assert result.success is True
    assert result.user is not None
    assert result.user.username == "authtest"
    # Note: Built-in provider doesn't auto-generate access token on login,
    # that's done by the web login flow. We just verify authentication succeeds.

    # Test failed authentication with wrong password
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "authtest", "password": "wrong_password"},
    )

    assert result.success is False
    assert result.user is None
    assert result.error is not None


async def test_authenticate_with_unknown_username_still_hashes_the_password(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that a login with an unknown username costs a password hash like a known one.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert isinstance(builtin_provider, BuiltinLoginProvider)
    hash_password = AsyncMock(wraps=builtin_provider._hash_password)
    monkeypatch.setattr(builtin_provider, "_hash_password", hash_password)

    result = await auth_manager.authenticate_with_credentials(
        "builtin", {"username": "nosuchuser", "password": "some_password"}
    )

    assert result == AuthResult(
        success=False,
        error="Invalid username or password",
        translation_key="login_failed",
    )
    hash_password.assert_awaited_once()


async def test_password_sign_in_attempts_started_together_share_one_limit(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that every password sign-in counts from the moment it starts.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    builtin_provider = _builtin(auth_manager)
    await builtin_provider.create_user_with_password("alice", "secure_password_123")
    hash_password = AsyncMock(wraps=builtin_provider._hash_password)
    monkeypatch.setattr(builtin_provider, "_hash_password", hash_password)

    results = await asyncio.gather(
        *(
            builtin_provider.authenticate({"username": "alice", "password": f"wrong_{index}"})
            for index in range(20)
        ),
        builtin_provider.authenticate({"username": "alice", "password": "secure_password_123"}),
    )

    allowed_attempts = DEFAULT_DELAY_TIERS[0][0]
    evaluated = hash_password.await_count
    assert evaluated == allowed_attempts, (
        f"{evaluated} attempts evaluated, {allowed_attempts} allowed"
    )
    assert [result.translation_key for result in results] == (
        ["login_failed"] * allowed_attempts + ["rate_limited"] * (21 - allowed_attempts)
    )


async def test_password_sign_in_after_the_delay_clears_the_count(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the right password signs in once the delay is over and clears the count.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = _builtin(auth_manager)
    await builtin_provider.create_user_with_password("alice", "secure_password_123")
    right = {"username": "alice", "password": "secure_password_123"}
    allowed_attempts, delay = DEFAULT_DELAY_TIERS[0]

    for _ in range(allowed_attempts):
        result = await builtin_provider.authenticate({"username": "alice", "password": "wrong"})
        assert result.translation_key == "login_failed"
    assert (await builtin_provider.authenticate(right)).translation_key == "rate_limited"
    assert builtin_provider._rate_limiter.get_attempt_count("alice") == allowed_attempts

    later = utc() + timedelta(seconds=delay)
    with patch(
        "music_assistant.controllers.webserver.helpers.auth_providers.utc", return_value=later
    ):
        assert (await builtin_provider.authenticate(right)).success is True
        assert builtin_provider._rate_limiter.get_attempt_count("alice") == 0


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("u" * (CREDENTIAL_MAX_LENGTH + 1), "some_password"),
        ("alice", "p" * (CREDENTIAL_MAX_LENGTH + 1)),
    ],
    ids=["username", "password"],
)
async def test_password_sign_in_refuses_a_too_long_value(
    auth_manager: AuthenticationManager,
    caplog: pytest.LogCaptureFixture,
    username: str,
    password: str,
) -> None:
    """
    Test that a too long username or password is answered as a wrong one, and not kept or logged.

    :param auth_manager: AuthenticationManager instance.
    :param caplog: Pytest log capture fixture.
    :param username: The username to sign in with.
    :param password: The password to sign in with.
    """
    builtin_provider = _builtin(auth_manager)
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    for _ in range(DEFAULT_DELAY_TIERS[0][0] + 1):
        result = await builtin_provider.authenticate({"username": username, "password": password})
        assert result == AuthResult(
            success=False, error="Invalid username or password", translation_key="login_failed"
        )

    assert builtin_provider._rate_limiter._failed_attempts == {}
    assert username not in caplog.text
    assert password not in caplog.text


async def test_password_hashing_runs_at_most_two_at_a_time(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that a third password hash waits until one of two running hashes is done.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert isinstance(builtin_provider, BuiltinLoginProvider)
    release = threading.Event()
    started = threading.Semaphore(0)
    running = 0
    peak = 0
    lock = threading.Lock()

    def blocking_hash(*_args: Any) -> bytes:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        started.release()
        release.wait(5)
        with lock:
            running -= 1
        return b"hash"

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", blocking_hash)
    tasks = [
        asyncio.create_task(builtin_provider._hash_password("password", f"user{idx}"))
        for idx in range(3)
    ]
    for _ in range(2):
        assert await asyncio.to_thread(started.acquire, True, 5)
    # the third hash must not start while the first two still run, also when the caller of
    # a running hash is cancelled
    assert not await asyncio.to_thread(started.acquire, True, 0.2)
    tasks[0].cancel()
    assert not await asyncio.to_thread(started.acquire, True, 0.2)
    assert peak == 2

    release.set()
    await asyncio.gather(*tasks[1:])
    assert peak == 2


async def test_authenticate_with_password_refuses_a_disabled_user(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a disabled user is told so only after giving the right password.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert isinstance(builtin_provider, BuiltinLoginProvider)
    admin = await auth_manager.create_user(username="disabledloginadmin", role=UserRole.ADMIN)
    user = await builtin_provider.create_user_with_password(
        username="disabledlogin", password="secure_password_123"
    )
    set_current_user(admin)
    await auth_manager.disable_user(user.user_id)

    result = await auth_manager.authenticate_with_credentials(
        "builtin", {"username": "disabledlogin", "password": "secure_password_123"}
    )
    assert result == AuthResult(
        success=False, error="User account is disabled", translation_key="user_account_disabled"
    )

    result = await auth_manager.authenticate_with_credentials(
        "builtin", {"username": "disabledlogin", "password": "wrong_password"}
    )
    assert result == AuthResult(
        success=False,
        error="Invalid username or password",
        translation_key="login_failed",
    )


async def test_create_token(auth_manager: AuthenticationManager) -> None:
    """
    Test creating access tokens.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="tokenuser", role=UserRole.USER)

    # Create short-lived token
    short_token = await auth_manager.create_token(user, "Test Device", is_long_lived=False)
    assert short_token is not None
    assert len(short_token) > 0

    # Create long-lived token
    long_token = await auth_manager.create_token(user, "API Key", is_long_lived=True)
    assert long_token is not None
    assert len(long_token) > 0
    assert long_token != short_token


async def test_authenticate_with_token(auth_manager: AuthenticationManager) -> None:
    """
    Test authenticating with an access token.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="tokenauth", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Test Token", is_long_lived=False)

    # Authenticate with token
    authenticated_user = await auth_manager.authenticate_with_token(token)

    assert authenticated_user is not None
    assert authenticated_user.user_id == user.user_id
    assert authenticated_user.username == user.username


async def test_token_expiration(auth_manager: AuthenticationManager) -> None:
    """
    Test that expired tokens are rejected.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="expireuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Expire Test", is_long_lived=False)

    # Hash the token to look it up
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None

    # Manually expire the token by setting expires_at in the past
    past_time = utc() - timedelta(days=1)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_row["token_id"]},
        {"expires_at": past_time.isoformat()},
    )

    # Try to authenticate with expired token
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is None


async def test_update_user_profile(auth_manager: AuthenticationManager) -> None:
    """
    Test updating user profile information.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="updateuser",
        role=UserRole.USER,
        display_name="Original Name",
    )

    # Update user profile
    updated_user = await auth_manager.update_user(
        user,
        display_name="New Name",
        avatar_url="https://example.com/avatar.jpg",
    )

    assert updated_user is not None
    assert updated_user.display_name == "New Name"
    assert updated_user.avatar_url == "https://example.com/avatar.jpg"
    assert updated_user.username == user.username


async def test_update_user_profile_notifies_preference_listeners(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that subscribers receive the old and new values until they unsubscribe.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="prefsuser",
        role=UserRole.USER,
        preferences={"visualizer_preset": "one"},
    )
    set_current_user(user)
    listener = MagicMock()
    unsubscribe = auth_manager.subscribe_user_preferences_changed(listener)

    await auth_manager.update_user_profile(preferences={"visualizer_preset": "two"})
    await auth_manager.update_user_preferences(user, {"visualizer_preset": "two"})
    unsubscribe()
    await auth_manager.update_user_preferences(user, {})

    listener.assert_called_once_with(
        user.user_id, {"visualizer_preset": "one"}, {"visualizer_preset": "two"}
    )


async def test_update_user_profile_diffs_against_stored_preferences(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a stale context user does not hide a revert to the login-time value.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="revertuser",
        role=UserRole.USER,
        preferences={"visualizer_preset": "one"},
    )
    set_current_user(user)
    listener = MagicMock()
    auth_manager.subscribe_user_preferences_changed(listener)

    await auth_manager.update_user_profile(preferences={"visualizer_preset": "two"})
    await auth_manager.update_user_profile(preferences={"visualizer_preset": "one"})

    assert listener.call_args_list[-1].args == (
        user.user_id,
        {"visualizer_preset": "two"},
        {"visualizer_preset": "one"},
    )


async def test_update_user_profile_skips_listeners_without_preferences(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a profile update touching no preferences signals nothing.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="nameonlyuser", role=UserRole.USER)
    set_current_user(user)
    listener = MagicMock()
    auth_manager.subscribe_user_preferences_changed(listener)

    await auth_manager.update_user_profile(display_name="New Name")

    listener.assert_not_called()


async def test_change_password(auth_manager: AuthenticationManager) -> None:
    """
    Test changing user password.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert builtin_provider is not None
    assert isinstance(builtin_provider, BuiltinLoginProvider)

    # Create user with password
    user = await builtin_provider.create_user_with_password(
        username="pwdchange",
        password="old_password_123",
        role=UserRole.USER,
    )

    # Change password
    success = await builtin_provider.change_password(
        user,
        "old_password_123",
        "new_password_456",
    )
    assert success is True

    # Verify old password no longer works
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "pwdchange", "password": "old_password_123"},
    )
    assert result.success is False

    # Verify new password works
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "pwdchange", "password": "new_password_456"},
    )
    assert result.success is True


def _builtin(auth_manager: AuthenticationManager) -> BuiltinLoginProvider:
    """
    Return the username and password login provider.

    :param auth_manager: AuthenticationManager instance.
    """
    provider = auth_manager.login_providers["builtin"]
    assert isinstance(provider, BuiltinLoginProvider)
    return provider


async def _can_log_in(auth_manager: AuthenticationManager, username: str, password: str) -> bool:
    """
    Return whether a username and password sign in.

    :param auth_manager: AuthenticationManager instance.
    :param username: The username.
    :param password: The password.
    """
    result = await auth_manager.authenticate_with_credentials(
        "builtin", {"username": username, "password": password}
    )
    return result.success


@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
async def test_a_user_changes_its_password_with_the_current_one(
    auth_manager: AuthenticationManager, role: UserRole
) -> None:
    """
    Users, administrators included, only change their own password with the current one.

    :param role: The role of the user.
    """
    user = await auth_manager.create_user_with_api("person", "password123", role=role)
    set_current_user(user)

    for current_password, key in (
        (None, "current_password_required"),
        ("", "current_password_required"),
        ("wrong-password", "current_password_incorrect"),
    ):
        for user_id in (None, user.user_id):
            with pytest.raises(InvalidDataError) as excinfo:
                await auth_manager.update_user_profile(
                    user_id=user_id,
                    display_name="Changed",
                    password="password456",
                    current_password=current_password,
                )
            assert excinfo.value.translation_key == key
        # the failures count per user, start over for the next case
        await _builtin(auth_manager)._password_change_rate_limiter.clear_attempts(user.user_id)
    stored = await auth_manager.get_user(user.user_id)
    assert stored is not None
    assert stored.display_name is None
    assert await _can_log_in(auth_manager, "person", "password123")

    updated = await auth_manager.update_user_profile(
        password="password456", current_password="password123"
    )

    assert updated.has_password
    assert await _can_log_in(auth_manager, "person", "password456")
    assert not await _can_log_in(auth_manager, "person", "password123")


async def test_a_refused_player_filter_leaves_the_password_as_it_was(
    auth_manager: AuthenticationManager,
) -> None:
    """A user that may not set a player filter changes nothing by sending one."""
    set_current_user(await auth_manager.create_user_with_api("person", "password123"))

    with pytest.raises(InsufficientPermissions, match="player filters"):
        await auth_manager.update_user_profile(
            password="password456", current_password="password123", player_filter=["kitchen"]
        )

    assert await _can_log_in(auth_manager, "person", "password123")


async def test_a_wrong_current_password_leaves_the_role_as_it_was(
    auth_manager: AuthenticationManager,
) -> None:
    """An administrator keeps its role and password when its current password is wrong."""
    await auth_manager.create_user_with_api("other_admin", "password123", role=UserRole.ADMIN)
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            role=UserRole.USER, password="password456", current_password="wrong-password"
        )

    assert excinfo.value.translation_key == "current_password_incorrect"
    stored = await auth_manager.get_user(admin.user_id)
    assert stored is not None
    assert stored.role == UserRole.ADMIN
    assert await _can_log_in(auth_manager, "admin", "password123")


async def test_an_unknown_role_leaves_the_password_as_it_was(
    auth_manager: AuthenticationManager,
) -> None:
    """A role that does not exist is refused before the password is set."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("person", "password123")
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            user_id=user.user_id, role="unknown", password="password456"
        )

    assert excinfo.value.translation_key == "role_not_found"
    assert await _can_log_in(auth_manager, "person", "password123")


async def test_a_role_a_source_owner_can_not_get_leaves_the_password_as_it_was(
    auth_manager: AuthenticationManager,
) -> None:
    """A role that can not own the music sources of the user is refused before the password is set."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    owner = await auth_manager.create_user_with_api("person", "password123")
    set_music_source_access(
        auth_manager.mass, {"spotify--owned": ProviderAccess(owner=owner.user_id)}
    )
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            user_id=owner.user_id, role=UserRole.GUEST, password="password456"
        )

    assert excinfo.value.translation_key == "role_can_not_own_music_sources"
    assert await _can_log_in(auth_manager, "person", "password123")


async def test_an_update_with_the_role_a_source_owner_has_is_not_refused(
    auth_manager: AuthenticationManager,
) -> None:
    """A source owner whose role can not own a source any more can still be updated."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    owner = await auth_manager.create_user_with_api("person", "password123")
    set_music_source_access(
        auth_manager.mass, {"spotify--owned": ProviderAccess(owner=owner.user_id)}
    )
    await auth_manager.database.update(
        "users", {"user_id": owner.user_id}, {"role": UserRole.GUEST.value}
    )
    set_current_user(admin)

    updated = await auth_manager.update_user_profile(
        user_id=owner.user_id, role=UserRole.GUEST, display_name="Person"
    )

    assert (updated.role, updated.display_name) == (UserRole.GUEST, "Person")


async def test_the_last_administrator_keeps_its_password_when_its_new_role_is_refused(
    auth_manager: AuthenticationManager,
) -> None:
    """The only administrator is refused another role before its password is set."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            role=UserRole.USER, password="password456", current_password="password123"
        )

    assert excinfo.value.translation_key == "last_admin"
    assert await _can_log_in(auth_manager, "admin", "password123")


async def test_guessing_the_current_password_is_throttled(
    auth_manager: AuthenticationManager,
) -> None:
    """Wrong current passwords are throttled, also at once and after a change of username."""
    user = await auth_manager.create_user_with_api("person", "password123")
    set_current_user(user)

    results = await asyncio.gather(
        *(
            auth_manager.update_user_profile(
                password="password456", current_password=f"wrong-password-{number}"
            )
            for number in range(5)
        ),
        return_exceptions=True,
    )
    assert [type(result) for result in results] == [InvalidDataError] * 3 + [RateLimited] * 2

    set_current_user(await auth_manager.update_user_profile(username="renamed"))
    with pytest.raises(RateLimited):
        await auth_manager.update_user_profile(
            password="password456", current_password="password123"
        )
    assert await _can_log_in(auth_manager, "renamed", "password123")


async def test_a_user_without_a_password_sets_one(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """The first password needs no current one, and reaches the live session of the user."""
    user = await auth_manager.create_user(username="person")
    session = await _create_ws_client(mass_minimal, user.user_id)
    set_current_user(session.authenticated_user)
    assert not (await auth_manager.get_current_user_info()).has_password

    updated = await auth_manager.update_user_profile(password="password123")

    assert updated.has_password
    assert (await auth_manager.get_current_user_info()).has_password
    assert await _can_log_in(auth_manager, "person", "password123")
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(password="password456")
    assert excinfo.value.translation_key == "current_password_required"


async def test_unlinking_the_password_reaches_the_live_session(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """A signed-in user has no password anymore once an administrator unlinked it."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("person", "password123")
    session = await _create_ws_client(mass_minimal, user.user_id)
    set_current_user(session.authenticated_user)
    assert (await auth_manager.get_current_user_info()).has_password

    set_current_user(admin)
    await auth_manager.unlink_provider(user.user_id, AuthProviderType.BUILTIN.value)

    set_current_user(session.authenticated_user)
    assert not (await auth_manager.get_current_user_info()).has_password
    assert not await _can_log_in(auth_manager, "person", "password123")


async def test_users_can_not_unlink_the_password_of_their_own_account(
    auth_manager: AuthenticationManager,
) -> None:
    """The own password stays, so a new one still takes the current one."""
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.unlink_provider(admin.user_id, AuthProviderType.BUILTIN.value)

    assert excinfo.value.translation_key == "own_sign_in_unlink_refused"
    assert await _can_log_in(auth_manager, "admin", "password123")
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(password="password456")
    assert excinfo.value.translation_key == "current_password_required"


@pytest.mark.parametrize("password", ["password123", None])
async def test_an_admin_sets_the_password_of_another_user_without_the_current_one(
    auth_manager: AuthenticationManager, password: str | None
) -> None:
    """
    A reset needs no current password, whether or not the user has a password.

    :param password: The password the user has before the reset, if any.
    """
    admin = await auth_manager.create_user_with_api("admin", "password123", role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("person", password, email="person@example.com")
    set_current_user(admin)

    updated = await auth_manager.update_user_profile(user_id=user.user_id, password="password456")

    assert updated.has_password
    assert await _can_log_in(auth_manager, "person", "password456")


async def test_revoke_token(auth_manager: AuthenticationManager) -> None:
    """
    Test revoking an access token.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="revokeuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Revoke Test", is_long_lived=False)

    # Set current user context for authorization
    set_current_user(user)

    # Get token_id
    token_id = await auth_manager.get_token_id_from_token(token)
    assert token_id is not None

    # Token should work before revocation
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None

    # Revoke the token
    await auth_manager.revoke_token(token_id)

    # Token should not work after revocation
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is None


async def test_list_users(auth_manager: AuthenticationManager) -> None:
    """
    Test listing all users (requires the users.read scope).

    :param auth_manager: AuthenticationManager instance.
    """
    # Create admin user and set as current
    admin = await auth_manager.create_user(username="listadmin", role=UserRole.ADMIN)
    set_current_user(admin)

    # Create some test users
    await auth_manager.create_user(username="user1", role=UserRole.USER)
    await auth_manager.create_user(username="user2", role=UserRole.USER)
    system_user = await auth_manager.get_homeassistant_system_user()

    # List all users
    users = await auth_manager.list_users()

    usernames = [u.username for u in users]
    assert "listadmin" in usernames
    assert "user1" in usernames
    assert "user2" in usernames
    # the Home Assistant system user is listed with its service role
    listed_system_user = next(u for u in users if u.user_id == system_user.user_id)
    assert listed_system_user.role == UserRole.SERVICE


async def test_disable_enable_user(auth_manager: AuthenticationManager) -> None:
    """
    Test disabling and enabling user accounts.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create admin and regular user
    admin = await auth_manager.create_user(username="disableadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="disableuser", role=UserRole.USER)

    # Set admin as current user
    set_current_user(admin)

    # Disable the user
    await auth_manager.disable_user(user.user_id)

    # Verify user is disabled
    disabled_user = await auth_manager.get_user(user.user_id)
    assert disabled_user is None  # get_user filters out disabled users

    # Enable the user
    await auth_manager.enable_user(user.user_id)

    # Verify user is enabled
    enabled_user = await auth_manager.get_user(user.user_id)
    assert enabled_user is not None


async def test_unknown_provider_type_is_never_linked(auth_manager: AuthenticationManager) -> None:
    """
    Test that the UNKNOWN provider type can not be linked and never resolves a user.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="unknownlink", role=UserRole.USER)
    with pytest.raises(InvalidDataError):
        await auth_manager.link_user_to_provider(user, AuthProviderType.UNKNOWN, "someone")
    assert await auth_manager.get_user_by_provider_link(AuthProviderType.UNKNOWN, "someone") is None


async def test_user_lookups_include_a_disabled_user_only_on_request(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the user lookups only return a disabled user when asked to include it.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="lookupadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="lookupuser", role=UserRole.USER)
    await auth_manager.link_user_to_provider(user, AuthProviderType.HOME_ASSISTANT, "ha_lookup")
    set_current_user(admin)
    await auth_manager.disable_user(user.user_id)

    assert await auth_manager.get_user(user.user_id) is None
    assert await auth_manager.get_user_by_username("lookupuser") is None
    assert (
        await auth_manager.get_user_by_provider_link(AuthProviderType.HOME_ASSISTANT, "ha_lookup")
        is None
    )
    for found in (
        await auth_manager.get_user(user.user_id, include_disabled=True),
        await auth_manager.get_user_by_username("LookupUser", include_disabled=True),
        await auth_manager.get_user_by_provider_link(
            AuthProviderType.HOME_ASSISTANT, "ha_lookup", include_disabled=True
        ),
    ):
        assert found is not None
        assert found.user_id == user.user_id
        assert not found.enabled


async def test_cannot_disable_own_account(auth_manager: AuthenticationManager) -> None:
    """
    Test that users cannot disable their own account.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="selfadmin", role=UserRole.ADMIN)
    set_current_user(admin)

    # Try to disable own account
    with pytest.raises(InvalidDataError, match="Cannot disable your own account"):
        await auth_manager.disable_user(admin.user_id)


@pytest.mark.parametrize("operation", ["disable", "delete"])
async def test_admins_removing_each_other_at_once_keep_one_enabled_admin(
    auth_manager: AuthenticationManager, operation: str
) -> None:
    """
    Test that two admins disabling or deleting each other at once leave one enabled admin.

    :param auth_manager: AuthenticationManager instance.
    :param operation: Whether the admins disable or delete each other.
    """
    first = await auth_manager.create_user(username="firstadmin", role=UserRole.ADMIN)
    second = await auth_manager.create_user(username="secondadmin", role=UserRole.ADMIN)

    async def remove(acting_admin: User, target: User) -> None:
        set_current_user(acting_admin)
        if operation == "disable":
            await auth_manager.disable_user(target.user_id)
        else:
            await auth_manager.delete_user(target.user_id)

    results = await asyncio.gather(
        remove(first, second), remove(second, first), return_exceptions=True
    )

    refused = [result for result in results if isinstance(result, InvalidDataError)]
    assert len(refused) == 1
    assert refused[0].translation_key == "last_admin"
    assert (
        await auth_manager.database.get_count_from_query(
            "SELECT user_id FROM users WHERE role = :role AND enabled = 1",
            {"role": UserRole.ADMIN.value},
        )
        == 1
    )


async def test_user_preferences(auth_manager: AuthenticationManager) -> None:
    """
    Test updating user preferences.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="prefuser", role=UserRole.USER)

    # Update preferences
    preferences = {"theme": "dark", "language": "en"}
    updated_user = await auth_manager.update_user_preferences(user, preferences)

    assert updated_user is not None
    assert updated_user.preferences == preferences


async def test_user_preferences_update_is_announced(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that a preferences update tells the clients of that user that the user changed.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    user = await auth_manager.create_user(username="prefuser", role=UserRole.USER)
    announced: list[str | None] = []
    mass_minimal.subscribe(lambda event: announced.append(event.object_id), EventType.USER_UPDATED)

    await auth_manager.update_user_preferences(user, {"theme": "dark"})
    await asyncio.sleep(0)

    assert announced == [user.user_id]


async def test_link_user_to_provider(auth_manager: AuthenticationManager) -> None:
    """
    Test linking user to authentication provider.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="linkuser", role=UserRole.USER)

    # Link to provider
    link = await auth_manager.link_user_to_provider(
        user,
        AuthProviderType.HOME_ASSISTANT,
        "ha_user_123",
    )

    assert link is not None
    assert link.user_id == user.user_id
    assert link.provider_type == AuthProviderType.HOME_ASSISTANT
    assert link.provider_user_id == "ha_user_123"

    # Retrieve user by provider link
    retrieved_user = await auth_manager.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT,
        "ha_user_123",
    )

    assert retrieved_user is not None
    assert retrieved_user.user_id == user.user_id


async def test_get_my_providers_hides_the_builtin_password_hash(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the provider links listing leaves out the builtin password hash.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert isinstance(builtin_provider, BuiltinLoginProvider)
    user = await builtin_provider.create_user_with_password(
        username="providersuser", password="testpassword123", role=UserRole.USER
    )
    await auth_manager.link_user_to_provider(user, AuthProviderType.HOME_ASSISTANT, "ha_user_456")
    set_current_user(user)

    providers = {p["provider_type"]: p for p in await auth_manager.get_my_providers()}

    assert providers[AuthProviderType.BUILTIN]["provider_user_id"] == ""
    assert providers[AuthProviderType.HOME_ASSISTANT]["provider_user_id"] == "ha_user_456"
    # the stored link keeps the hash, so the password still works
    result = await auth_manager.authenticate_with_credentials(
        "builtin", {"username": "providersuser", "password": "testpassword123"}
    )
    assert result.success is True


async def test_homeassistant_system_user(auth_manager: AuthenticationManager) -> None:
    """
    Test Home Assistant system user creation.

    :param auth_manager: AuthenticationManager instance.
    """
    # Get or create system user
    system_user = await auth_manager.get_homeassistant_system_user()

    assert system_user is not None
    assert system_user.username == HOMEASSISTANT_SYSTEM_USER
    assert system_user.display_name == "Home Assistant Integration"
    assert system_user.role == UserRole.SERVICE

    # Getting it again should return the same user
    system_user2 = await auth_manager.get_homeassistant_system_user()
    assert system_user2.user_id == system_user.user_id


async def test_homeassistant_system_user_token_stable_across_restarts(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a valid Home Assistant integration token is reused on repeated announces.

    The addon announces on every startup; re-minting each time would invalidate the
    token the HA integration still holds (issue #158174). Repeated calls must return
    the exact same token so the re-announce is idempotent.

    :param auth_manager: AuthenticationManager instance.
    """
    token1 = await auth_manager.get_homeassistant_system_user_token()
    assert token1 is not None

    # A later startup (restart) returns the same token unchanged.
    token2 = await auth_manager.get_homeassistant_system_user_token()
    assert token2 == token1

    user = await auth_manager.authenticate_with_token(token1)
    assert user is not None
    assert user.username == HOMEASSISTANT_SYSTEM_USER


async def test_homeassistant_system_user_token_reissued_when_invalid(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a fresh token is minted once the existing one is revoked or gone.

    :param auth_manager: AuthenticationManager instance.
    """
    token1 = await auth_manager.get_homeassistant_system_user_token()

    # Drop the token row, as would happen if it expired or was revoked.
    token_id = auth_manager.jwt_helper.get_token_id(token1)
    await auth_manager.database.delete("auth_tokens", {"token_id": token_id})

    token2 = await auth_manager.get_homeassistant_system_user_token()
    assert token2 != token1
    assert await auth_manager.authenticate_with_token(token2) is not None
    assert await auth_manager.authenticate_with_token(token1) is None


async def test_homeassistant_system_user_token_rotated_before_absolute_max(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the Home Assistant integration token is rotated before its absolute cap.

    The integration cannot reauth while running as an addon, so the token must be
    replaced (and re-announced) before the absolute lifetime cap silently strands
    the integration (issue #171938). The superseded token must remain valid so the
    integration keeps working until it reloads with the new one.

    :param auth_manager: AuthenticationManager instance.
    """
    token1 = await auth_manager.get_homeassistant_system_user_token()
    token_id = auth_manager.jwt_helper.get_token_id(token1)

    # Age the token into the rotation window (close to the absolute cap, still valid).
    now = utc()
    created_at = now - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION - 1)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_id},
        {
            "created_at": created_at.isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
        },
    )

    # The next (periodic) announce must mint a replacement.
    token2 = await auth_manager.get_homeassistant_system_user_token()
    assert token2 != token1

    # Both tokens work: the old one until it expires, the new one going forward.
    assert await auth_manager.authenticate_with_token(token1) is not None
    assert await auth_manager.authenticate_with_token(token2) is not None

    # The new token is stable again on subsequent announces.
    assert await auth_manager.get_homeassistant_system_user_token() == token2


async def test_homeassistant_system_user_token_cleans_up_expired_rows(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that expired Home Assistant integration token rows are removed on rotation.

    :param auth_manager: AuthenticationManager instance.
    """
    token1 = await auth_manager.get_homeassistant_system_user_token()
    token_id = auth_manager.jwt_helper.get_token_id(token1)

    # Expire the token entirely so the next announce mints a replacement.
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_id},
        {"expires_at": (utc() - timedelta(days=1)).isoformat()},
    )

    token2 = await auth_manager.get_homeassistant_system_user_token()
    assert token2 != token1
    assert await auth_manager.database.get_row("auth_tokens", {"token_id": token_id}) is None


async def test_update_user_role(auth_manager: AuthenticationManager) -> None:
    """
    Test updating user role (admin only).

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="roleadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("roleuser", "password123")

    # Update role
    success = await auth_manager.update_user_role(user.user_id, UserRole.ADMIN, admin)
    assert success is True

    # Verify role was updated
    set_current_user(admin)
    updated_user = await auth_manager.get_user(user.user_id)
    assert updated_user is not None
    assert updated_user.role == UserRole.ADMIN


async def test_a_source_owner_can_not_be_made_a_guest(auth_manager: AuthenticationManager) -> None:
    """
    Test that a user owning music sources can not be made a guest.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="guestadmin", role=UserRole.ADMIN)
    owner = await auth_manager.create_user(username="sourceowner", role=UserRole.USER)
    member = await auth_manager.create_user_with_api("sharedmember", "password123")
    set_music_source_access(
        auth_manager.mass,
        {
            "spotify--owned": ProviderAccess(
                owner=owner.user_id,
                sharing=ProviderSharing.SELECTED,
                shared_users=[member.user_id],
            ),
        },
    )

    with pytest.raises(InvalidDataError, match="can not own a music source") as excinfo:
        await auth_manager.update_user_role(owner.user_id, UserRole.GUEST, admin)
    assert excinfo.value.translation_key == "role_can_not_own_music_sources"

    # a place on a share list is no obstacle, a guest may be given one
    assert await auth_manager.update_user_role(member.user_id, UserRole.GUEST, admin) is True

    set_current_user(admin)
    for user, role in ((owner, UserRole.USER), (member, UserRole.GUEST)):
        updated_user = await auth_manager.get_user(user.user_id)
        assert updated_user is not None
        assert updated_user.role == role


async def test_delete_user(auth_manager: AuthenticationManager) -> None:
    """
    Test deleting a user account.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="deleteadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="deleteuser", role=UserRole.USER)

    # Set admin as current user
    set_current_user(admin)

    # Delete the user
    await auth_manager.delete_user(user.user_id)

    # Verify user is deleted
    deleted_user = await auth_manager.get_user(user.user_id)
    assert deleted_user is None


async def test_delete_user_removes_dependent_rows(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that deleting a user takes its tokens, join codes and provider links with it.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="cascadeadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="cascadeuser", role=UserRole.GUEST)
    await auth_manager.create_token(user, "Device", is_long_lived=False)
    await auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, "provider-uid")
    await auth_manager.generate_join_code(user)
    progress_delete = AsyncMock()
    monkeypatch.setattr(auth_manager.mass.music.database, "delete", progress_delete)
    tables = ("auth_tokens", "join_codes", "user_auth_providers")
    for table in tables:
        assert await auth_manager.database.get_rows(table, {"user_id": user.user_id}) != []

    set_current_user(admin)
    await auth_manager.delete_user(user.user_id)

    for table in tables:
        assert await auth_manager.database.get_rows(table, {"user_id": user.user_id}) == []
    assert progress_delete.await_args_list == [
        call(DB_TABLE_MEDIA_PROGRESS, {"userid": user.user_id}),
        call(DB_TABLE_PLAY_HISTORY, {"userid": user.user_id}),
        call(DB_TABLE_LISTENING_SESSIONS, {"userid": user.user_id}),
        call(DB_TABLE_BOOKMARKS, {"user_id": user.user_id}),
        call(DB_TABLE_STATISTICS_HIDDEN_TRACKS, {"user_id": user.user_id}),
    ]


async def test_delete_user_releases_its_playlists(auth_manager: AuthenticationManager) -> None:
    """
    Test that the playlists of a deleted user are released.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="playlistadmin", role=UserRole.ADMIN)
    leaver = await auth_manager.create_user(username="playlistleaver", role=UserRole.USER)

    set_current_user(admin)
    await auth_manager.delete_user(leaver.user_id)

    release = auth_manager.mass.music.playlists.release_user_playlists
    assert isinstance(release, AsyncMock)
    release.assert_awaited_once_with(leaver.user_id)


async def test_delete_user_releases_its_music_sources(auth_manager: AuthenticationManager) -> None:
    """
    Test that the music sources of a deleted user outlive it.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="sourceadmin", role=UserRole.ADMIN)
    leaver = await auth_manager.create_user(username="leaver", role=UserRole.USER)
    set_music_source_access(
        auth_manager.mass,
        {
            "spotify--owned": ProviderAccess(owner=leaver.user_id, sharing=ProviderSharing.MEMBERS),
            "qobuz--private": ProviderAccess(owner=leaver.user_id, sharing=ProviderSharing.PRIVATE),
            "tidal--shared": ProviderAccess(
                owner=admin.user_id,
                sharing=ProviderSharing.SELECTED,
                shared_users=[leaver.user_id, admin.user_id],
            ),
            "jellyfin--household": None,
        },
    )

    set_current_user(admin)
    await auth_manager.delete_user(leaver.user_id)

    # the sources it owned keep their sharing but lose their owner
    assert auth_manager.mass.config.get(f"{CONF_PROVIDERS}/spotify--owned/access") == {
        "owner": None,
        "sharing": "members",
        "shared_users": [],
        "shared_playback": "without_own",
    }
    # which leaves a private source visible to nobody until an admin sets its access
    assert auth_manager.mass.config.get(f"{CONF_PROVIDERS}/qobuz--private/access") == {
        "owner": None,
        "sharing": "private",
        "shared_users": [],
        "shared_playback": "without_own",
    }
    assert auth_manager.mass.config.get(f"{CONF_PROVIDERS}/tidal--shared/access") == {
        "owner": admin.user_id,
        "sharing": "selected",
        "shared_users": [admin.user_id],
        "shared_playback": "without_own",
    }
    assert auth_manager.mass.config.get(f"{CONF_PROVIDERS}/jellyfin--household/access") is None


async def test_user_reads_report_the_derived_music_sources(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the provider filter an API client reads holds the user's music sources.

    :param auth_manager: AuthenticationManager instance.
    """
    owner = await auth_manager.create_user(username="owner", role=UserRole.USER)
    member = await auth_manager.create_user(username="member", role=UserRole.USER)
    set_music_source_access(
        auth_manager.mass,
        {
            "spotify--household": None,
            "tidal--private": ProviderAccess(owner=owner.user_id, sharing=ProviderSharing.PRIVATE),
        },
    )

    set_current_user(member)
    assert (await auth_manager.get_current_user_info()).provider_filter == ["spotify--household"]
    # a user that may see every source is reported as unrestricted
    set_current_user(owner)
    assert (await auth_manager.get_current_user_info()).provider_filter == []

    listed = {user.username: user.provider_filter for user in await auth_manager.list_users()}
    assert listed == {"owner": [], "member": ["spotify--household"]}
    user_info = await auth_manager.get_user_info(member.user_id)
    assert user_info is not None
    assert user_info.provider_filter == ["spotify--household"]
    # the internal lookup is not an api read path, so it stamps nothing
    internal_user = await auth_manager.get_user(member.user_id)
    assert internal_user is not None
    assert internal_user.provider_filter == []


async def test_prune_orphaned_user_rows(auth_manager: AuthenticationManager) -> None:
    """
    Test that rows left behind by an earlier user deletion are cleaned up.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="survivinguser", role=UserRole.USER)
    await auth_manager.create_token(user, "Keep Me", is_long_lived=False)
    # a live row in every table, so a sweep that is too broad cannot go unnoticed
    await auth_manager.database.insert(
        "user_auth_providers",
        {
            "link_id": "live-link",
            "user_id": user.user_id,
            "provider_type": AuthProviderType.BUILTIN.value,
            "provider_user_id": "live-provider-uid",
            "created_at": utc().isoformat(),
        },
    )
    await auth_manager.database.insert(
        "join_codes",
        {
            "code_id": "live-code",
            "code": "LIVECODE1234",
            "user_id": user.user_id,
            "created_at": utc().isoformat(),
            "expires_at": (utc() + timedelta(hours=1)).isoformat(),
        },
    )
    # rows a pre-fix delete_user would have left behind
    await auth_manager.database.insert(
        "auth_tokens",
        {
            "token_id": "orphan-token",
            "user_id": "deleted-user-id",
            "token_hash": "orphan-hash",
            "name": "Orphan",
            "created_at": utc().isoformat(),
            "expires_at": (utc() + timedelta(days=1)).isoformat(),
            "is_long_lived": 1,
        },
    )
    await auth_manager.database.insert(
        "user_auth_providers",
        {
            "link_id": "orphan-link",
            "user_id": "deleted-user-id",
            "provider_type": AuthProviderType.HOME_ASSISTANT.value,
            "provider_user_id": "ha-user-id",
            "created_at": utc().isoformat(),
        },
    )
    await auth_manager.database.insert(
        "join_codes",
        {
            "code_id": "orphan-code",
            "code": "ORPHANCODE12",
            "user_id": "deleted-user-id",
            "created_at": utc().isoformat(),
            "expires_at": (utc() + timedelta(hours=1)).isoformat(),
        },
    )

    await auth_manager._prune_orphaned_user_rows()

    for table in ("auth_tokens", "join_codes", "user_auth_providers"):
        assert await auth_manager.database.get_rows(table, {"user_id": "deleted-user-id"}) == []
        # the live user's rows are untouched
        assert await auth_manager.database.get_rows(table, {"user_id": user.user_id}) != []


async def test_cannot_delete_own_account(auth_manager: AuthenticationManager) -> None:
    """
    Test that users cannot delete their own account.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="selfdeleteadmin", role=UserRole.ADMIN)
    set_current_user(admin)

    # Try to delete own account
    with pytest.raises(InvalidDataError, match="Cannot delete your own account"):
        await auth_manager.delete_user(admin.user_id)


async def test_the_system_user_can_not_be_deleted_or_disabled(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that the Home Assistant system user can not be deleted or disabled."""
    admin = await auth_manager.create_user(username="systemadmin", role=UserRole.ADMIN)
    system_user = await auth_manager.get_homeassistant_system_user()
    set_current_user(admin)

    for command in (auth_manager.delete_user, auth_manager.disable_user):
        with pytest.raises(InvalidDataError) as excinfo:
            await command(system_user.user_id)
        assert excinfo.value.translation_key == "system_user_protected"

    assert await auth_manager.get_user(system_user.user_id) is not None


async def test_the_system_user_keeps_its_username_role_and_password(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that the username, role and password of the Home Assistant system user stay."""
    admin = await auth_manager.create_user(username="systemeditor", role=UserRole.ADMIN)
    system_user = await auth_manager.get_homeassistant_system_user()
    set_current_user(admin)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(user_id=system_user.user_id, username="renamed")
    assert excinfo.value.translation_key == "system_user_protected"
    # an empty username would otherwise be stored along with the other field
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            user_id=system_user.user_id, username="", display_name="Renamed"
        )
    assert excinfo.value.translation_key == "system_user_protected"
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(user_id=system_user.user_id, role="user")
    assert excinfo.value.translation_key == "system_user_protected"
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(user_id=system_user.user_id, password="password123")
    assert excinfo.value.translation_key == "system_user_protected"
    # nor can the account rename itself
    set_current_user(system_user)
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(username="renamed")
    assert excinfo.value.translation_key == "system_user_protected"

    # the rest of its profile stays editable
    set_current_user(admin)
    updated_user = await auth_manager.update_user_profile(
        user_id=system_user.user_id, display_name="Home Assistant"
    )
    assert updated_user.display_name == "Home Assistant"
    assert updated_user.username == HOMEASSISTANT_SYSTEM_USER
    assert updated_user.role == UserRole.SERVICE
    assert not await auth_manager.database.get_rows(
        "user_auth_providers", {"user_id": system_user.user_id}
    )


async def test_update_user_profile_refuses_a_too_short_username(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that a too short username is refused without applying the rest of the update."""
    admin = await auth_manager.create_user(username="shortadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="shortuser", display_name="Short User")
    set_current_user(admin)

    for username in ("", "   ", "a"):
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.update_user_profile(
                user_id=user.user_id, username=username, display_name="Renamed", role="admin"
            )
        assert excinfo.value.translation_key == "username_too_short"

    unchanged_user = await auth_manager.get_user(user.user_id)
    assert unchanged_user is not None
    assert unchanged_user.username == "shortuser"
    assert unchanged_user.display_name == "Short User"
    assert unchanged_user.role == UserRole.USER


async def test_the_system_username_is_reserved(auth_manager: AuthenticationManager) -> None:
    """Test that no user can take the system username, also before that account exists."""
    admin = await auth_manager.create_user(username="reservedadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="renamer")
    assert await auth_manager.get_user_by_username(HOMEASSISTANT_SYSTEM_USER) is None

    set_current_user(admin)
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.create_user_with_api(
            username=HOMEASSISTANT_SYSTEM_USER, password="password123"
        )
    assert excinfo.value.translation_key == "username_taken"

    set_current_user(user)
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(username=HOMEASSISTANT_SYSTEM_USER)
    assert excinfo.value.translation_key == "username_taken"
    unchanged_user = await auth_manager.get_user(user.user_id)
    assert unchanged_user is not None
    assert unchanged_user.username == "renamer"


async def test_update_user_profile_keeps_an_existing_short_username(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that an account with a too short username can still save its profile."""
    user = await auth_manager.create_user(username="x")
    set_current_user(user)

    for username, display_name in (("x", "Ex"), ("X", "Ex Again")):
        updated_user = await auth_manager.update_user_profile(
            username=username, display_name=display_name
        )
        assert updated_user.username == "x"
        assert updated_user.display_name == display_name


async def test_update_user_profile_renames_a_user(auth_manager: AuthenticationManager) -> None:
    """Test that a user can take a free username, which is stored normalized."""
    user = await auth_manager.create_user(username="oldname")
    set_current_user(user)

    updated_user = await auth_manager.update_user_profile(username=" NewName ")

    assert updated_user.username == "newname"
    assert await auth_manager.get_user_by_username("oldname") is None


async def test_update_user_profile_clears_the_display_name_and_avatar(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that a user can clear its display name and avatar url with an empty value."""
    user = await auth_manager.create_user(
        username="clearer", display_name="Clearer", avatar_url="https://example.com/a.jpg"
    )
    set_current_user(user)

    updated_user = await auth_manager.update_user_profile(display_name="")
    assert updated_user.display_name is None
    assert updated_user.avatar_url == "https://example.com/a.jpg"

    updated_user = await auth_manager.update_user_profile(avatar_url="")
    assert updated_user.display_name is None
    assert updated_user.avatar_url is None

    stored_user = await auth_manager.get_user(user.user_id)
    assert stored_user is not None
    assert stored_user.display_name is None
    assert stored_user.avatar_url is None


async def test_update_user_profile_without_changes_keeps_the_profile(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that an update without any fields leaves the profile as it is."""
    user = await auth_manager.create_user(
        username="keeper", display_name="Keeper", avatar_url="https://example.com/k.jpg"
    )
    set_current_user(user)

    updated_user = await auth_manager.update_user_profile()

    assert updated_user.username == "keeper"
    assert updated_user.display_name == "Keeper"
    assert updated_user.avatar_url == "https://example.com/k.jpg"


async def test_get_user_tokens(auth_manager: AuthenticationManager) -> None:
    """
    Test getting user's tokens.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="tokensuser", role=UserRole.USER)
    set_current_user(user)

    # Create some tokens
    await auth_manager.create_token(user, "Device 1", is_long_lived=False)
    await auth_manager.create_token(user, "Device 2", is_long_lived=True)

    # Get user tokens
    tokens = await auth_manager.get_user_tokens(user.user_id)

    assert len(tokens) == 2
    token_names = [t.name for t in tokens]
    assert "Device 1" in token_names
    assert "Device 2" in token_names


async def test_get_user_tokens_returns_newest_first(auth_manager: AuthenticationManager) -> None:
    """
    Test that the token listing is capped to the newest tokens instead of the oldest.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="tokenorderuser", role=UserRole.USER)
    set_current_user(user)

    # fill the table past the listing cap, all older than the token created below
    now = utc()
    for index in range(TOKEN_LIST_LIMIT):
        await auth_manager.database.insert(
            "auth_tokens",
            {
                "token_id": f"old-token-{index}",
                "user_id": user.user_id,
                "token_hash": f"old-hash-{index}",
                "name": f"Old Device {index}",
                "created_at": (now - timedelta(hours=index + 1)).isoformat(),
                "expires_at": (now + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)).isoformat(),
                "is_long_lived": 0,
            },
        )
    await auth_manager.create_token(user, "Newest Device", is_long_lived=True)

    tokens = await auth_manager.get_user_tokens(user.user_id)

    assert len(tokens) == TOKEN_LIST_LIMIT
    assert tokens[0].name == "Newest Device"
    # the oldest row is the one that fell off the page, not the newest
    assert f"Old Device {TOKEN_LIST_LIMIT - 1}" not in [token.name for token in tokens]


async def test_get_user_tokens_hides_the_token_hash(auth_manager: AuthenticationManager) -> None:
    """
    Test that the token listing leaves out the token hash.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="tokenhashuser", role=UserRole.USER)
    set_current_user(user)
    token = await auth_manager.create_token(user, "Device", is_long_lived=True)

    tokens = await auth_manager.get_user_tokens()

    assert len(tokens) == 1
    assert tokens[0].token_hash == ""
    row = await auth_manager.database.get_row("auth_tokens", {"token_id": tokens[0].token_id})
    assert row is not None
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()


async def test_cleanup_expired_tokens(auth_manager: AuthenticationManager) -> None:
    """
    Test that the periodic cleanup removes only expired short-lived tokens.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="prunetokensuser", role=UserRole.USER)
    await auth_manager.create_token(user, "Valid", is_long_lived=False)
    long_lived_token = await auth_manager.create_token(user, "Long Lived", is_long_lived=True)
    expired_token = await auth_manager.create_token(user, "Expired", is_long_lived=False)
    capped_token = await auth_manager.create_token(user, "Past Cap", is_long_lived=False)

    now = utc()
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": auth_manager.jwt_helper.get_token_id(expired_token)},
        {"expires_at": (now - timedelta(days=1)).isoformat()},
    )
    # renewed late in its life, so its sliding expiry outlives the absolute lifetime cap
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": auth_manager.jwt_helper.get_token_id(capped_token)},
        {
            "created_at": (now - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION + 1)).isoformat(),
            "expires_at": (now + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)).isoformat(),
        },
    )
    # an expired long-lived token stays listed so the user can still see and revoke it
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": auth_manager.jwt_helper.get_token_id(long_lived_token)},
        {"expires_at": (now - timedelta(days=1)).isoformat()},
    )

    await auth_manager._cleanup_expired_tokens()

    remaining = await auth_manager.database.get_rows("auth_tokens", {"user_id": user.user_id})
    assert {row["name"] for row in remaining} == {"Valid", "Long Lived"}


async def test_periodic_cleanup_schedules_token_sweep(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that the periodic cleanup scheduler runs the token sweep, not just the join codes.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    user = await auth_manager.create_user(username="scheduledsweepuser", role=UserRole.USER)
    expired_token = await auth_manager.create_token(user, "Expired", is_long_lived=False)
    token_id = auth_manager.jwt_helper.get_token_id(expired_token)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_id},
        {"expires_at": (utc() - timedelta(days=1)).isoformat()},
    )

    # capture what gets scheduled instead of racing the eagerly started tasks
    scheduled: list[Any] = []

    def _capture(target: Any, *_args: Any, **_kwargs: Any) -> None:
        scheduled.append(target)

    monkeypatch.setattr(auth_manager.mass, "create_task", _capture)
    monkeypatch.setattr(auth_manager.mass, "call_later", lambda *_args, **_kwargs: None)

    auth_manager._schedule_periodic_cleanup()
    for coro in scheduled:
        await coro

    assert await auth_manager.database.get_row("auth_tokens", {"token_id": token_id}) is None


async def test_get_login_providers(auth_manager: AuthenticationManager) -> None:
    """
    Test getting available login providers.

    :param auth_manager: AuthenticationManager instance.
    """
    providers = await auth_manager.get_login_providers()

    assert len(providers) > 0
    assert any(p["provider_id"] == "builtin" for p in providers)


@pytest.fixture
def oauth_provider(auth_manager: AuthenticationManager) -> MagicMock:
    """
    Load a stub auth provider with the sign-in method id and instance id "oauth".

    :param auth_manager: AuthenticationManager instance.
    """
    provider = MagicMock(
        spec=AuthProvider,
        instance_id="oauth",
        sign_in_method_id="oauth",
        available=True,
        unloading=False,
        requires_redirect=True,
        requires_https_callback=False,
    )
    provider.build_authorization_url = AsyncMock(return_value="https://idp.example.com/authorize")
    provider.supports_remote_app = AsyncMock(return_value=True)

    async def resolve_user(identity: ExternalIdentity, pending: PendingLogin) -> User:
        return await auth_manager.identities.resolve_federated_user(
            identity, pending, ProvisioningSettings()
        )

    provider.resolve_user = resolve_user
    auth_manager.mass._providers["oauth"] = provider
    return provider


async def _linked_identity(auth_manager: AuthenticationManager, user: User) -> ExternalIdentity:
    """
    Link the user to an account at the stub provider and return the identity of that account.

    :param auth_manager: The authentication manager of the user.
    :param user: The user to link.
    """
    identity = ExternalIdentity(
        provider_type=AuthProviderType.OIDC,
        issuer="https://idp.example.com",
        subject=f"sub_{user.username}",
        username=user.username,
        display_name=user.display_name,
    )
    await auth_manager.identities.add_identity(user.user_id, "oauth", identity)
    return identity


@pytest.mark.parametrize("return_url", ["javascript:alert(1)", "https:///no-host"])
async def test_get_auth_url_rejects_invalid_return_url(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock, return_url: str
) -> None:
    """Test that an invalid return_url is rejected without asking the provider."""
    result = await auth_manager.get_auth_url("oauth", return_url)

    assert result == {"authorization_url": None, "error": "Invalid return_url"}
    oauth_provider.build_authorization_url.assert_not_called()


@pytest.mark.parametrize(
    ("return_url", "state_prefix"),
    [("https://music.example.com/#/home", "w."), ("musicassistant://auth/callback", "n.")],
)
async def test_get_auth_url_passes_valid_return_url(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    return_url: str,
    state_prefix: str,
) -> None:
    """Test that a valid return_url is passed to the provider and its URL is returned."""
    result = await auth_manager.get_auth_url("oauth", return_url)

    pending = _started_login(oauth_provider)
    assert pending.return_url == return_url
    assert pending.state.startswith(state_prefix)
    assert result["authorization_url"] == "https://idp.example.com/authorize"
    assert result["state"] == pending.state
    assert result["expires_at"] is not None
    assert datetime.fromisoformat(result["expires_at"]) > utc()


@pytest.mark.parametrize(
    ("external_url", "return_url", "expected_callback_base"),
    [
        (None, "https://ma.example.com/#/home", "http://192.168.1.10:8095"),
        (None, "https://app.music-assistant.io/#/home", "http://192.168.1.10:8095"),
        ("https://ma.example.com", None, "http://192.168.1.10:8095"),
        ("https://ma.example.com", "http://192.168.1.10:8095/#/home", "http://192.168.1.10:8095"),
        ("https://ma.example.com", "https://ma.example.com/#/home", "https://ma.example.com"),
        ("https://example.com/ma", "https://example.com/ma/#/home", "https://example.com/ma"),
        (
            "https://ma.example.com",
            "https://app.music-assistant.io/#/home",
            "https://ma.example.com",
        ),
        ("https://ma.example.com", "https://other.example.com/#/home", "http://192.168.1.10:8095"),
    ],
    ids=[
        "no_external_url",
        "remote_app_without_external_url",
        "no_return_url",
        "local_return_url",
        "external_url_return_url",
        "external_url_with_path",
        "remote_app",
        "other_origin",
    ],
)
async def test_get_authorization_url_picks_callback_base(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    external_url: str | None,
    return_url: str | None,
    expected_callback_base: str,
) -> None:
    """
    Test that the OAuth callback is on the External URL for sign-ins started there or in the app.

    :param external_url: The configured External URL.
    :param return_url: The URL the sign-in returns to.
    :param expected_callback_base: The server URL the callback is expected on.
    """
    with _webserver_urls(external_url):
        await auth_manager.get_authorization_url("oauth", return_url)

    pending = _started_login(oauth_provider)
    assert pending.redirect_uri == f"{expected_callback_base}/auth/callback"
    assert pending.return_url == return_url


@pytest.mark.parametrize(
    ("external_url", "path", "headers", "peer_ip", "expected_callback_base"),
    [
        (
            "https://ma.example.com",
            "/ws",
            {"Host": "192.168.1.10:8095"},
            "192.168.1.20",
            "http://192.168.1.10:8095",
        ),
        (
            "https://ma.example.com",
            "/ws",
            {"Host": "ma.example.com"},
            "192.168.1.20",
            "https://ma.example.com",
        ),
        (
            "https://ma.example.com",
            "/ws",
            {"Host": "127.0.0.1:8095", "X-Forwarded-Host": "MA.example.com"},
            "127.0.0.1",
            "https://ma.example.com",
        ),
        (
            "https://ma.example.com",
            "/ws?webrtc_session_id=live",
            {"Host": "127.0.0.1:8095"},
            "127.0.0.1",
            "https://ma.example.com",
        ),
        (
            "https://ma.example.com",
            "/ws?webrtc_session_id=gone",
            {"Host": "127.0.0.1:8095"},
            "127.0.0.1",
            "http://192.168.1.10:8095",
        ),
        (
            None,
            "/ws?webrtc_session_id=live",
            {"Host": "127.0.0.1:8095"},
            "127.0.0.1",
            "http://192.168.1.10:8095",
        ),
    ],
    ids=[
        "local",
        "external_url",
        "external_url_forwarded_host",
        "remote_access",
        "spoofed_remote_access",
        "remote_access_without_external_url",
    ],
)
async def test_get_authorization_url_picks_callback_base_for_app(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    external_url: str | None,
    path: str,
    headers: dict[str, str],
    peer_ip: str,
    expected_callback_base: str,
) -> None:
    """
    Test that an app sign-in gets its callback on the External URL when it connected through it.

    :param external_url: The configured External URL.
    :param path: The websocket request path the app connected on.
    :param headers: The websocket request headers.
    :param peer_ip: The address the websocket connection came from.
    :param expected_callback_base: The server URL the callback is expected on.
    """
    return_url = "musicassistant://auth/callback"
    with (
        _remote_access_gateway(auth_manager, "127.0.0.1", {"live"}),
        _calling_client(auth_manager, path, headers, peer_ip),
        _webserver_urls(external_url),
    ):
        await auth_manager.get_auth_url("oauth", return_url)

    pending = _started_login(oauth_provider)
    assert pending.redirect_uri == f"{expected_callback_base}/auth/callback"


@pytest.mark.parametrize(
    ("base_url", "headers", "return_url", "expected_callback_base"),
    [
        (
            LAN_URL,
            {"Host": "homeassistant.local:8095"},
            "musicassistant://auth/callback",
            LAN_URL,
        ),
        (
            LAN_URL,
            {"Host": "homeassistant.local:8095", "Origin": "http://homeassistant.local:8095"},
            "http://homeassistant.local:8095/#/home",
            LAN_URL,
        ),
        (
            PUBLIC_URL,
            {"Host": "127.0.0.1:8095"},
            "musicassistant://auth/callback",
            PUBLIC_URL,
        ),
        (
            LAN_URL,
            {"Host": "localhost:8095", "Origin": "http://localhost:3000"},
            "http://localhost:3000/#/home",
            LAN_URL,
        ),
        (
            LAN_URL,
            {"Host": "127.0.0.1:8095", "X-Forwarded-Host": "ma.example.com:443"},
            "musicassistant://auth/callback",
            LAN_URL,
        ),
        (
            LAN_URL,
            {"Host": "ma.example.com:81"},
            "musicassistant://auth/callback",
            LAN_URL,
        ),
        (
            LAN_URL,
            {"Host": "192.168.1.10:8095", "Origin": LAN_URL},
            f"{LAN_URL}/#/home",
            LAN_URL,
        ),
        (
            PUBLIC_URL,
            {"Host": "192.168.1.10:8095", "Origin": LAN_URL},
            f"{LAN_URL}/#/home",
            PUBLIC_URL,
        ),
        (
            LAN_URL,
            {"Host": "localhost:8095", "Origin": "http://localhost:8095"},
            "http://localhost:8095/#/home",
            LAN_URL,
        ),
    ],
    ids=[
        "app_on_a_local_name",
        "browser_on_a_local_name",
        "app_behind_a_proxy_that_hides_the_host",
        "frontend_dev_server",
        "forwarded_host_with_port",
        "external_url_host_on_another_port",
        "browser_on_the_base_url",
        "browser_on_the_lan_with_a_public_base_url",
        "browser_on_localhost",
    ],
)
async def test_sign_in_only_calls_back_on_a_configured_url(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    base_url: str,
    headers: dict[str, str],
    return_url: str,
    expected_callback_base: str,
) -> None:
    """
    Test that the callback is on the External URL or base URL, whatever address was used.

    :param base_url: The base URL of the server.
    :param headers: The websocket request headers.
    :param return_url: The URL the sign-in returns to.
    :param expected_callback_base: The server URL the callback is expected on.
    """
    with (
        _calling_client(auth_manager, "/ws", headers, "192.168.1.20"),
        _webserver_urls(PUBLIC_URL, base_url),
    ):
        await auth_manager.get_auth_url("oauth", return_url)

    callback_base, _, _ = _started_login(oauth_provider).redirect_uri.partition("/auth/callback")
    assert callback_base == expected_callback_base


@pytest.mark.parametrize(
    "return_url",
    [None, f"{LAN_URL}/#/home", f"{PUBLIC_URL}/#/home"],
    ids=["no_return_url", "base_url", "external_url"],
)
async def test_a_provider_that_needs_https_calls_back_on_the_external_url(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock, return_url: str | None
) -> None:
    """
    A provider that needs https gets the https External URL, wherever the sign-in started.

    :param return_url: The URL the sign-in returns to.
    """
    oauth_provider.requires_https_callback = True
    with _webserver_urls(PUBLIC_URL):
        await auth_manager.get_authorization_url("oauth", return_url)

    assert _started_login(oauth_provider).redirect_uri == f"{PUBLIC_URL}/auth/callback"


@pytest.mark.parametrize("external_url", [None, "http://ma.example.com"])
async def test_a_provider_that_needs_https_is_refused_without_an_https_external_url(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock, external_url: str | None
) -> None:
    """
    Without an https External URL the sign-in tells what is missing.

    :param external_url: The configured External URL.
    """
    oauth_provider.requires_https_callback = True
    with _webserver_urls(external_url), pytest.raises(LoginFlowError) as err:
        await auth_manager.get_authorization_url("oauth")

    assert err.value.translation_key == "https_external_url_required"
    oauth_provider.build_authorization_url.assert_not_awaited()
    assert not auth_manager.pending_logins._pending._entries


async def test_login_page_behind_a_proxy_calls_back_on_the_external_url(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """A sign-in from the login page follows its return URL when the proxy hides the host."""
    request = make_mocked_request(
        "GET",
        f"/auth/authorize?provider_id=oauth&return_url={PUBLIC_URL}/",
        headers={"Host": "127.0.0.1:8095"},
        app=web.Application(),
    )
    with _webserver_urls(PUBLIC_URL):
        response = await auth_manager.webserver._handle_auth_authorize(request)

    assert response.status == 200
    callback_base, _, _ = _started_login(oauth_provider).redirect_uri.partition("/auth/callback")
    assert callback_base == PUBLIC_URL


@pytest.mark.parametrize(
    ("path", "host", "expected_callback_base"),
    [
        ("/ws", "192.168.1.10:8095", LAN_URL),
        ("/ws", "ma.example.com", PUBLIC_URL),
        ("/ws?webrtc_session_id=live", "127.0.0.1:8095", PUBLIC_URL),
    ],
    ids=["local", "external_url", "remote_access"],
)
async def test_a_sign_in_test_returns_to_the_address_a_sign_in_returns_to(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    path: str,
    host: str,
    expected_callback_base: str,
) -> None:
    """
    A test and a sign-in over the same connection give the identity provider one address.

    :param path: The websocket request path of the connection.
    :param host: The host the connection was opened on.
    :param expected_callback_base: The server URL the callback is expected on.
    """
    with (
        _remote_access_gateway(auth_manager, "127.0.0.1", {"live"}),
        _calling_client(auth_manager, path, {"Host": host}, "127.0.0.1"),
        _webserver_urls(PUBLIC_URL),
    ):
        await auth_manager.get_auth_url("oauth")
        sign_in = _started_login(oauth_provider)
        oauth_provider.build_authorization_url.reset_mock()
        test = await auth_manager.start_sign_in_test(oauth_provider)

    assert _started_login(oauth_provider).redirect_uri == sign_in.redirect_uri
    assert sign_in.redirect_uri == f"{expected_callback_base}/auth/callback"
    auth_manager.end_sign_in_test(test)


@pytest.mark.parametrize(
    ("https_only", "expected_callback_base"), [(False, LAN_URL), (True, PUBLIC_URL)]
)
async def test_a_sign_in_test_over_ingress_returns_to_the_server_itself(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    https_only: bool,
    expected_callback_base: str,
) -> None:
    """
    A test works over Ingress, which offers no sign-in, and returns outside of Ingress.

    :param https_only: Whether the identity provider only returns to an https address.
    :param expected_callback_base: The server URL the callback is expected on.
    """
    with (
        patch.object(websocket_client, "is_request_from_ingress_proxy", return_value=True),
        _calling_client(auth_manager, "/ws", {"Host": "ma.example.com"}, "172.30.32.2"),
        _webserver_urls(PUBLIC_URL),
    ):
        test = await auth_manager.start_sign_in_test(oauth_provider, https_only=https_only)

    redirect_uri = _started_login(oauth_provider).redirect_uri
    assert redirect_uri == f"{expected_callback_base}/auth/callback"
    auth_manager.end_sign_in_test(test)


async def test_no_redirect_sign_in_over_ingress(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """A redirect sign-in is refused on an Ingress connection, before a sign-in is started."""
    with (
        patch.object(websocket_client, "is_request_from_ingress_proxy", return_value=True),
        _calling_client(auth_manager, "/ws", {}, "172.30.32.2"),
    ):
        result = await auth_manager.get_auth_url("oauth")

    assert result == {
        "authorization_url": None,
        "error": "Sign-in with a redirect is not available over Ingress",
        "translation_key": "authentication_failed",
    }
    oauth_provider.build_authorization_url.assert_not_awaited()
    assert not auth_manager.pending_logins._pending._entries


async def test_no_redirect_sign_in_over_ingress_http(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """GET /auth/authorize from the Ingress proxy is refused with the reason."""
    request = make_mocked_request("GET", "/auth/authorize?provider_id=oauth")
    with patch.object(webserver_controller, "is_request_from_ingress_proxy", return_value=True):
        response = await auth_manager.webserver._handle_auth_authorize(request)

    assert response.status == 400
    assert response.text == "Sign-in with a redirect is not available over Ingress"
    oauth_provider.build_authorization_url.assert_not_awaited()
    assert not auth_manager.pending_logins._pending._entries


@pytest.mark.parametrize("external_url", [None, "https://ma.example.com"])
async def test_get_auth_url_returns_to_the_app_over_remote_access(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock, external_url: str | None
) -> None:
    """
    A remote app sign-in with a code challenge returns to the app, even with an External URL.

    :param external_url: The configured External URL.
    """
    challenge = pkce_challenge("client_verifier")
    with (
        _remote_access_gateway(auth_manager, "127.0.0.1", {"live"}),
        _calling_client(auth_manager, "/ws?webrtc_session_id=live", {}, "127.0.0.1"),
        _webserver_urls(external_url),
    ):
        result = await auth_manager.get_auth_url(
            "oauth",
            code_challenge=challenge,
            code_challenge_method="S256",
            redirect_target="app",
        )

    pending = _started_login(oauth_provider)
    assert result["state"] == pending.state
    assert pending.redirect_uri == "https://app.music-assistant.io/auth/callback/"
    assert pending.redirect_target == "app"
    assert pending.transport is AuthTransport.REMOTE
    assert pending.client_code_challenge == challenge


@pytest.mark.parametrize(
    ("session_id", "args", "supports_remote_app", "error"),
    [
        ("live", {"redirect_target": "app"}, True, "Remote Access and a code_challenge"),
        (None, APP_SIGN_IN_ARGS, True, "Remote Access and a code_challenge"),
        ("gone", APP_SIGN_IN_ARGS, True, "Remote Access and a code_challenge"),
        ("live", APP_SIGN_IN_ARGS, False, "does not support the remote app"),
        ("live", {"redirect_target": "elsewhere"}, True, "Invalid redirect_target"),
        (
            "live",
            {"code_challenge": CLIENT_CHALLENGE, "code_challenge_method": "plain"},
            True,
            "Invalid code_challenge",
        ),
        ("live", {"code_challenge": CLIENT_CHALLENGE}, True, "Invalid code_challenge"),
        (
            "live",
            {"code_challenge": "too-short", "code_challenge_method": "S256"},
            True,
            "Invalid code_challenge",
        ),
        (
            "live",
            {"code_challenge": CLIENT_CHALLENGE, "code_challenge_method": "S256"},
            True,
            "code_challenge requires a return_url",
        ),
        (
            None,
            {
                "return_url": "javascript:alert(1)",
                "code_challenge": CLIENT_CHALLENGE,
                "code_challenge_method": "S256",
            },
            True,
            "Invalid return_url",
        ),
    ],
    ids=[
        "app_without_challenge",
        "app_on_a_direct_connection",
        "app_on_a_spoofed_remote_connection",
        "app_not_supported_by_provider",
        "unknown_redirect_target",
        "plain_challenge",
        "challenge_without_method",
        "malformed_challenge",
        "challenge_for_the_server_without_return_url",
        "challenge_with_invalid_return_url",
    ],
)
async def test_get_auth_url_refuses_an_invalid_sign_in_request(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    session_id: str | None,
    args: dict[str, Any],
    supports_remote_app: bool,
    error: str,
) -> None:
    """
    Test that an invalid sign-in request is refused without starting a sign-in.

    :param session_id: The WebRTC session id the calling connection claims, if any.
    :param args: The sign-in arguments next to the provider id.
    :param supports_remote_app: Whether the login provider supports the remote app.
    :param error: Part of the expected error.
    """
    oauth_provider.supports_remote_app.return_value = supports_remote_app
    path = f"/ws?webrtc_session_id={session_id}" if session_id else "/ws"
    with (
        _remote_access_gateway(auth_manager, "127.0.0.1", {"live"}),
        _calling_client(auth_manager, path, {}, "127.0.0.1"),
    ):
        result = await auth_manager.get_auth_url("oauth", **args)

    assert result["authorization_url"] is None
    assert error in str(result["error"])
    oauth_provider.build_authorization_url.assert_not_called()
    assert not auth_manager.pending_logins._pending._entries


async def test_exchange_signs_in_the_user_of_an_app_sign_in(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """An app sign-in is exchanged once, with the matching verifier, for a token of its user."""
    user = await auth_manager.create_user(username="remote", display_name="Remote User")
    oauth_provider.complete_authorization = AsyncMock(
        return_value=await _linked_identity(auth_manager, user)
    )
    pending = _start_app_sign_in(auth_manager)

    result = _as_sent(
        await auth_manager.exchange_authorization_code(
            pending.state, "idp_code", CLIENT_VERIFIER, device_name="Phone"
        )
    )

    assert result["success"] is True
    assert result["user"] == {
        "user_id": user.user_id,
        "username": "remote",
        "display_name": "Remote User",
        "role": user.role,
        "has_password": False,
    }
    assert await auth_manager.authenticate_with_token(result["access_token"]) is not None
    oauth_provider.complete_authorization.assert_awaited_once_with(pending, {"code": "idp_code"})
    again = _as_sent(
        await auth_manager.exchange_authorization_code(pending.state, "idp_code", CLIENT_VERIFIER)
    )
    assert again["success"] is False
    assert again["translation_key"] == "sign_in_expired"


@pytest.mark.parametrize(
    ("redirect_target", "code", "verifier", "expired", "translation_key"),
    [
        ("app", "idp_code", "wrong-verifier", False, "authentication_failed"),
        ("server", "idp_code", CLIENT_VERIFIER, False, "authentication_failed"),
        ("app", "idp_code", CLIENT_VERIFIER, True, "sign_in_expired"),
        ("app", "idp_code\n", CLIENT_VERIFIER, False, "authentication_failed"),
    ],
    ids=["wrong_verifier", "server_target", "expired", "malformed_code"],
)
async def test_exchange_refuses_an_invalid_sign_in(
    auth_manager: AuthenticationManager,
    oauth_provider: MagicMock,
    redirect_target: str,
    code: str,
    verifier: str,
    expired: bool,
    translation_key: str,
) -> None:
    """
    An exchange with a wrong verifier or code, for another target or after expiry fails.

    :param redirect_target: Where the sign-in was started to return to.
    :param code: The authorization code the exchange presents.
    :param verifier: The code verifier the exchange presents.
    :param expired: Whether the sign-in expired before the exchange.
    :param translation_key: The expected translation key of the error.
    """
    oauth_provider.complete_authorization = AsyncMock()
    pending = auth_manager.pending_logins.start(
        "oauth",
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app" if redirect_target == "app" else "server",
        client_code_challenge=CLIENT_CHALLENGE,
        idp_code_verifier="idp_verifier",
    )
    if expired:
        pending.expires_at = 0

    result = _as_sent(await auth_manager.exchange_authorization_code(pending.state, code, verifier))

    assert result["success"] is False
    assert result["translation_key"] == translation_key
    assert "access_token" not in result
    oauth_provider.complete_authorization.assert_not_awaited()
    assert pending.state not in auth_manager.pending_logins._pending._entries


async def test_exchange_refuses_an_unknown_state(auth_manager: AuthenticationManager) -> None:
    """An exchange for a state that was never handed out fails."""
    result = _as_sent(
        await auth_manager.exchange_authorization_code("w.unknown", "code", CLIENT_VERIFIER)
    )

    assert result == {
        "success": False,
        "error": "This sign-in is invalid or has expired",
        "translation_key": "sign_in_expired",
    }


async def test_exchange_passes_on_a_refusal_of_the_provider(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """A user the provider refuses (e.g. a disabled one) gets the provider's error."""
    oauth_provider.complete_authorization = AsyncMock(
        side_effect=AuthenticationFailed(
            "User account is disabled", translation_key="user_account_disabled"
        )
    )
    pending = _start_app_sign_in(auth_manager)

    result = _as_sent(
        await auth_manager.exchange_authorization_code(pending.state, "idp_code", CLIENT_VERIFIER)
    )

    assert result == {
        "success": False,
        "error": "User account is disabled",
        "translation_key": "user_account_disabled",
    }


async def test_failed_exchanges_are_rate_limited_per_connection(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """After repeated failures a connection is throttled, while other connections are not."""
    user = await auth_manager.create_user(username="remote")
    oauth_provider.complete_authorization = AsyncMock(
        return_value=await _linked_identity(auth_manager, user)
    )
    set_current_client_id("connection-a")
    try:
        for _ in range(3):
            await auth_manager.exchange_authorization_code("w.unknown", "code", CLIENT_VERIFIER)
        pending = _start_app_sign_in(auth_manager)
        throttled = _as_sent(
            await auth_manager.exchange_authorization_code(
                pending.state, "idp_code", CLIENT_VERIFIER
            )
        )
        set_current_client_id("connection-b")
        other = _as_sent(
            await auth_manager.exchange_authorization_code(
                pending.state, "idp_code", CLIENT_VERIFIER
            )
        )
    finally:
        set_current_client_id(None)

    assert throttled["success"] is False
    assert throttled["translation_key"] == "rate_limited"
    # the throttled attempt left the sign-in for a retry
    assert other["success"] is True


@pytest.mark.parametrize(
    ("command", "args", "attempts", "translation_key"),
    [
        ("exchange_authorization_code", ("w.unknown", "c", CLIENT_VERIFIER), 1, "sign_in_expired"),
        ("exchange_authorization_code", ("w.unknown", "c", CLIENT_VERIFIER), 4, "rate_limited"),
        ("login", ("nobody", "wrong_password"), 1, "login_failed"),
        ("login", ("nobody", "wrong_password"), 4, "rate_limited"),
        ("exchange_join_code", ("WRONGCODE123",), 1, "join_code_invalid"),
        ("exchange_join_code", ("WRONGCODE123",), 4, "rate_limited"),
    ],
    ids=[
        "exchange_expired",
        "exchange_throttled",
        "login_invalid",
        "login_throttled",
        "join_code_invalid",
        "join_code_throttled",
    ],
)
async def test_sign_in_failures_read_in_the_language_of_the_client(
    auth_manager: AuthenticationManager,
    command: str,
    args: tuple[str, ...],
    attempts: int,
    translation_key: str,
) -> None:
    """
    A failed sign-in sent over the websocket or HTTP API reads in the language of the client.

    :param command: The sign-in command of the authentication manager to call.
    :param args: The arguments of the failing call.
    :param attempts: How many times the call is made, the last result is checked.
    :param translation_key: The expected translation key of the failure.
    """
    translations = TranslationController(auth_manager.mass)
    translations._locales["nl"] = {f"common.errors.{translation_key}": "Vertaalde foutmelding"}
    for _ in range(attempts - 1):
        await getattr(auth_manager, command)(*args)
    failure = await getattr(auth_manager, command)(*args)
    assert isinstance(failure, AuthFailure)

    with _client_locale(translations, "nl"):
        websocket = json_loads(SuccessResultMessage(message_id="1", result=failure).to_json())
        http = json_loads(json_dumps(failure))

    expected = {
        "success": False,
        "error": "Vertaalde foutmelding",
        "translation_key": translation_key,
    }
    assert websocket["result"] == expected
    assert http == expected


async def test_sign_in_failure_args_fill_the_error_but_are_not_sent(
    auth_manager: AuthenticationManager, oauth_provider: MagicMock
) -> None:
    """The args of a failure fill the localized error, without a client the English is kept."""
    oauth_provider.complete_authorization = AsyncMock(
        side_effect=AuthenticationFailed(
            "Unknown or disabled user: bob",
            translation_key="unknown_or_disabled_user",
            translation_args=["bob"],
        )
    )
    pending = _start_app_sign_in(auth_manager)
    failure = await auth_manager.exchange_authorization_code(
        pending.state, "idp_code", CLIENT_VERIFIER
    )
    assert isinstance(failure, AuthFailure)
    translations = TranslationController(auth_manager.mass)
    translations._locales["nl"] = {
        "common.errors.unknown_or_disabled_user": "Onbekende of uitgeschakelde gebruiker: {0}"
    }

    with _client_locale(translations, "nl"):
        localized = failure.to_dict()

    assert localized == {
        "success": False,
        "error": "Onbekende of uitgeschakelde gebruiker: bob",
        "translation_key": "unknown_or_disabled_user",
    }
    assert failure.to_dict() == {
        "success": False,
        "error": "Unknown or disabled user: bob",
        "translation_key": "unknown_or_disabled_user",
    }


def _as_sent(result: dict[str, Any] | AuthFailure) -> dict[str, Any]:
    """
    Return the result of a sign-in command as the API sends it to a client.

    :param result: The result of the sign-in command.
    """
    return result.to_dict() if isinstance(result, AuthFailure) else result


async def _store_auth_schema_version(
    auth_manager: AuthenticationManager, version: str | None
) -> None:
    """Store the given value as schema version of the auth database."""
    await auth_manager.database.insert_or_replace(
        "settings", {"key": "schema_version", "value": version, "type": "int"}
    )
    await auth_manager.database.commit()


@contextmanager
def _client_locale(translations: TranslationController, locale: str) -> Iterator[None]:
    """
    Serialize API results in the given language, as for a client that set it.

    :param translations: The translation controller to resolve the strings with.
    :param locale: The language of the client.
    """
    token = TRANSLATION_RESOLVER.set(partial(translations.get_translation, locale=locale))
    try:
        yield
    finally:
        TRANSLATION_RESOLVER.reset(token)


def _start_app_sign_in(auth_manager: AuthenticationManager) -> PendingLogin:
    """
    Start a sign-in for the "oauth" provider that returns to the remote app.

    :param auth_manager: The authentication manager to start the sign-in on.
    """
    return auth_manager.pending_logins.start(
        "oauth",
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge=CLIENT_CHALLENGE,
        idp_code_verifier="idp_verifier",
    )


def _started_login(provider: MagicMock) -> PendingLogin:
    """
    Return the sign-in the stub login provider built its authorization URL for.

    :param provider: The stub login provider.
    """
    provider.build_authorization_url.assert_awaited_once()
    assert provider.build_authorization_url.await_args is not None
    pending: PendingLogin = provider.build_authorization_url.await_args.args[0]
    return pending


@contextmanager
def _webserver_urls(
    external_url: str | None, base_url: str = "http://192.168.1.10:8095"
) -> Iterator[None]:
    """
    Make the webserver report the given External URL and base URL.

    :param external_url: The External URL the webserver reports.
    :param base_url: The base URL the webserver reports.
    """
    with (
        patch.object(
            WebserverController,
            "base_url",
            new_callable=PropertyMock,
            return_value=base_url,
        ),
        patch.object(
            WebserverController,
            "external_url",
            new_callable=PropertyMock,
            return_value=external_url,
        ),
    ):
        yield


@contextmanager
def _remote_access_gateway(
    auth_manager: AuthenticationManager, connect_ip: str, sessions: set[str]
) -> Iterator[None]:
    """
    Run a stub remote access gateway that connects from the given address.

    :param auth_manager: The authentication manager whose webserver runs the gateway.
    :param connect_ip: The address the gateway dials its connections from.
    :param sessions: The ids of the live gateway sessions.
    """
    local_ws = MagicMock()
    local_ws.get_extra_info.side_effect = {"sockname": (connect_ip, CLIENT_PORT)}.get
    gateway = MagicMock(sessions=dict.fromkeys(sessions, MagicMock(local_ws=local_ws)))
    with patch.object(auth_manager.webserver.remote_access, "gateway", gateway):
        yield


@contextmanager
def _calling_client(
    auth_manager: AuthenticationManager, path: str, headers: dict[str, str], peer_ip: str
) -> Iterator[WebsocketClientHandler]:
    """
    Make the current command come in on a websocket connection with the given request.

    :param auth_manager: The authentication manager whose webserver holds the connection.
    :param path: The websocket request path.
    :param headers: The websocket request headers.
    :param peer_ip: The address the connection came from.
    """
    transport = MagicMock()
    transport.get_extra_info.side_effect = {"peername": (peer_ip, CLIENT_PORT)}.get
    request = make_mocked_request(
        "GET", path, headers=headers, app=web.Application(), transport=transport
    )
    client = WebsocketClientHandler(auth_manager.webserver, request)
    auth_manager.webserver.register_websocket_client(client)
    set_current_client_id(client.client_id)
    try:
        yield client
    finally:
        set_current_client_id(None)
        auth_manager.webserver.unregister_websocket_client(client)


async def test_create_user_with_api(auth_manager: AuthenticationManager) -> None:
    """
    Test creating user via API command.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create admin user and set as current
    admin = await auth_manager.create_user(username="apiadmin", role=UserRole.ADMIN)
    set_current_user(admin)

    # Create user via API
    user = await auth_manager.create_user_with_api(
        username="apiuser",
        password="password123",
        role="user",
        display_name="API User",
    )

    assert user is not None
    assert user.username == "apiuser"
    assert user.role == UserRole.USER
    assert user.display_name == "API User"


async def test_create_user_api_validation(auth_manager: AuthenticationManager) -> None:
    """
    Test validation in create_user_with_api.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="validadmin", role=UserRole.ADMIN)
    set_current_user(admin)

    # Test username too short
    with pytest.raises(InvalidDataError, match="Username must be at least 2 characters") as excinfo:
        await auth_manager.create_user_with_api(
            username="a",
            password="password123",
        )
    assert excinfo.value.translation_key == "username_too_short"

    # Test 2-character username is accepted (minimum allowed)
    user_2char = await auth_manager.create_user_with_api(
        username="ab",
        password="password123",
    )
    assert user_2char.username == "ab"

    # Test password too short
    with pytest.raises(InvalidDataError, match="Password must be at least 8 characters"):
        await auth_manager.create_user_with_api(
            username="validuser",
            password="short",
        )


async def test_create_user_api_refuses_taken_username(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that creating a user refuses a username another account has, also a disabled one."""
    admin = await auth_manager.create_user(username="takenadmin", role=UserRole.ADMIN)
    set_current_user(admin)
    await auth_manager.create_user_with_api(username="taken", password="password123")
    disabled = await auth_manager.create_user_with_api(username="gone", password="password123")
    await auth_manager.disable_user(disabled.user_id)

    for username in (" Taken ", "gone"):
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.create_user_with_api(username=username, password="password123")
        assert excinfo.value.translation_key == "username_taken"


async def test_update_user_profile_refuses_taken_username(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that renaming a user refuses a username another account has."""
    admin = await auth_manager.create_user(username="renameadmin", role=UserRole.ADMIN)
    set_current_user(admin)
    await auth_manager.create_user_with_api(username="taken", password="password123")
    user = await auth_manager.create_user_with_api(username="renamer", password="password123")

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_user_profile(
            user_id=user.user_id, username="Taken", role=UserRole.ADMIN
        )
    assert excinfo.value.translation_key == "username_taken"
    # the refused update leaves the other fields untouched
    unchanged = await auth_manager.get_user(user.user_id)
    assert unchanged is not None
    assert unchanged.role == UserRole.USER

    # the user's own name in another case is not taken
    renamed = await auth_manager.update_user_profile(user_id=user.user_id, username="Renamer")
    assert renamed.username == "renamer"


async def test_logout(auth_manager: AuthenticationManager) -> None:
    """
    Test logout functionality.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="logoutuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Logout Test", is_long_lived=False)

    # Set current user and token
    set_current_user(user)
    set_current_token(token)

    # Token should work before logout
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None

    # Logout
    await auth_manager.logout()

    # Token should not work after logout
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is None


async def test_token_sliding_expiration(auth_manager: AuthenticationManager) -> None:
    """
    Test that short-lived tokens auto-renew on use.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="slideuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Slide Test", is_long_lived=False)

    # Get initial expiration
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    initial_expires_at = token_row["expires_at"]

    # Use the token (authenticate)
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None

    # Check that expiration was updated
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    updated_expires_at = token_row["expires_at"]

    # Expiration should have been extended
    assert updated_expires_at != initial_expires_at


async def test_long_lived_token_no_auto_renewal(auth_manager: AuthenticationManager) -> None:
    """
    Test that long-lived tokens do NOT auto-renew on use.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="longuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Long Test", is_long_lived=True)

    # Get initial expiration
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    initial_expires_at = token_row["expires_at"]

    # Use the token (authenticate)
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None

    # Check that expiration was NOT updated
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    updated_expires_at = token_row["expires_at"]

    # Expiration should remain the same for long-lived tokens
    assert updated_expires_at == initial_expires_at


async def test_token_activity_write_throttled(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that rapid authentications persist the token activity only once.

    The HTTP API authenticates on every request; the activity timestamp must not be
    written to the database again while the stored one is still fresh.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    user = await auth_manager.create_user(username="throttleuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Throttle Test", is_long_lived=False)

    token_update_count = 0
    original_update = auth_manager.database.update

    async def counting_update(table: str, match: dict[str, Any], values: dict[str, Any]) -> None:
        nonlocal token_update_count
        if table == "auth_tokens":
            token_update_count += 1
        await original_update(table, match, values)

    monkeypatch.setattr(auth_manager.database, "update", counting_update)

    # Two rapid authentications: only the first persists the activity timestamp.
    assert await auth_manager.authenticate_with_token(token) is not None
    assert await auth_manager.authenticate_with_token(token) is not None
    assert token_update_count == 1


async def test_token_activity_write_resumes_after_interval(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that token activity is persisted again once the stored timestamp is stale.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="throttleresume", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Throttle Resume Test", is_long_lived=False)
    assert await auth_manager.authenticate_with_token(token) is not None

    # Age the stored activity timestamp (and sliding expiration) past the persist interval.
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    stale_time = utc() - TOKEN_ACTIVITY_PERSIST_INTERVAL - timedelta(minutes=5)
    stale_expires = stale_time + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_row["token_id"]},
        {"last_used_at": stale_time.isoformat(), "expires_at": stale_expires.isoformat()},
    )

    assert await auth_manager.authenticate_with_token(token) is not None

    # Both the activity timestamp and the sliding expiration must be persisted again.
    updated_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert updated_row is not None
    assert datetime.fromisoformat(updated_row["last_used_at"]) > stale_time
    assert datetime.fromisoformat(updated_row["expires_at"]) > stale_expires


async def test_revoked_token_rejected_within_throttle_window(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that revocation takes effect immediately while the activity write is throttled.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="throttlerevoke", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Throttle Revoke Test", is_long_lived=False)
    set_current_user(user)

    # First use persists a fresh activity timestamp (entering the throttle window).
    assert await auth_manager.authenticate_with_token(token) is not None

    token_id = await auth_manager.get_token_id_from_token(token)
    assert token_id is not None
    await auth_manager.revoke_token(token_id)

    # The throttle only affects the activity write, never the validation reads.
    assert await auth_manager.authenticate_with_token(token) is None


async def test_expired_token_rejected_despite_fresh_activity(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that expiry validation is not affected by a fresh activity timestamp.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="throttleexpired", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Throttle Expired Test", is_long_lived=False)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_row["token_id"]},
        {
            "expires_at": (utc() - timedelta(days=1)).isoformat(),
            "last_used_at": utc().isoformat(),
        },
    )

    assert await auth_manager.authenticate_with_token(token) is None


async def test_token_absolute_max_enforced_despite_fresh_activity(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the absolute lifetime cap is enforced even with a fresh activity timestamp.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="throttleabsmax", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Throttle Abs Max Test", is_long_lived=False)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    created_at = utc() - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION + 1)
    future_expires = utc() + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_row["token_id"]},
        {
            "created_at": created_at.isoformat(),
            "expires_at": future_expires.isoformat(),
            "last_used_at": utc().isoformat(),
        },
    )

    assert await auth_manager.authenticate_with_token(token) is None
    assert await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash}) is None


async def test_long_lived_token_default_is_one_year() -> None:
    """Test that the long-lived token default lifetime is 365 days."""
    assert TOKEN_LONG_LIVED_EXPIRATION == 365


async def test_token_absolute_max_lifetime(auth_manager: AuthenticationManager) -> None:
    """
    Test that a short-lived token past its absolute max lifetime cannot be renewed.

    The sliding window keeps a session alive on use, but a token created longer than
    the absolute maximum ago must be rejected regardless of the sliding expiration.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="absmaxuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "Abs Max Test", is_long_lived=False)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None

    # Created past the absolute max but with a future sliding expires_at, so only the cap can reject it.
    created_at = utc() - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION + 1)
    future_expires = utc() + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
    await auth_manager.database.update(
        "auth_tokens",
        {"token_id": token_row["token_id"]},
        {"created_at": created_at.isoformat(), "expires_at": future_expires.isoformat()},
    )

    # Token must be rejected and the row deleted.
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is None

    deleted_row = await auth_manager.database.get_row(
        "auth_tokens", {"token_id": token_row["token_id"]}
    )
    assert deleted_row is None


async def test_legacy_token_absolute_max_lifetime(auth_manager: AuthenticationManager) -> None:
    """
    Test that the absolute max lifetime is also enforced on the legacy hash-token path.

    Legacy (non-JWT) tokens authenticate via a hash lookup that shares the same cap logic,
    so a hash token created past the absolute maximum must be rejected and its row deleted.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="legacyabsmax", role=UserRole.USER)

    # A non-JWT token string forces the legacy hash-based lookup path.
    raw_token = "legacy-hash-token-absmax"
    token_id = "legacy-absmax-token-id"
    # Created past the absolute max but with a future sliding expires_at, so only the cap can reject it.
    created_at = utc() - timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION + 1)
    future_expires = utc() + timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)
    await auth_manager.database.insert(
        "auth_tokens",
        {
            "token_id": token_id,
            "user_id": user.user_id,
            "token_hash": hashlib.sha256(raw_token.encode()).hexdigest(),
            "name": "Legacy Abs Max Test",
            "created_at": created_at.isoformat(),
            "expires_at": future_expires.isoformat(),
            "is_long_lived": 0,
        },
    )

    # Token must be rejected and the row deleted.
    assert await auth_manager.authenticate_with_token(raw_token) is None
    assert await auth_manager.database.get_row("auth_tokens", {"token_id": token_id}) is None


async def test_revoke_tokens_for_user_persists(auth_manager: AuthenticationManager) -> None:
    """
    Test that revoke_tokens_for_user commits so the tokens no longer authenticate.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="guestrevoke", role=UserRole.GUEST)
    token = await auth_manager.create_token(user, "Guest Token", is_long_lived=False)

    # Token works before revocation
    assert await auth_manager.authenticate_with_token(token) is not None

    revoked = await auth_manager.revoke_tokens_for_user(user)
    assert revoked == 1

    # Reopen the raw connection to roll back any uncommitted tx: an uncommitted DELETE would resurrect the row.
    await auth_manager.database._db.close()
    await auth_manager.database.setup()

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    assert await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash}) is None
    assert await auth_manager.authenticate_with_token(token) is None


async def test_revoke_tokens_for_user_covers_more_than_the_row_limit(
    auth_manager: AuthenticationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test that revoking all tokens counts and clears them beyond the default row limit.

    :param auth_manager: AuthenticationManager instance.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    user = await auth_manager.create_user(username="manytokens", role=UserRole.USER)
    # deliberately above the default row limit of the database read helpers
    token_count = 550
    created_at = utc().isoformat()
    async with auth_manager.database.deferred_commit():
        for index in range(token_count):
            await auth_manager.database.insert(
                "auth_tokens",
                {
                    "token_id": f"token-{index}",
                    "user_id": user.user_id,
                    "token_hash": f"hash-{index}",
                    "name": "Test Token",
                    "created_at": created_at,
                },
            )

    disconnected: list[str] = []
    monkeypatch.setattr(
        auth_manager.webserver, "disconnect_websockets_for_user", disconnected.append
    )

    assert await auth_manager.revoke_tokens_for_user(user) == token_count
    assert disconnected == [user.user_id]
    assert await auth_manager.database.get_rows("auth_tokens", {"user_id": user.user_id}) == []


async def test_access_revoked_subscription_hears_a_tokenless_revocation(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that subscribers are notified even when the user has no tokens left.

    Credentials bound to a user's access can outlive its tokens (e.g. a guest token
    that expired on its own), so the withdrawal must reach subscribers regardless.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="guestnotify", role=UserRole.GUEST)
    seen: list[str] = []
    unsubscribe = auth_manager.subscribe_user_access_revoked(lambda u: seen.append(u.user_id))

    assert await auth_manager.revoke_tokens_for_user(user) == 0
    await asyncio.sleep(0)
    assert seen == [user.user_id]

    unsubscribe()
    await auth_manager.revoke_tokens_for_user(user)
    await asyncio.sleep(0)
    assert seen == [user.user_id]


async def test_access_revoked_subscription_hears_a_user_deletion(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that deleting a user announces the access withdrawal to subscribers.

    Deletion removes the tokens without revoke_tokens_for_user ever running, so it is
    a separate access-ending path that must reach subscribers itself.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="notifyadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="guestdeleted", role=UserRole.GUEST)
    seen: list[str] = []
    auth_manager.subscribe_user_access_revoked(lambda u: seen.append(u.user_id))

    set_current_user(admin)
    await auth_manager.delete_user(user.user_id)
    await asyncio.sleep(0)
    assert seen == [user.user_id]


async def test_access_revoked_subscription_hears_a_user_disable(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that disabling a user announces the access withdrawal to subscribers.

    A disabled account's tokens stop authenticating without any revocation running,
    so it is a separate access-ending path that must reach subscribers itself.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="disableadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="userdisabled", role=UserRole.USER)
    seen: list[str] = []
    auth_manager.subscribe_user_access_revoked(lambda u: seen.append(u.user_id))

    set_current_user(admin)
    await auth_manager.disable_user(user.user_id)
    await asyncio.sleep(0)
    assert seen == [user.user_id]


async def test_short_lived_jwt_exp_carries_absolute_max(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that a short-lived JWT's exp claim equals the absolute max lifetime.

    The database expires_at enforces the sliding idle window; an exp claim shorter
    than the absolute max would cut off active sessions before renewal can happen.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="jwtexpuser", role=UserRole.USER)
    token = await auth_manager.create_token(user, "JWT Exp Test", is_long_lived=False)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    created_at = datetime.fromisoformat(token_row["created_at"])

    payload = auth_manager.jwt_helper.decode_token(token, verify_exp=False)
    expected = created_at + timedelta(days=TOKEN_ABSOLUTE_MAX_EXPIRATION)
    assert payload["exp"] == int(expected.timestamp())

    # The database keeps the shorter sliding window as source of truth
    expires_at = datetime.fromisoformat(token_row["expires_at"])
    assert expires_at - created_at == timedelta(days=TOKEN_SHORT_LIVED_EXPIRATION)


async def test_guest_token_fixed_short_lifetime(auth_manager: AuthenticationManager) -> None:
    """
    Test that guest tokens get a short fixed lifetime and never renew on use.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="guestexpiry", role=UserRole.GUEST)
    token = await auth_manager.create_token(user, "Guest Session", is_long_lived=False)

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    token_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert token_row is not None
    created_at = datetime.fromisoformat(token_row["created_at"])
    expires_at = datetime.fromisoformat(token_row["expires_at"])
    assert expires_at - created_at == timedelta(days=TOKEN_GUEST_EXPIRATION)

    # The JWT exp claim must match the fixed window, not the absolute max
    payload = auth_manager.jwt_helper.decode_token(token, verify_exp=False)
    assert payload["exp"] == int(expires_at.timestamp())

    # Authenticating must not extend the expiration (no sliding window for guests)
    assert await auth_manager.authenticate_with_token(token) is not None
    updated_row = await auth_manager.database.get_row("auth_tokens", {"token_hash": token_hash})
    assert updated_row is not None
    assert updated_row["expires_at"] == token_row["expires_at"]


async def test_guest_cannot_create_long_lived_token(auth_manager: AuthenticationManager) -> None:
    """
    Test that a guest cannot create a long-lived token for their own account.

    :param auth_manager: AuthenticationManager instance.
    """
    guest = await auth_manager.create_user(username="guesttoken", role=UserRole.GUEST)
    set_current_user(guest)

    with pytest.raises(InsufficientPermissions):
        await auth_manager.create_long_lived_token("Guest Escalation")


async def test_no_long_lived_token_for_guest_account(auth_manager: AuthenticationManager) -> None:
    """
    Test that a long-lived token cannot be created for a guest account, even by an admin.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="tokenadmin", role=UserRole.ADMIN)
    guest = await auth_manager.create_user(username="guesttarget", role=UserRole.GUEST)
    set_current_user(admin)

    with pytest.raises(InsufficientPermissions):
        await auth_manager.create_long_lived_token("Guest Token", user_id=guest.user_id)


async def test_username_case_insensitive_creation(auth_manager: AuthenticationManager) -> None:
    """
    Test that usernames are normalized to lowercase on creation.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create user with mixed case username
    user = await auth_manager.create_user(
        username="TestUser",
        role=UserRole.USER,
        display_name="Test User",
    )

    # Username should be stored in lowercase
    assert user.username == "testuser"


async def test_username_case_insensitive_duplicate_prevention(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that duplicate usernames with different cases are prevented.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create user with lowercase username
    await auth_manager.create_user(username="admin", role=UserRole.USER)

    # Try to create user with same username but different case should fail
    # (SQLite UNIQUE constraint violation)
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
        await auth_manager.create_user(username="Admin", role=UserRole.USER)


async def test_username_case_insensitive_login(auth_manager: AuthenticationManager) -> None:
    """
    Test that login works with any case variation of username.

    :param auth_manager: AuthenticationManager instance.
    """
    builtin_provider = auth_manager.login_providers.get("builtin")
    assert builtin_provider is not None
    assert isinstance(builtin_provider, BuiltinLoginProvider)

    # Create user with lowercase username
    await builtin_provider.create_user_with_password(
        username="testadmin",
        password="SecurePassword123",
        role=UserRole.ADMIN,
    )

    # Test login with lowercase
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "testadmin", "password": "SecurePassword123"},
    )
    assert result.success is True
    assert result.user is not None
    assert result.user.username == "testadmin"

    # Test login with uppercase
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "TESTADMIN", "password": "SecurePassword123"},
    )
    assert result.success is True
    assert result.user is not None
    assert result.user.username == "testadmin"

    # Test login with mixed case
    result = await auth_manager.authenticate_with_credentials(
        "builtin",
        {"username": "TestAdmin", "password": "SecurePassword123"},
    )
    assert result.success is True
    assert result.user is not None
    assert result.user.username == "testadmin"


async def test_username_case_insensitive_lookup(auth_manager: AuthenticationManager) -> None:
    """
    Test that user lookup by username is case-insensitive.

    :param auth_manager: AuthenticationManager instance.
    """
    # Create user with lowercase username
    created_user = await auth_manager.create_user(username="lookupuser", role=UserRole.USER)

    # Lookup with lowercase
    user1 = await auth_manager.get_user_by_username("lookupuser")
    assert user1 is not None
    assert user1.user_id == created_user.user_id

    # Lookup with uppercase
    user2 = await auth_manager.get_user_by_username("LOOKUPUSER")
    assert user2 is not None
    assert user2.user_id == created_user.user_id

    # Lookup with mixed case
    user3 = await auth_manager.get_user_by_username("LookUpUser")
    assert user3 is not None
    assert user3.user_id == created_user.user_id


async def test_username_update_normalizes(auth_manager: AuthenticationManager) -> None:
    """
    Test that updating username normalizes it to lowercase.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="originaluser", role=UserRole.USER)

    # Update username with mixed case
    updated_user = await auth_manager.update_user(user, username="UpdatedUser")

    # Username should be normalized to lowercase
    assert updated_user is not None
    assert updated_user.username == "updateduser"


async def test_link_user_to_provider_idempotent(auth_manager: AuthenticationManager) -> None:
    """
    Test that linking user to provider is idempotent.

    This tests the fix for the bug where re-linking a user would cause
    IntegrityError due to UNIQUE constraint on (provider_type, provider_user_id).

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="hauser", role=UserRole.USER)

    # Link user to Home Assistant provider for the first time
    link1 = await auth_manager.link_user_to_provider(
        user,
        AuthProviderType.HOME_ASSISTANT,
        "ha_user_456",
    )

    assert link1 is not None
    assert link1.user_id == user.user_id
    assert link1.provider_type == AuthProviderType.HOME_ASSISTANT
    assert link1.provider_user_id == "ha_user_456"

    # Linking the same user again should return existing link without error
    link2 = await auth_manager.link_user_to_provider(
        user,
        AuthProviderType.HOME_ASSISTANT,
        "ha_user_456",
    )

    assert link2 is not None
    assert link2.link_id == link1.link_id  # Should be same link
    assert link2.user_id == user.user_id
    assert link2.provider_type == AuthProviderType.HOME_ASSISTANT
    assert link2.provider_user_id == "ha_user_456"


async def test_ingress_auth_existing_username(auth_manager: AuthenticationManager) -> None:
    """
    Test HA ingress auth when username exists but isn't linked to HA provider.

    This tests the scenario where a user is created during setup, and then
    tries to login via HA ingress with the same username.

    :param auth_manager: AuthenticationManager instance.
    """
    # Simulate user created during initial setup
    existing_user = await auth_manager.create_user(
        username="admin",
        role=UserRole.ADMIN,
        display_name="Admin User",
    )

    # Now simulate HA ingress trying to auto-create a user with same username
    # This should find the existing user and link it instead of creating new one
    user = await auth_manager.get_user_by_username("admin")
    assert user is not None
    assert user.user_id == existing_user.user_id

    # Link the existing user to HA provider (what ingress flow would do)
    link = await auth_manager.link_user_to_provider(
        user,
        AuthProviderType.HOME_ASSISTANT,
        "ha_admin_123",
    )

    assert link is not None
    assert link.user_id == existing_user.user_id

    # Verify we can retrieve user by provider link
    retrieved_user = await auth_manager.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT,
        "ha_admin_123",
    )

    assert retrieved_user is not None
    assert retrieved_user.user_id == existing_user.user_id
    assert retrieved_user.username == "admin"


# ==================== Join Code Tests ====================


async def test_generate_join_code(auth_manager: AuthenticationManager) -> None:
    """
    Test generating a join code for a user.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="joincodeuser", role=UserRole.GUEST)

    code, expires_at = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
        max_uses=0,
        device_name="Test Device",
    )

    assert code is not None
    assert len(code) == JOIN_CODE_LENGTH
    assert code.isalnum()
    assert expires_at is not None
    assert expires_at > utc()


async def test_get_join_code_expiry(auth_manager: AuthenticationManager) -> None:
    """
    Test looking up the expiry for a specific active join code.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="joinexpiryuser", role=UserRole.GUEST)

    code, expires_at = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )

    assert await auth_manager.get_join_code_expiry(code, user) == expires_at
    assert await auth_manager.get_join_code_expiry(code.lower(), user) == expires_at
    assert await auth_manager.get_join_code_expiry("BADCODE", user) is None


async def test_get_join_code_expiry_requires_matching_user(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that join code expiry lookup can be scoped to a specific user.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="joinexpiryowner", role=UserRole.GUEST)
    other_user = await auth_manager.create_user(
        username="joinexpiryother",
        role=UserRole.GUEST,
    )

    code, expires_at = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )

    assert await auth_manager.get_join_code_expiry(code, user) == expires_at
    assert await auth_manager.get_join_code_expiry(code) == expires_at
    assert await auth_manager.get_join_code_expiry(code, other_user) is None


async def test_get_join_code_expiry_expired(auth_manager: AuthenticationManager) -> None:
    """
    Test that expired join codes have no active expiry.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="joinexpiryexpired", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )
    code_row = await auth_manager.database.get_row("join_codes", {"code": code})
    assert code_row is not None

    past_time = utc() - timedelta(hours=1)
    await auth_manager.database.update(
        "join_codes",
        {"code_id": code_row["code_id"]},
        {"expires_at": past_time.isoformat()},
    )

    assert await auth_manager.get_join_code_expiry(code, user) is None


async def test_generate_join_code_non_guest_rejected(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that generating a join code for non-guest users is rejected.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="joinadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="joinuser", role=UserRole.USER)

    with pytest.raises(ValueError, match="guest accounts"):
        await auth_manager.generate_join_code(user=admin)

    with pytest.raises(ValueError, match="guest accounts"):
        await auth_manager.generate_join_code(user=user)


async def test_exchange_join_code(auth_manager: AuthenticationManager) -> None:
    """
    Test exchanging a valid join code for a JWT token.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="exchangeuser", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
        device_name="Exchange Test",
    )

    # Exchange code for token
    exchanged = await auth_manager._exchange_join_code(code)

    assert exchanged is not None
    token, _ = exchanged
    assert len(token) > 0

    # Verify token works for authentication
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None
    assert authenticated_user.user_id == user.user_id
    assert authenticated_user.username == user.username


async def test_exchange_join_code_case_insensitive(auth_manager: AuthenticationManager) -> None:
    """
    Test that join codes are case-insensitive.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="caseuser", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )

    # Exchange with lowercase version
    exchanged = await auth_manager._exchange_join_code(code.lower())
    assert exchanged is not None
    token, _ = exchanged

    # Verify token works
    authenticated_user = await auth_manager.authenticate_with_token(token)
    assert authenticated_user is not None
    assert authenticated_user.user_id == user.user_id


async def test_exchange_join_code_invalid(auth_manager: AuthenticationManager) -> None:
    """
    Test that invalid join codes are rejected.

    :param auth_manager: AuthenticationManager instance.
    """
    token = await auth_manager._exchange_join_code("INVALID")
    assert token is None


async def test_exchange_join_code_expired(auth_manager: AuthenticationManager) -> None:
    """
    Test that expired join codes are rejected.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="expiredcodeuser", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )

    # Manually expire the code by updating expires_at in database
    code_row = await auth_manager.database.get_row("join_codes", {"code": code})
    assert code_row is not None

    past_time = utc() - timedelta(hours=1)
    await auth_manager.database.update(
        "join_codes",
        {"code_id": code_row["code_id"]},
        {"expires_at": past_time.isoformat()},
    )

    # Try to exchange expired code
    token = await auth_manager._exchange_join_code(code)
    assert token is None


async def test_exchange_join_code_max_uses(auth_manager: AuthenticationManager) -> None:
    """
    Test that join codes respect max_uses limit.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="maxusesuser", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
        max_uses=2,  # Only allow 2 uses
    )

    # First use should succeed
    token1 = await auth_manager._exchange_join_code(code)
    assert token1 is not None

    # Second use should succeed
    token2 = await auth_manager._exchange_join_code(code)
    assert token2 is not None

    # Third use should fail (max_uses=2 exceeded)
    token3 = await auth_manager._exchange_join_code(code)
    assert token3 is None


async def test_exchange_join_code_unlimited_uses(auth_manager: AuthenticationManager) -> None:
    """
    Test that join codes with max_uses=0 have unlimited uses.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="unlimiteduser", role=UserRole.GUEST)

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
        max_uses=0,  # Unlimited
    )

    # Should be able to use multiple times
    for _ in range(5):
        token = await auth_manager._exchange_join_code(code)
        assert token is not None


async def test_revoke_join_codes_for_user(auth_manager: AuthenticationManager) -> None:
    """
    Test revoking join codes for a specific user.

    :param auth_manager: AuthenticationManager instance.
    """
    user1 = await auth_manager.create_user(username="revokeuser1", role=UserRole.GUEST)
    user2 = await auth_manager.create_user(username="revokeuser2", role=UserRole.GUEST)

    # Create codes for both users
    code1, _ = await auth_manager.generate_join_code(user=user1)
    code2, _ = await auth_manager.generate_join_code(user=user2)

    # Revoke codes for user1 only
    revoked_count = await auth_manager.revoke_join_codes(user1)
    assert revoked_count == 1

    # User1's code should no longer work
    token1 = await auth_manager._exchange_join_code(code1)
    assert token1 is None

    # User2's code should still work
    token2 = await auth_manager._exchange_join_code(code2)
    assert token2 is not None


@pytest.mark.parametrize("has_password", [True, False])
async def test_authenticate_with_join_code_api(
    auth_manager: AuthenticationManager, has_password: bool
) -> None:
    """
    Test the public API endpoint for join code authentication.

    :param auth_manager: AuthenticationManager instance.
    :param has_password: Whether the user of the join code has a password.
    """
    user = await auth_manager.create_user(
        username="apijoincodeuser",
        role=UserRole.GUEST,
        display_name="API Guest",
    )
    if has_password:
        await auth_manager.link_user_to_provider(user, AuthProviderType.BUILTIN, "password-hash")

    code, _ = await auth_manager.generate_join_code(
        user=user,
        expires_in_hours=24,
    )

    # Call the API endpoint
    result = _as_sent(await auth_manager.exchange_join_code(code))

    assert result["success"] is True
    assert "access_token" in result
    assert result["user"]["user_id"] == user.user_id
    assert result["user"]["username"] == user.username
    assert result["user"]["role"] == "guest"
    assert result["user"]["has_password"] is has_password


async def test_authenticate_with_join_code_api_invalid(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test the API endpoint with invalid join code.

    :param auth_manager: AuthenticationManager instance.
    """
    result = _as_sent(await auth_manager.exchange_join_code("BADCODE"))

    assert result["success"] is False
    assert "error" in result
    assert "access_token" not in result


async def test_list_join_codes(auth_manager: AuthenticationManager) -> None:
    """
    Test listing active join codes (admin only).

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="listcodesadmin", role=UserRole.ADMIN)
    guest1 = await auth_manager.create_user(username="listguest1", role=UserRole.GUEST)
    guest2 = await auth_manager.create_user(username="listguest2", role=UserRole.GUEST)
    set_current_user(admin)

    # Create codes for both guests
    await auth_manager.generate_join_code(user=guest1)
    await auth_manager.generate_join_code(user=guest2)

    # List all codes
    codes = await auth_manager.list_join_codes()
    assert len(codes) == 2

    # List codes for specific user
    codes = await auth_manager.list_join_codes(user_id=guest1.user_id)
    assert len(codes) == 1
    assert codes[0]["user_id"] == guest1.user_id


async def test_revoke_join_code_api(auth_manager: AuthenticationManager) -> None:
    """
    Test revoking a specific join code by code_id (admin only).

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="revokecodeadmin", role=UserRole.ADMIN)
    guest = await auth_manager.create_user(username="revokeguest", role=UserRole.GUEST)
    set_current_user(admin)

    code, _ = await auth_manager.generate_join_code(user=guest)

    # Get the code_id from the database
    codes = await auth_manager.list_join_codes(user_id=guest.user_id)
    assert len(codes) == 1
    code_id = codes[0]["code_id"]

    # Revoke the specific code
    await auth_manager.revoke_join_code(code_id)

    # Code should no longer work
    token = await auth_manager._exchange_join_code(code)
    assert token is None

    # List should be empty
    codes = await auth_manager.list_join_codes(user_id=guest.user_id)
    assert len(codes) == 0


async def test_revoke_join_code_api_not_found(auth_manager: AuthenticationManager) -> None:
    """
    Test revoking a non-existent join code raises error.

    :param auth_manager: AuthenticationManager instance.
    """
    admin = await auth_manager.create_user(username="revokenotfound", role=UserRole.ADMIN)
    set_current_user(admin)

    with pytest.raises(InvalidDataError, match="Join code not found"):
        await auth_manager.revoke_join_code("nonexistent-code-id")


async def test_impersonated_user_context_manager(auth_manager: AuthenticationManager) -> None:
    """Test the ImpersonatedUser context manager."""
    admin_user = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    standard_user_a = await auth_manager.create_user(username="user_a", role=UserRole.USER)
    standard_user_b = await auth_manager.create_user(username="user_b", role=UserRole.USER)
    service_user = await auth_manager.create_user(username="service", role=UserRole.SERVICE)

    # non-authenticated user must raise
    set_current_user(None)
    with pytest.raises(InsufficientPermissions):
        async with ImpersonatedUser(auth_manager.mass, "user_a"):
            ...
    # impersonation attempt without the users.impersonate scope must raise
    set_current_user(standard_user_a)
    with pytest.raises(InsufficientPermissions):
        async with ImpersonatedUser(auth_manager.mass, "admin"):
            ...
    # invalid username must raise
    set_current_user(admin_user)
    with pytest.raises(UserNotFoundError):
        async with ImpersonatedUser(auth_manager.mass, "wrong_username"):
            ...

    # verify that a standard user may impersonate itself (by username or user_id)
    set_current_user(standard_user_a)
    set_impersonated_user(None)
    async with ImpersonatedUser(auth_manager.mass, "user_a"):
        assert get_current_user() == standard_user_a
    async with ImpersonatedUser(auth_manager.mass, standard_user_a.user_id):
        assert get_current_user() == standard_user_a
    # passing None is a no-op which preserves any active impersonation
    set_impersonated_user(standard_user_b)
    async with ImpersonatedUser(auth_manager.mass, None):
        assert get_current_user() == standard_user_b
    assert get_current_user() == standard_user_b

    # verify that an admin user may impersonate another user
    set_current_user(admin_user)

    set_impersonated_user(None)  # non-nested use
    assert get_current_user() == admin_user
    async with ImpersonatedUser(auth_manager.mass, "user_a"):
        assert get_current_user() == standard_user_a
    assert get_current_user() == admin_user

    set_impersonated_user(standard_user_b)  # nested use
    async with ImpersonatedUser(auth_manager.mass, "user_a"):
        assert get_current_user() == standard_user_a
    assert get_current_user() == standard_user_b

    # verify that a service user may impersonate another user (users.impersonate scope)
    set_current_user(service_user)
    set_impersonated_user(None)
    assert has_scope(service_user, Scope.USERS_IMPERSONATE)
    async with ImpersonatedUser(auth_manager.mass, "user_a"):
        assert get_current_user() == standard_user_a
    assert get_current_user() == service_user


async def test_impersonated_user_anonymous_playback_is_noop(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify an unauthenticated call without a username is a no-op.

    Regression: play_media wraps every call in ImpersonatedUser, so protocol/hardware
    triggered playback (presets, Spotify Connect, ...) - which has no authenticated user
    and passes no username - must not raise.
    """
    set_current_user(None)
    set_impersonated_user(None)
    async with ImpersonatedUser(auth_manager.mass, None):
        assert get_current_user() is None
    assert get_current_user() is None

    # an unauthenticated caller may still not impersonate another user
    with pytest.raises(InsufficientPermissions):
        async with ImpersonatedUser(auth_manager.mass, "user_a"):
            ...


async def test_join_code_length_at_least_12() -> None:
    """Verify join codes are long enough to resist brute force (security finding 7.3.2)."""
    assert JOIN_CODE_LENGTH >= 12


async def test_exchange_join_code_rate_limited(auth_manager: AuthenticationManager) -> None:
    """
    Verify repeated failed join code exchanges get throttled (security finding 7.3.2).

    :param auth_manager: AuthenticationManager instance.
    """
    # Three failures trip the progressive delay threshold.
    for _ in range(3):
        result = _as_sent(await auth_manager.exchange_join_code("WRONGCODE123"))
        assert result["success"] is False

    # The next attempt must be rejected for rate limiting, not just "invalid".
    result = _as_sent(await auth_manager.exchange_join_code("WRONGCODE123"))
    assert result["success"] is False
    assert "too many" in result["error"].lower()


async def test_exchange_join_code_rate_limit_concurrent_burst(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify concurrent failed exchanges cannot race past the rate limiter.

    Without serialization, parallel requests all pass the rate limit check
    before any of them records a failure, allowing brute-force bursts.

    :param auth_manager: AuthenticationManager instance.
    """
    results = [
        _as_sent(result)
        for result in await asyncio.gather(
            *(auth_manager.exchange_join_code("WRONGCODE123") for _ in range(10))
        )
    ]

    assert all(result["success"] is False for result in results)
    # Only the first 3 attempts may reach the actual code check; the rest must be throttled.
    invalid_count = sum(1 for result in results if "invalid" in result["error"].lower())
    throttled_count = sum(1 for result in results if "too many" in result["error"].lower())
    assert invalid_count == 3
    assert throttled_count == 7


async def test_exchange_join_code_success_does_not_reset_rate_limit(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify a successful exchange does not clear the shared failed-attempt counter.

    Callers without a connection identity share one bucket, so clearing it on success
    would let an attacker holding any valid code reset the counter for everyone.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="norstuser", role=UserRole.GUEST)
    code, _ = await auth_manager.generate_join_code(user=user, expires_in_hours=24, max_uses=0)

    # A couple of failures, still below the throttle threshold.
    for _ in range(2):
        assert (_as_sent(await auth_manager.exchange_join_code("NOPE12345678")))["success"] is False

    # A valid exchange still succeeds but must not wipe the counter.
    assert (_as_sent(await auth_manager.exchange_join_code(code)))["success"] is True

    # The third failure trips the threshold, throttling further attempts.
    assert (_as_sent(await auth_manager.exchange_join_code("NOPE12345678")))["success"] is False
    result = _as_sent(await auth_manager.exchange_join_code(code))
    assert result["success"] is False
    assert "too many" in result["error"].lower()


async def test_exchange_join_code_rate_limit_is_per_connection(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify one throttled client does not lock out the other clients.

    At a party every guest exchanges a join code over their own connection, so a guest
    re-scanning an expired QR code must only ever throttle their own connection.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="partyguest", role=UserRole.GUEST)
    code, _ = await auth_manager.generate_join_code(user=user, expires_in_hours=24, max_uses=0)

    # One guest burns through the progressive delay threshold with a stale code.
    set_current_client_id("connection-a")
    for _ in range(3):
        assert (_as_sent(await auth_manager.exchange_join_code("EXPIRED12345")))["success"] is False
    result = _as_sent(await auth_manager.exchange_join_code("EXPIRED12345"))
    assert "too many" in result["error"].lower()

    # A second guest is unaffected, both for a bad code and for a valid one.
    set_current_client_id("connection-b")
    result = _as_sent(await auth_manager.exchange_join_code("EXPIRED12345"))
    assert "invalid" in result["error"].lower()
    assert (_as_sent(await auth_manager.exchange_join_code(code)))["success"] is True


async def test_exchange_join_code_success_clears_connection_rate_limit(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify a successful exchange clears the counter of that connection only.

    A per-connection counter can only be cleared by the connection that filled it, so a
    valid code holder cannot lift the throttle for anyone else.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="clearingguest", role=UserRole.GUEST)
    code, _ = await auth_manager.generate_join_code(user=user, expires_in_hours=24, max_uses=0)

    set_current_client_id("connection-c")
    for _ in range(2):
        assert (_as_sent(await auth_manager.exchange_join_code("MISTYPED1234")))["success"] is False

    assert (_as_sent(await auth_manager.exchange_join_code(code)))["success"] is True

    # Without the reset, the fourth failure overall would trip the threshold.
    for _ in range(2):
        result = _as_sent(await auth_manager.exchange_join_code("MISTYPED1234"))
        assert "invalid" in result["error"].lower()

    # The shared bucket of connection-less callers is untouched by all of this.
    set_current_client_id(None)
    result = _as_sent(await auth_manager.exchange_join_code("MISTYPED1234"))
    assert "invalid" in result["error"].lower()


async def test_exchange_join_code_global_ceiling_throttles_every_client(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify the server-wide ceiling still backstops the per-connection counters.

    A client can open a fresh connection (and thus a fresh counter) at will, so the
    ceiling is what bounds sustained abuse.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="ceilingguest", role=UserRole.GUEST)
    code, _ = await auth_manager.generate_join_code(user=user, expires_in_hours=24, max_uses=0)

    for _ in range(JOIN_CODE_GLOBAL_FAILURE_CEILING):
        await auth_manager._join_code_global_rate_limiter.record_failed_attempt(
            JOIN_CODE_GLOBAL_RATE_LIMIT_KEY
        )

    # An untouched connection is throttled, even when it presents a valid code.
    set_current_client_id("connection-never-seen-before")
    result = _as_sent(await auth_manager.exchange_join_code(code))
    assert result["success"] is False
    assert "too many" in result["error"].lower()


async def test_exchange_join_code_rate_limit_falls_back_to_peer_address(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Verify stateless API callers are told apart by the address they connect from.

    The login page exchanges join codes over the JSON RPC endpoint, which carries no
    connection identity, so without this every such caller would share one bucket.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(username="httpguest", role=UserRole.GUEST)
    code, _ = await auth_manager.generate_join_code(user=user, expires_in_hours=24, max_uses=0)

    set_current_peer_address("192.0.2.10")
    for _ in range(3):
        assert (_as_sent(await auth_manager.exchange_join_code("EXPIRED12345")))["success"] is False
    assert (
        "too many"
        in (_as_sent(await auth_manager.exchange_join_code("EXPIRED12345")))["error"].lower()
    )

    # A caller from another address is unaffected.
    set_current_peer_address("192.0.2.11")
    assert (_as_sent(await auth_manager.exchange_join_code(code)))["success"] is True

    # An address can be shared by everyone behind a proxy, so success must not clear it.
    set_current_peer_address("192.0.2.10")
    assert "too many" in (_as_sent(await auth_manager.exchange_join_code(code)))["error"].lower()

    # A websocket client id always wins over the peer address.
    set_current_client_id("connection-e")
    assert (_as_sent(await auth_manager.exchange_join_code(code)))["success"] is True


def test_mask_join_code() -> None:
    """Verify the log mask keeps a correlatable prefix but no usable code."""
    assert _mask_join_code("abcdefghjklm") == "ABCD********"
    assert _mask_join_code("abc") == "ABC"


async def test_exchange_join_code_logs_identify_the_caller(
    auth_manager: AuthenticationManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verify a support log can tell a rejected code apart from a throttled client.

    :param auth_manager: AuthenticationManager instance.
    :param caplog: Log capture fixture.
    """
    set_current_client_id("connection-d")
    for _ in range(3):
        await auth_manager.exchange_join_code("MISTYPED1234")
    rejections = [record.getMessage() for record in caplog.records if "rejected" in record.message]
    assert len(rejections) == 3
    assert "client=connection-d" in rejections[0]
    # the attempted code is only ever logged masked
    assert "code=MIST********" in rejections[0]
    assert "MISTYPED1234" not in rejections[0]

    caplog.clear()
    await auth_manager.exchange_join_code("MISTYPED1234")
    throttles = [record.getMessage() for record in caplog.records if "throttled" in record.message]
    assert len(throttles) == 1
    assert "throttled by the client limit" in throttles[0]
    assert "client=connection-d" in throttles[0]
    assert "client_failures=3" in throttles[0]
    assert "server_failures=3" in throttles[0]


async def test_login_rate_limiter_default_tiers() -> None:
    """Verify the default progressive delays escalate with the failed attempt count."""
    limiter = LoginRateLimiter()

    assert limiter.get_attempt_count("bob") == 0
    for expected_count, expected_delay in ((2, 0), (3, 30), (6, 60), (10, 120), (15, 300)):
        while limiter.get_attempt_count("bob") < expected_count:
            await limiter.record_failed_attempt("bob")
        assert limiter.get_delay("bob") == expected_delay

    await limiter.clear_attempts("bob")
    assert limiter.get_attempt_count("bob") == 0
    assert limiter.get_delay("bob") == 0


async def test_login_rate_limiter_custom_tiers() -> None:
    """Verify a limiter can be configured with its own threshold and delay."""
    limiter = LoginRateLimiter(delay_tiers=((3, 60),))

    for _ in range(2):
        await limiter.record_failed_attempt("key")
    assert await limiter.check_rate_limit("key") == (True, 0)

    await limiter.record_failed_attempt("key")
    allowed, remaining_delay = await limiter.check_rate_limit("key")
    assert allowed is False
    assert 0 < remaining_delay <= 60


async def test_login_rate_limiter_drops_attempts_outside_window() -> None:
    """Verify attempts older than the tracking window stop counting."""
    limiter = LoginRateLimiter(tracking_window=timedelta(seconds=0))

    await limiter.record_failed_attempt("key")
    assert limiter.get_attempt_count("key") == 0


async def test_login_rate_limiter_prunes_expired_keys() -> None:
    """
    Verify expired keys do not pile up when they are never used again.

    Keys are one-off by nature (a connection that gives up, a made-up username), so
    without the sweep the bookkeeping would grow for as long as the server runs.
    """
    limiter = LoginRateLimiter(tracking_window=timedelta(seconds=0))

    for index in range(PRUNE_THRESHOLD + 1):
        await limiter.record_failed_attempt(f"key{index}")

    # Every attempt is already outside this limiter's window, so the sweep drops them all.
    assert len(limiter._failed_attempts) == 0

    live = LoginRateLimiter()
    for index in range(PRUNE_THRESHOLD + 1):
        await live.record_failed_attempt(f"key{index}")

    # Attempts inside the tracking window are never swept away.
    assert len(live._failed_attempts) == PRUNE_THRESHOLD + 1


async def test_resolve_command_impersonation(auth_manager: AuthenticationManager) -> None:
    """Test resolving the impersonation argument of an incoming API command."""
    admin_user = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    standard_user = await auth_manager.create_user(username="user_a", role=UserRole.USER)
    set_current_user(admin_user)
    set_impersonated_user(None)

    # no user argument present is a no-op and leaves other args untouched
    args: dict[str, object] = {"queue_id": "abc"}
    assert await resolve_command_impersonation(auth_manager.mass, args) is None
    assert args == {"queue_id": "abc"}

    # an empty string is deliberately treated as "no impersonation requested"
    # (optional fields in automations/scripts commonly template to an empty string)
    args = {"queue_id": "abc", "user": ""}
    assert await resolve_command_impersonation(auth_manager.mass, args) is None
    assert args == {"queue_id": "abc"}

    # the user argument is popped and resolved (by username)
    args = {"queue_id": "abc", "user": "user_a"}
    resolved = await resolve_command_impersonation(auth_manager.mass, args)
    assert resolved == standard_user
    assert args == {"queue_id": "abc"}

    # the user argument is also resolved by user_id
    args = {"user": standard_user.user_id}
    resolved = await resolve_command_impersonation(auth_manager.mass, args)
    assert resolved == standard_user

    # username is accepted as (deprecated) alias for user
    args = {"username": "user_a"}
    resolved = await resolve_command_impersonation(auth_manager.mass, args)
    assert resolved == standard_user
    assert args == {}

    # the dict form with the builtin provider is equivalent to the plain string form
    args = {"user": {"provider": "builtin", "user_id": "user_a"}}
    resolved = await resolve_command_impersonation(auth_manager.mass, args)
    assert resolved == standard_user

    # user wins over the deprecated username alias, both are popped
    args = {"user": "user_a", "username": "admin"}
    assert await resolve_command_impersonation(auth_manager.mass, args) == standard_user
    assert args == {}

    # a disabled user can not be impersonated
    await auth_manager.disable_user(standard_user.user_id)
    with pytest.raises(UserNotFoundError):
        await resolve_command_impersonation(auth_manager.mass, {"user": "user_a"})
    await auth_manager.enable_user(standard_user.user_id)

    # a caller without the users.impersonate scope may not impersonate another user
    set_current_user(standard_user)
    with pytest.raises(InsufficientPermissions):
        await resolve_command_impersonation(auth_manager.mass, {"user": "admin"})


async def test_resolve_command_impersonation_provider_link(
    auth_manager: AuthenticationManager,
) -> None:
    """Test resolving the dict form of the user argument by provider link."""
    service_user = await auth_manager.create_user(username="ha_service", role=UserRole.SERVICE)
    linked_user = await auth_manager.create_user(username="linked", role=UserRole.USER)
    await auth_manager.link_user_to_provider(
        linked_user, AuthProviderType.HOME_ASSISTANT, "ha-user-1"
    )
    set_current_user(service_user)
    set_impersonated_user(None)

    # a linked HA user resolves to the mapped MA user and pops the argument
    args: dict[str, object] = {
        "queue_id": "abc",
        "user": {"provider": "homeassistant", "user_id": "ha-user-1"},
    }
    resolved = await resolve_command_impersonation(auth_manager.mass, args)
    assert resolved == linked_user
    assert args == {"queue_id": "abc"}

    # an unknown user is an error by default (required defaults to true)...
    args = {"user": {"provider": "homeassistant", "user_id": "ha-user-unknown"}}
    with pytest.raises(UserNotFoundError):
        await resolve_command_impersonation(auth_manager.mass, args)

    # ...but softly resolves to None (no impersonation) when not required
    args = {"user": {"provider": "homeassistant", "user_id": "ha-user-unknown", "required": False}}
    assert await resolve_command_impersonation(auth_manager.mass, args) is None
    assert args == {}

    # required also applies to the builtin provider
    args = {"user": {"provider": "builtin", "user_id": "nobody", "required": False}}
    assert await resolve_command_impersonation(auth_manager.mass, args) is None
    args = {"user": {"provider": "builtin", "user_id": "nobody"}}
    with pytest.raises(UserNotFoundError):
        await resolve_command_impersonation(auth_manager.mass, args)

    # a malformed dict form is rejected (unknown provider, missing user_id, non-bool required);
    # notably an unknown provider must not fall back to builtin (enum coercion default)
    for malformed in (
        {"provider": "nonsense", "user_id": "ha-user-1"},
        {"provider": None, "user_id": "ha-user-1"},
        {"user_id": "ha-user-1"},
        {"provider": "homeassistant"},
        {"provider": "homeassistant", "user_id": ""},
        {"provider": "homeassistant", "user_id": "ha-user-1", "required": "yes"},
    ):
        with pytest.raises(InvalidDataError):
            await resolve_command_impersonation(auth_manager.mass, {"user": malformed})

    # an empty dict is treated as "no impersonation requested"
    assert await resolve_command_impersonation(auth_manager.mass, {"user": {}}) is None

    # resolving another user by provider link requires the users.impersonate scope
    standard_user = await auth_manager.create_user(username="plain", role=UserRole.USER)
    set_current_user(standard_user)
    with pytest.raises(InsufficientPermissions):
        await resolve_command_impersonation(
            auth_manager.mass, {"user": {"provider": "homeassistant", "user_id": "ha-user-1"}}
        )


async def test_resolve_command_impersonation_checks_the_target_scope(
    auth_manager: AuthenticationManager,
) -> None:
    """The impersonated user must hold the command's scope, as impersonation grants nothing."""
    service_user = await auth_manager.create_user(username="ha_service", role=UserRole.SERVICE)
    guest_user = await auth_manager.create_user(username="guest", role=UserRole.GUEST)
    set_current_user(service_user)
    set_impersonated_user(None)
    mass = auth_manager.mass

    # a guest holds library.read, and one scope of a tuple suffices like for the caller
    assert await resolve_command_impersonation(mass, {"user": "guest"}, Scope.LIBRARY_READ)
    assert await resolve_command_impersonation(
        mass, {"user": "guest"}, (Scope.LIBRARY_WRITE, Scope.LIBRARY_READ)
    )
    # a command without a required scope checks nothing
    assert await resolve_command_impersonation(mass, {"user": "guest"}) == guest_user

    # the service caller holds library.write, the guest it acts for does not
    with pytest.raises(InsufficientPermissions, match="impersonated user lacks"):
        await resolve_command_impersonation(mass, {"user": "guest"}, Scope.LIBRARY_WRITE)


def test_has_scope() -> None:
    """Test the scope check for each of the builtin user roles."""

    def _user(role: str) -> User:
        return User(user_id="abc123", username="testuser", role=role)

    # admin has all scopes through the wildcard
    assert has_scope(_user(UserRole.ADMIN), Scope.CONFIG_CORE_WRITE)
    assert has_scope(_user(UserRole.ADMIN), Scope.LIBRARY_MANAGE)
    # regular user
    assert has_scope(_user(UserRole.USER), Scope.LIBRARY_WRITE)
    assert has_scope(_user(UserRole.USER), Scope.CONFIG_CORE_READ)
    assert not has_scope(_user(UserRole.USER), Scope.CONFIG_CORE_WRITE)
    assert not has_scope(_user(UserRole.USER), Scope.USERS_IMPERSONATE)
    # guest
    assert has_scope(_user(UserRole.GUEST), Scope.LIBRARY_READ)
    assert not has_scope(_user(UserRole.GUEST), Scope.LIBRARY_WRITE)
    assert not has_scope(_user(UserRole.GUEST), Scope.CONFIG_CORE_READ)
    # service
    assert has_scope(_user(UserRole.SERVICE), Scope.USERS_IMPERSONATE)
    assert has_scope(_user(UserRole.SERVICE), Scope.USERS_READ)
    assert has_scope(_user(UserRole.SERVICE), Scope.CONFIG_PLAYERS_WRITE)
    assert not has_scope(_user(UserRole.SERVICE), Scope.CONFIG_CORE_WRITE)
    # reading user accounts does not imply managing them
    assert not has_scope(_user(UserRole.SERVICE), Scope.USERS_MANAGE)
    # an unknown (custom) role id is fail-closed and grants no scopes at all
    assert not has_scope(_user("some_future_role"), Scope.LIBRARY_READ)


async def test_homeassistant_system_user_may_read_users(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that the Home Assistant integration may list users to resolve the calling user.

    :param auth_manager: AuthenticationManager instance.
    """
    system_user = await auth_manager.get_homeassistant_system_user()
    standard_user = await auth_manager.create_user(username="user_a", role=UserRole.USER)
    guest_user = await auth_manager.create_user(username="guest_a", role=UserRole.GUEST)
    for command in (AuthenticationManager.list_users, AuthenticationManager.get_user_info):
        assert getattr(command, "api_required_scope", None) is Scope.USERS_READ
    assert has_scope(system_user, Scope.USERS_READ)
    # reading user accounts remains off limits for regular users and guests
    assert not has_scope(standard_user, Scope.USERS_READ)
    assert not has_scope(guest_user, Scope.USERS_READ)


async def test_homeassistant_system_user_has_service_role(
    auth_manager: AuthenticationManager,
) -> None:
    """Test that the Home Assistant system user is created with the service role."""
    system_user = await auth_manager.get_homeassistant_system_user()
    assert system_user.role == UserRole.SERVICE

    # a pre-existing system user with the old user role is migrated to service
    await auth_manager.database.update(
        "users", {"user_id": system_user.user_id}, {"role": UserRole.USER.value}
    )
    await auth_manager._migrate_system_user_role()
    migrated_user = await auth_manager.get_user(system_user.user_id)
    assert migrated_user is not None
    assert migrated_user.role == UserRole.SERVICE


async def _get_filters(
    auth_manager: AuthenticationManager, user_id: str
) -> tuple[list[str], list[str]]:
    """Read the raw provider and player filter of the given user from the database."""
    row = await auth_manager.database.get_row("users", {"user_id": user_id})
    assert row is not None
    return json_loads(row["provider_filter"]), json_loads(row["player_filter"])


async def _create_ws_client(mass: MusicAssistant, user_id: str) -> WebsocketClientHandler:
    """
    Register a live websocket session authenticated as the given user.

    :param mass: MusicAssistant instance whose webserver tracks the session.
    :param user_id: Id of the user the session authenticated as.
    """
    user = await mass.webserver.auth.get_user(user_id)
    assert user is not None
    request = make_mocked_request("GET", "/ws", app=web.Application())
    client = WebsocketClientHandler(mass.webserver, request)
    client._authenticated_user = user
    mass.webserver.register_websocket_client(client)
    return client


async def test_remove_from_user_filters(auth_manager: AuthenticationManager) -> None:
    """
    Test that a removed player is stripped from the access filters of all users.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="restricted",
        player_filter=["player_gone", "player_live"],
    )
    unrestricted = await auth_manager.create_user(username="unrestricted")

    await auth_manager.remove_from_user_filters(player_ids=["player_gone"])

    _, player_filter = await _get_filters(auth_manager, user.user_id)
    assert player_filter == ["player_live"]
    # a user without restrictions must stay unrestricted
    assert await _get_filters(auth_manager, unrestricted.user_id) == ([], [])


async def test_remove_from_user_filters_lifts_restriction(
    auth_manager: AuthenticationManager, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Test that a user whose filter loses its last entry ends up unrestricted.

    :param auth_manager: AuthenticationManager instance.
    :param caplog: Pytest log capture fixture.
    """
    user = await auth_manager.create_user(username="onlykitchen", player_filter=["player_gone"])

    with caplog.at_level(logging.WARNING):
        await auth_manager.remove_from_user_filters(player_ids=["player_gone"])

    _, player_filter = await _get_filters(auth_manager, user.user_id)
    assert player_filter == []
    assert "no longer restricted" in caplog.text


async def test_remove_from_user_filters_in_parallel(auth_manager: AuthenticationManager) -> None:
    """
    Test that removals running at the same time do not undo each other.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="twoplayers", player_filter=["player_one", "player_two"]
    )

    # removing a player provider wipes the config of each of its players on its own
    await asyncio.gather(
        auth_manager.remove_from_user_filters(player_ids=["player_one"]),
        auth_manager.remove_from_user_filters(player_ids=["player_two"]),
    )

    assert await _get_filters(auth_manager, user.user_id) == ([], [])


async def test_update_user_filters_updates_live_sessions(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that an admin restricting a user takes effect on their connected sessions.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    user = await auth_manager.create_user(username="unrestricted")
    session = await _create_ws_client(mass_minimal, user.user_id)

    await auth_manager.update_user_filters(user, ["kitchen"])

    assert session.authenticated_user is not None
    assert session.authenticated_user.player_filter == ["kitchen"]


async def test_replace_player_in_user_filters(auth_manager: AuthenticationManager) -> None:
    """
    Test that a replaced player is swapped for its replacement in the access filters.

    :param auth_manager: AuthenticationManager instance.
    """
    only_wrapper = await auth_manager.create_user(username="onlywrapper", player_filter=["up_old"])
    both = await auth_manager.create_user(
        username="both", player_filter=["up_old", "sonos_1", "kitchen"]
    )
    unrestricted = await auth_manager.create_user(username="unrestricted")

    await auth_manager.replace_player_in_user_filters(
        "up_old", "sonos_1", removed_player_ids=["up_old"]
    )

    # a user restricted to the replaced player must follow it instead of losing the restriction
    assert (await _get_filters(auth_manager, only_wrapper.user_id))[1] == ["sonos_1"]
    # a user that already had access to both must not end up with the replacement twice
    assert (await _get_filters(auth_manager, both.user_id))[1] == ["sonos_1", "kitchen"]
    assert await _get_filters(auth_manager, unrestricted.user_id) == ([], [])


async def test_replace_player_in_user_filters_drops_removed_players(
    auth_manager: AuthenticationManager,
) -> None:
    """
    Test that players removed along with the replaced one are still dropped.

    :param auth_manager: AuthenticationManager instance.
    """
    user = await auth_manager.create_user(
        username="restricted", player_filter=["up_old", "up_old_airplay", "kitchen"]
    )

    await auth_manager.replace_player_in_user_filters(
        "up_old", "sonos_1", removed_player_ids=["up_old", "up_old_airplay"]
    )

    assert (await _get_filters(auth_manager, user.user_id))[1] == ["sonos_1", "kitchen"]


async def test_user_filter_removal_updates_live_sessions(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that a filter removal is applied to the sessions that are already connected.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    user = await auth_manager.create_user(
        username="restricted",
        player_filter=["player_gone", "player_live"],
    )
    bystander = await auth_manager.create_user(username="bystander", player_filter=["player_other"])
    session = await _create_ws_client(mass_minimal, user.user_id)
    bystander_session = await _create_ws_client(mass_minimal, bystander.user_id)

    await auth_manager.remove_from_user_filters(player_ids=["player_gone"])

    assert session.authenticated_user is not None
    assert session.authenticated_user.player_filter == ["player_live"]
    # a session of another user must keep its own filters
    assert bystander_session.authenticated_user is not None
    assert bystander_session.authenticated_user.player_filter == ["player_other"]


async def test_replace_player_in_user_filters_updates_live_sessions(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that a replacement is applied to the sessions that are already connected.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    user = await auth_manager.create_user(username="onlywrapper", player_filter=["up_old"])
    session = await _create_ws_client(mass_minimal, user.user_id)

    await auth_manager.replace_player_in_user_filters(
        "up_old", "sonos_1", removed_player_ids=["up_old"]
    )

    assert session.authenticated_user is not None
    assert session.authenticated_user.player_filter == ["sonos_1"]


async def test_update_user_profile_updates_own_live_session(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that auth/me on a live session returns the profile the user just saved.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    user = await auth_manager.create_user(username="selfeditor")
    session = await _create_ws_client(mass_minimal, user.user_id)
    set_current_user(session.authenticated_user)

    await auth_manager.update_user_profile(
        display_name="Self Editor", preferences={"onboarding": {"intent": "listen"}}
    )

    set_current_user(session.authenticated_user)
    me = await auth_manager.get_current_user_info()
    assert me.display_name == "Self Editor"
    assert me.preferences == {"onboarding": {"intent": "listen"}}


async def test_update_user_profile_by_admin_updates_the_users_live_session(
    auth_manager: AuthenticationManager, mass_minimal: MusicAssistant
) -> None:
    """
    Test that an admin editing another user reaches the live session of that user.

    :param auth_manager: AuthenticationManager instance.
    :param mass_minimal: Minimal MusicAssistant instance.
    """
    admin = await auth_manager.create_user(username="editadmin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="edited")
    admin_session = await _create_ws_client(mass_minimal, admin.user_id)
    user_session = await _create_ws_client(mass_minimal, user.user_id)
    set_current_user(admin_session.authenticated_user)

    await auth_manager.update_user_profile(
        user_id=user.user_id,
        username="renamed",
        display_name="Edited User",
        avatar_url="https://example.com/avatar.png",
        preferences={"theme": "dark"},
        email="edited@example.com",
    )

    set_current_user(user_session.authenticated_user)
    me = await auth_manager.get_current_user_info()
    assert me.username == "renamed"
    assert me.display_name == "Edited User"
    assert me.avatar_url == "https://example.com/avatar.png"
    assert me.email == "edited@example.com"
    assert me.preferences == {"theme": "dark"}
    # the session of the admin keeps its own profile
    assert admin_session.authenticated_user is not None
    assert admin_session.authenticated_user.username == "editadmin"
    assert admin_session.authenticated_user.preferences == {}
