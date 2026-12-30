"""Tests for signing in to Music Assistant with a Home Assistant account."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from collections.abc import AsyncGenerator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, call, patch
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import ClientConnectorError
from aiohttp.client_reqrep import ConnectionKey
from music_assistant_models.auth import AuthProviderType, User, UserRole
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import RateLimited
from music_assistant_models.provider import ProviderManifest
from PIL import Image

from music_assistant.constants import HOMEASSISTANT_SYSTEM_USER
from music_assistant.controllers.webserver.auth import (
    SIGN_IN_EXPIRED_MESSAGE,
    AuthenticationManager,
)
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers import login_flow
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.auth_providers import (
    HA_LINK_REFUSED_MESSAGE,
    AuthFailure,
    AuthResult,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    AuthTransport,
    LoginFlowError,
)
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.providers import hass_auth
from music_assistant.providers.hass_auth import CONF_CREATE_USERS, HomeAssistantAuthProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant.mass import MusicAssistant

HA_URL = "http://ha.local:8123"
INTERNAL_HA_URL = "http://192.168.1.5:8123"
EXTERNAL_HA_URL = "https://ha.example.com"
BASE_MA_URL = "http://192.168.1.10:8095"
EXTERNAL_MA_URL = "https://music.example.com"


@pytest.fixture
async def auth_manager(mass_minimal: MusicAssistant) -> AsyncGenerator[AuthenticationManager]:
    """
    Provide the authentication manager of a minimal server, with its database set up.

    :param mass_minimal: The minimal server to set up the authentication manager on.
    """
    webserver = WebserverController(mass_minimal)
    mass_minimal.webserver = webserver
    webserver.config = await mass_minimal.config.get_core_config("webserver")
    # creating the first user migrates playlog rows through the music controller,
    # which the minimal server does not run
    mass_minimal.music = MagicMock()
    mass_minimal.music.database.execute = AsyncMock()
    mass_minimal.music.database.commit = AsyncMock()
    await webserver.auth.setup()
    try:
        yield webserver.auth
    finally:
        mass_minimal._providers.pop("hass", None)
        mass_minimal._providers.pop("hass_auth", None)
        await webserver.auth.close()


@pytest.fixture
async def provider(auth_manager: AuthenticationManager) -> HomeAssistantAuthProvider:
    """
    Load the Home Assistant sign-in, next to a hass plugin that is not connected.

    :param auth_manager: The authentication manager the provider signs users in with.
    """
    mass = auth_manager.mass
    _set_hass_provider(mass)
    manifest = ProviderManifest.from_dict(
        json.loads((Path(hass_auth.__file__).parent / "manifest.json").read_text())
    )
    config = ProviderConfig(
        values={}, type=ProviderType.AUTH, domain="hass_auth", instance_id="hass_auth", enabled=True
    )
    provider = HomeAssistantAuthProvider(mass, manifest, config)
    for entry in await provider.get_config_entries():
        entry.parse_value(None)
        config.values[entry.key] = entry
    provider.available = True
    mass._providers[provider.instance_id] = provider
    return provider


async def test_sign_in_method(provider: HomeAssistantAuthProvider) -> None:
    """The provider offers the sign-in under the id and type clients use today."""
    method = await provider.get_sign_in_method()

    assert method.provider_id == "homeassistant"
    assert method.provider_type == "homeassistant"
    assert method.name == "Home Assistant"
    assert method.icon == "md:home-assistant"
    assert method.available
    assert method.requires_redirect


@pytest.mark.usefixtures("provider")
async def test_listed_for_clients_as_a_login_provider(
    auth_manager: AuthenticationManager,
) -> None:
    """The auth/providers answer names the Home Assistant sign-in exactly as clients know it."""
    _set_hass_provider(auth_manager.mass, network_urls={"external": EXTERNAL_HA_URL})

    # compared as JSON, so the order and the types of the values count too
    assert json.dumps(await auth_manager.get_login_providers()) == (
        '[{"provider_id": "builtin", "provider_type": "builtin", '
        '"requires_redirect": false, "supports_remote_app": false}, '
        '{"provider_id": "homeassistant", "provider_type": "homeassistant", '
        '"name": "Home Assistant", "icon": "md:home-assistant", '
        '"requires_redirect": true, "supports_remote_app": true}]'
    )


@pytest.mark.parametrize("hass_state", ["not_loaded", "unavailable", "no_url"])
async def test_sign_in_is_unavailable_without_the_hass_plugin(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider, hass_state: str
) -> None:
    """
    Without a usable hass plugin the sign-in is not listed, and starting or completing it says why.

    :param hass_state: What is wrong with the hass plugin.
    """
    mass = auth_manager.mass
    if hass_state == "not_loaded":
        del mass._providers["hass"]
    elif hass_state == "unavailable":
        mass._providers["hass"].available = False
    else:
        _set_hass_provider(mass, url=None)
    pending = auth_manager.pending_logins.start(
        provider.instance_id, AuthTransport.DIRECT, f"{HA_URL}/cb", idp_code_verifier="v"
    )

    assert not provider.sign_in_available
    providers = await auth_manager.get_login_providers()
    assert [p["provider_id"] for p in providers] == ["builtin"]
    assert await auth_manager.get_auth_url("homeassistant") == {
        "authorization_url": None,
        "error": "Home Assistant is not reachable",
        "translation_key": "idp_unreachable",
    }
    # the refused start leaves no sign-in behind
    assert list(auth_manager.pending_logins._pending._entries) == [pending.state]
    result = await auth_manager.handle_oauth_callback("ha_code", pending.state)
    assert result == AuthResult(success=False, error="Home Assistant URL not configured")


async def test_ha_login_callback_creates_a_user_with_the_role_of_its_ha_account(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A new Home Assistant user is created with its HA role, details and link."""
    result = await _ha_login_callback(
        auth_manager, provider, "ha_carol", ("carol", "Carol from HA", None), admin=True
    )

    assert result.success
    assert result.user is not None
    assert result.user.username == "carol"
    assert result.user.display_name == "Carol from HA"
    assert result.user.role == UserRole.ADMIN
    link = await _get_ha_link(auth_manager, "ha_carol")
    assert link is not None
    assert link["user_id"] == result.user.user_id


@pytest.mark.parametrize("display_name", [None, "Alice from HA"], ids=["no_details", "details"])
async def test_ha_login_callback_refuses_a_disabled_user(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    display_name: str | None,
) -> None:
    """
    The HA login callback refuses to sign in a disabled user.

    :param display_name: The display name Home Assistant returns for the user, if any.
    """
    await _create_user(auth_manager, "alice", ha_user_id="ha_alice", disabled=True)

    result = await _ha_login_callback(
        auth_manager, provider, "ha_alice", ("alice", display_name, None)
    )

    assert result == AuthResult(success=False, error="User account is disabled")


async def test_ha_login_callback_signs_in_an_enabled_linked_user(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """The HA login callback signs in the linked user and refreshes its display name."""
    linked = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")

    result = await _ha_login_callback(
        auth_manager, provider, "ha_alice", ("alice", "Alice from HA", None)
    )

    assert result.success
    assert result.user is not None
    assert result.user.user_id == linked.user_id
    assert result.user.display_name == "Alice from HA"


async def test_ha_login_callback_stores_the_picture_of_a_new_user(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """The HA login callback answers without the picture, which is stored afterwards."""
    buffer = BytesIO()
    Image.new("RGB", (512, 512), (200, 30, 30)).save(buffer, "PNG")
    mass = auth_manager.mass

    result = await _ha_login_callback(
        auth_manager,
        provider,
        "ha_carol",
        ("carol", "Carol from HA", "/api/image/serve/0a1b2c/512x512"),
        picture=buffer.getvalue(),
    )
    assert result.success
    assert result.user is not None
    assert result.user.avatar_url is None
    await mass._tracked_tasks[f"ha_picture.{result.user.user_id}"]

    stored = await auth_manager.get_user(result.user.user_id)
    assert stored is not None
    assert stored.avatar_url is not None
    assert stored.avatar_url.startswith("data:image/jpeg;base64,")


async def test_ha_login_callback_refuses_a_new_user_with_create_users_off(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """With creating users off, the HA login refuses an unknown HA user and creates nothing."""
    provider.config.update({CONF_CREATE_USERS: False})
    user_count = len(await auth_manager.list_users())

    result = await _ha_login_callback(
        auth_manager, provider, "ha_carol", ("carol", "Carol from HA", None)
    )

    assert result == AuthResult(
        success=False, error="Self-registration is disabled. Please contact an administrator."
    )
    assert len(await auth_manager.list_users()) == user_count
    assert await _get_ha_link(auth_manager, "ha_carol") is None


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "same_username"])
async def test_ha_login_callback_signs_in_an_existing_user_with_create_users_off(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider, linked: bool
) -> None:
    """
    With creating users off, a user that exists still signs in with Home Assistant.

    :param linked: Whether the user is linked to the HA account, else it shares its username.
    """
    provider.config.update({CONF_CREATE_USERS: False})
    user = await _create_user(auth_manager, "alice", ha_user_id="ha_alice" if linked else None)

    result = await _ha_login_callback(auth_manager, provider, "ha_alice", ("alice", None, None))

    assert result.success
    assert result.user is not None
    assert result.user.user_id == user.user_id


async def test_ha_login_callback_keeps_the_username_link_guards(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A non-admin HA user named like an admin account is refused and not linked."""
    await auth_manager.create_user(username="alice", role=UserRole.ADMIN)

    result = await _ha_login_callback(auth_manager, provider, "ha_alice", ("alice", None, None))

    assert result == AuthResult(success=False, error=HA_LINK_REFUSED_MESSAGE)
    assert await _get_ha_link(auth_manager, "ha_alice") is None


@pytest.mark.parametrize("case", ["linked_elsewhere", "system_user"])
async def test_ha_login_callback_keeps_the_ha_link_guards(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider, case: str
) -> None:
    """
    An account the Home Assistant link guards refuse signs nobody in and links nothing.

    :param case: Why the link is refused.
    """
    username = HOMEASSISTANT_SYSTEM_USER
    if case == "linked_elsewhere":
        await _create_user(auth_manager, "alice", ha_user_id="ha_other")
        username = "alice"

    result = await _ha_login_callback(auth_manager, provider, "ha_alice", (username, None, None))

    assert result == AuthResult(success=False, error=HA_LINK_REFUSED_MESSAGE)
    assert await _get_ha_link(auth_manager, "ha_alice") is None


async def test_ha_login_to_link_adds_the_ha_account_to_the_user_who_started_it(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A user links a Home Assistant account with another name, which signs it in from then on."""
    user = await _create_user(auth_manager, "alice")

    linked = await _link_ha_account(auth_manager, provider, "ha_bob", ("bob", "Bob", None), user)
    assert linked == {"success": True}
    # linking leaves the profile alone, as it is no sign-in
    linked_user = await auth_manager.get_user(user.user_id)
    assert linked_user is not None
    assert linked_user.display_name == "Old name"
    ha_link = await _get_ha_link(auth_manager, "ha_bob")
    assert ha_link is not None
    assert ha_link["user_id"] == user.user_id
    signed_in = await _ha_login_callback(auth_manager, provider, "ha_bob", ("bob", None, None))
    assert signed_in.user is not None
    assert signed_in.user.user_id == user.user_id
    assert len(await auth_manager.list_users()) == 1


async def test_ha_login_to_link_keeps_the_ha_account_of_another_user(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A Home Assistant account that another user holds is not moved."""
    user = await _create_user(auth_manager, "alice")
    other = await _create_user(auth_manager, "bob", ha_user_id="ha_bob")

    result = await _link_ha_account(auth_manager, provider, "ha_bob", ("bob", None, None), user)

    assert isinstance(result, AuthFailure)
    assert result.translation_key == "login_identity_linked_elsewhere"
    ha_link = await _get_ha_link(auth_manager, "ha_bob")
    assert ha_link is not None
    assert ha_link["user_id"] == other.user_id


@pytest.mark.parametrize(
    ("token_details", "token_error", "ha_user_id", "error"),
    [
        (
            None,
            ValueError("invalid_grant"),
            "ha_alice",
            "Home Assistant did not accept the sign-in",
        ),
        ({}, None, "ha_alice", "No access token received from HA"),
        ({"access_token": "t"}, None, None, "Failed to get user ID from Home Assistant"),
    ],
    ids=["code_refused", "no_access_token", "no_user_id"],
)
async def test_ha_login_callback_reports_home_assistant_errors(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    token_details: dict[str, Any] | None,
    token_error: Exception | None,
    ha_user_id: str | None,
    error: str,
) -> None:
    """
    A sign-in Home Assistant does not complete fails with its reason and creates nobody.

    :param token_details: What Home Assistant returns for the code.
    :param token_error: What Home Assistant raises for the code, if anything.
    :param ha_user_id: The user id Home Assistant reports for the token, if any.
    :param error: The expected error.
    """
    pending = _start_pending(auth_manager, provider)
    get_token = AsyncMock(return_value=token_details, side_effect=token_error)
    with (
        patch.object(hass_auth, "get_token", get_token),
        patch.object(
            provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value=ha_user_id)
        ),
    ):
        result = await auth_manager.handle_oauth_callback("ha_code", pending.state)

    assert result == AuthResult(success=False, error=error)
    assert await auth_manager.list_users() == []


@pytest.mark.parametrize(
    ("return_url", "expected_redirect_uri", "expected_client_id"),
    [
        (
            "http://192.168.1.10:8095/#/home",
            "http://192.168.1.10:8095/auth/callback",
            "http://192.168.1.10:8095",
        ),
        (
            "https://example.com/ma/#/home",
            "https://example.com/ma/auth/callback",
            "https://example.com",
        ),
    ],
    ids=["base_url", "external_url"],
)
@pytest.mark.usefixtures("provider")
async def test_ha_login_client_id_follows_the_callback_origin(
    auth_manager: AuthenticationManager,
    return_url: str,
    expected_redirect_uri: str,
    expected_client_id: str,
) -> None:
    """
    The client_id sent to Home Assistant has the scheme and host of the redirect URI.

    :param return_url: The URL the sign-in returns to.
    :param expected_redirect_uri: The expected callback URL.
    :param expected_client_id: The expected client_id.
    """
    with _webserver_urls("http://192.168.1.10:8095", "https://example.com/ma"):
        started = await auth_manager.get_authorization_url("homeassistant", return_url)
    assert started is not None
    query = parse_qs(urlparse(started[0]).query)

    assert query["redirect_uri"] == [expected_redirect_uri]
    assert query["client_id"] == [expected_client_id]


async def test_ha_login_callback_exchanges_the_code_for_the_client_id_it_was_issued_to(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """The HA login exchanges its code with the client_id and PKCE pair it was started with."""
    with _webserver_urls("http://192.168.1.10:8095", "https://example.com/ma"):
        started = await auth_manager.get_authorization_url(
            "homeassistant", "https://example.com/ma/#/home"
        )
    assert started is not None
    assert started[0].startswith(f"{HA_URL}/auth/authorize?")
    query = parse_qs(urlparse(started[0]).query)
    assert query["client_id"] == ["https://example.com"]
    assert query["redirect_uri"] == ["https://example.com/ma/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert started[1].provider_id == provider.instance_id

    get_token = AsyncMock(return_value={})
    with patch.object(hass_auth, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("ha_code", query["state"][0])

    get_token.assert_awaited_once_with(
        HA_URL, "ha_code", client_id="https://example.com", code_verifier=ANY
    )
    assert get_token.await_args is not None
    code_verifier = get_token.await_args.kwargs["code_verifier"]
    digest = hashlib.sha256(code_verifier.encode()).digest()
    assert query["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]
    assert result == AuthResult(
        success=False,
        error="No access token received from HA",
        return_url="https://example.com/ma/#/home",
    )


@pytest.mark.usefixtures("provider")
async def test_ha_login_callback_refuses_an_expired_state(
    auth_manager: AuthenticationManager,
) -> None:
    """A HA login that completes after its sign-in expired is refused without a token exchange."""
    state = await _start_ha_login(auth_manager)

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with (
        _monotonic_after(PENDING_LOGIN_TTL),
        patch.object(hass_auth, "get_token", get_token),
    ):
        result = await auth_manager.handle_oauth_callback("ha_code", state)

    assert result == AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
    get_token.assert_not_awaited()
    assert state not in auth_manager.pending_logins._pending._entries


async def test_ha_login_callback_refuses_a_sign_in_that_returns_to_the_app(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A HA login started for the remote app can not be completed on the server's callback."""
    pending = auth_manager.pending_logins.start(
        provider.instance_id,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge="x" * 43,
        idp_code_verifier="login_verifier",
    )

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with patch.object(hass_auth, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("ha_code", pending.state)

    assert result == AuthResult(success=False, error=SIGN_IN_EXPIRED_MESSAGE)
    get_token.assert_not_awaited()


async def test_ha_login_callback_refuses_a_malformed_code(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """A HA login callback with a code that is not URL safe never reaches Home Assistant."""
    pending = _start_pending(auth_manager, provider)

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with patch.object(hass_auth, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("ha_code&client_id=x", pending.state)

    assert result == AuthResult(success=False, error="Invalid authorization code")
    get_token.assert_not_awaited()


@pytest.mark.usefixtures("provider")
async def test_starting_a_ha_login_drops_expired_ones(
    auth_manager: AuthenticationManager,
) -> None:
    """Abandoned HA logins are dropped once they expired and a new one starts."""
    abandoned = [await _start_ha_login(auth_manager) for _ in range(3)]

    with _monotonic_after(PENDING_LOGIN_TTL):
        state = await _start_ha_login(auth_manager)

    assert list(auth_manager.pending_logins._pending._entries) == [state]
    assert not set(abandoned) & set(auth_manager.pending_logins._pending._entries)


@pytest.mark.usefixtures("provider")
async def test_pending_ha_logins_are_capped(
    auth_manager: AuthenticationManager,
) -> None:
    """Starting a HA login beyond the limit is refused and keeps the pending ones valid."""
    states = [await _start_ha_login(auth_manager) for _ in range(MAX_PENDING_LOGINS)]

    with pytest.raises(RateLimited):
        await auth_manager.get_authorization_url("homeassistant")
    assert list(auth_manager.pending_logins._pending._entries) == states

    get_token = AsyncMock(return_value={})
    with patch.object(hass_auth, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("ha_code", states[0])
    assert result == AuthResult(success=False, error="No access token received from HA")
    get_token.assert_awaited_once()


async def test_concurrent_ha_logins_stay_within_the_limit(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """HA logins that start together while Home Assistant is slow to answer stay within the limit."""
    ha_answers = asyncio.Event()

    async def slow_ha_url() -> str:
        await ha_answers.wait()
        return HA_URL

    with patch.object(provider, "_get_external_ha_url", slow_ha_url):
        starts = [
            asyncio.create_task(auth_manager.get_authorization_url("homeassistant"))
            for _ in range(MAX_PENDING_LOGINS + 10)
        ]
        await asyncio.sleep(0)
        ha_answers.set()
        results = await asyncio.gather(*starts, return_exceptions=True)

    assert len(auth_manager.pending_logins._pending._entries) == MAX_PENDING_LOGINS
    assert sum(isinstance(result, RateLimited) for result in results) == 10


@pytest.mark.parametrize(
    ("configured_url", "network_urls", "expected_ha_url"),
    [
        (
            "http://supervisor/core/api",
            {"external": "https://ha.example.com", "cloud": None, "internal": None},
            "https://ha.example.com",
        ),
        (
            "http://supervisor/core/api",
            {
                "external": None,
                "cloud": "https://abc.ui.nabu.casa",
                "internal": "http://192.168.1.5:8123",
            },
            "https://abc.ui.nabu.casa",
        ),
        ("https://ha.example.org", None, "https://ha.example.org"),
        (
            "http://supervisor/core/api",
            {"external": None, "cloud": None, "internal": "http://192.168.1.5:8123"},
            None,
        ),
        (
            "http://supervisor/core/api",
            {"external": "http://homeassistant.local:8123", "cloud": None, "internal": None},
            None,
        ),
        ("http://192.168.1.5:8123", {"external": "http://10.0.0.5:8123"}, None),
        ("http://supervisor/core/api", None, None),
    ],
    ids=[
        "external_url",
        "cloud_url",
        "public_configured_url",
        "internal_url_only",
        "mdns_external_url",
        "private_urls",
        "home_assistant_unreachable",
    ],
)
async def test_ha_login_for_the_remote_app_needs_a_public_home_assistant_url(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    configured_url: str,
    network_urls: dict[str, str | None] | None,
    expected_ha_url: str | None,
) -> None:
    """
    A HA login returns to the remote app only through a Home Assistant URL that is public.

    :param configured_url: The Home Assistant URL the hass provider is configured with.
    :param network_urls: What Home Assistant reports as its URLs, None when not connected.
    :param expected_ha_url: The Home Assistant URL the browser is sent to, if any.
    """
    _set_hass_provider(auth_manager.mass, url=configured_url, network_urls=network_urls)
    pending = auth_manager.pending_logins.start(
        provider.instance_id,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge="c" * 43,
        idp_code_verifier="ha_verifier",
    )

    # asked first, so the answer never depends on an earlier lookup of the URLs
    assert await provider.supports_remote_app() is (expected_ha_url is not None)
    if expected_ha_url is None:
        with pytest.raises(LoginFlowError, match="Home Assistant is not reachable"):
            await provider.build_authorization_url(pending)
        return
    auth_url = await provider.build_authorization_url(pending)
    assert auth_url.startswith(f"{expected_ha_url}/auth/authorize?")
    query = parse_qs(urlparse(auth_url).query)
    assert query["client_id"] == ["https://app.music-assistant.io"]
    assert query["redirect_uri"] == ["https://app.music-assistant.io/auth/callback/"]
    assert query["state"] == [pending.state]
    digest = hashlib.sha256(b"ha_verifier").digest()
    assert query["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]
    assert query["code_challenge_method"] == ["S256"]


@pytest.mark.parametrize(
    ("callback_base", "network_urls", "expected_ha_url"),
    [
        (
            EXTERNAL_MA_URL,
            {"internal": INTERNAL_HA_URL, "external": EXTERNAL_HA_URL},
            EXTERNAL_HA_URL,
        ),
        (
            EXTERNAL_MA_URL,
            {"internal": INTERNAL_HA_URL, "cloud": "https://cloud.example.com"},
            "https://cloud.example.com",
        ),
        (EXTERNAL_MA_URL, {"internal": INTERNAL_HA_URL, "external": "https://ha.lan"}, HA_URL),
        (EXTERNAL_MA_URL, None, HA_URL),
        (BASE_MA_URL, {"internal": INTERNAL_HA_URL, "external": EXTERNAL_HA_URL}, HA_URL),
    ],
    ids=[
        "external_url",
        "cloud_url",
        "no_public_ha_url",
        "home_assistant_unreachable",
        "base_url_callback",
    ],
)
async def test_ha_login_returning_to_the_external_url_opens_a_public_home_assistant_url(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    callback_base: str,
    network_urls: dict[str, str | None] | None,
    expected_ha_url: str,
) -> None:
    """
    A HA login that returns to the External URL opens Home Assistant on a public URL, if any.

    Without one, and for a login that returns to the base URL, the browser opens the URL the
    hass provider is configured with.

    :param callback_base: The URL of this server the sign-in returns to.
    :param network_urls: What Home Assistant reports as its URLs, None when not connected.
    :param expected_ha_url: The Home Assistant URL the browser is sent to.
    """
    _set_hass_provider(auth_manager.mass, network_urls=network_urls)
    redirect_uri = f"{callback_base}/auth/callback"
    pending = auth_manager.pending_logins.start(
        provider.instance_id, AuthTransport.DIRECT, redirect_uri, idp_code_verifier="ha_verifier"
    )

    with _webserver_urls(BASE_MA_URL, EXTERNAL_MA_URL):
        auth_url = await provider.build_authorization_url(pending)

    assert auth_url.startswith(f"{expected_ha_url}/auth/authorize?")
    query = parse_qs(urlparse(auth_url).query)
    assert query["client_id"] == [callback_base]
    assert query["redirect_uri"] == [redirect_uri]


async def test_ha_network_urls_are_reused_between_sign_in_listings(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """Listing the sign-in methods again does not ask Home Assistant for its URLs again."""
    hass_provider = _set_hass_provider(
        auth_manager.mass,
        url="http://supervisor/core/api",
        network_urls={"external": "https://ha.example.com"},
    )

    assert await provider.supports_remote_app()
    assert await provider.supports_remote_app()

    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


async def test_concurrent_sign_in_listings_share_one_ha_lookup(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """Sign-in listings that arrive together ask Home Assistant for its URLs once."""
    hass_provider = _set_hass_provider(
        auth_manager.mass,
        url="http://supervisor/core/api",
        network_urls={"external": "https://ha.example.com"},
    )

    results = await asyncio.gather(*(provider.supports_remote_app() for _ in range(5)))

    assert all(results)
    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


async def test_a_failed_ha_lookup_is_not_retried_right_away(
    auth_manager: AuthenticationManager, provider: HomeAssistantAuthProvider
) -> None:
    """After Home Assistant fails to report its URLs, listings wait before asking again."""
    hass_provider = _set_hass_provider(
        auth_manager.mass, url="http://supervisor/core/api", network_urls={}
    )
    hass_provider.hass.send_command.side_effect = TimeoutError

    assert not await provider.supports_remote_app()
    assert not await provider.supports_remote_app()

    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


@pytest.mark.parametrize(
    ("disabled", "create_users", "translation_key"),
    [(True, True, "user_account_disabled"), (False, False, "self_registration_disabled")],
    ids=["disabled_user", "create_users_off"],
)
async def test_ha_login_exchange_refuses_a_user_that_may_not_sign_in(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    disabled: bool,
    create_users: bool,
    translation_key: str,
) -> None:
    """
    The remote app exchange refuses a disabled user and an unknown one when no users are created.

    :param disabled: Whether the linked user exists and is disabled (else no user exists).
    :param create_users: Whether the option to create users is on.
    :param translation_key: The expected translation key of the error.
    """
    mass = auth_manager.mass
    provider.config.update({CONF_CREATE_USERS: create_users})
    if disabled:
        await _create_user(auth_manager, "alice", ha_user_id="ha_alice", disabled=True)
    user_count = len(await auth_manager.list_users())
    verifier = "client-verifier-" + "v" * 40
    pending = auth_manager.pending_logins.start(
        provider.instance_id,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge=pkce_challenge(verifier),
        idp_code_verifier="ha_verifier",
    )
    _set_hass_provider(mass, ha_user_id="ha_alice", details=("alice", None, None))
    get_token = AsyncMock(return_value={"access_token": "ha_token"})

    with (
        patch.object(hass_auth, "get_token", get_token),
        patch.object(
            provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value="ha_alice")
        ),
    ):
        result = await auth_manager.exchange_authorization_code(pending.state, "ha_code", verifier)

    assert isinstance(result, AuthFailure)
    assert result.success is False
    assert result.translation_key == translation_key
    get_token.assert_awaited_once_with(
        HA_URL,
        "ha_code",
        client_id="https://app.music-assistant.io",
        code_verifier="ha_verifier",
    )
    assert len(await auth_manager.list_users()) == user_count


@pytest.mark.parametrize(
    ("internal_url_reachable", "tried_ha_urls"),
    [(True, [INTERNAL_HA_URL]), (False, [INTERNAL_HA_URL, EXTERNAL_HA_URL])],
    ids=["internal_url", "internal_url_unreachable"],
)
async def test_ha_login_as_add_on_exchanges_the_code_on_the_first_reachable_ha_url(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    internal_url_reachable: bool,
    tried_ha_urls: list[str],
) -> None:
    """
    As add-on, the HA login exchanges its code on the internal URL, else on the next reachable one.

    :param internal_url_reachable: Whether the server can connect to the internal URL.
    :param tried_ha_urls: The Home Assistant URLs the code is exchanged on, in order.
    """
    token_details = {"access_token": "ha_token"}
    get_token = AsyncMock(
        side_effect=[token_details]
        if internal_url_reachable
        else [_ha_unreachable(), token_details]
    )
    fetch_ha_user_id = AsyncMock(return_value="ha_alice")

    with patch.object(provider, "resolve_user", wraps=provider.resolve_user) as resolve_user:
        result = await _add_on_ha_login_callback(
            auth_manager, provider, get_token, fetch_ha_user_id
        )

    # the account is the same one, whichever URL accepted the code
    assert resolve_user.call_args.args[0].issuer == "homeassistant"
    assert get_token.await_args_list == [
        call(ha_url, "ha_code", client_id="http://ma.local:8095", code_verifier="login_verifier")
        for ha_url in tried_ha_urls
    ]
    fetch_ha_user_id.assert_awaited_once_with(tried_ha_urls[-1], "ha_token")
    assert result.success


@pytest.mark.parametrize(
    ("code_refused", "tried_ha_urls"),
    [(True, [INTERNAL_HA_URL]), (False, [INTERNAL_HA_URL, EXTERNAL_HA_URL])],
    ids=["code_refused", "ha_unreachable"],
)
async def test_ha_login_as_add_on_fails_on_a_refused_code_or_without_a_reachable_ha_url(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    code_refused: bool,
    tried_ha_urls: list[str],
) -> None:
    """
    As add-on, the HA login fails when Home Assistant refuses the code or is not reachable.

    A refused code is not exchanged on another URL.

    :param code_refused: Whether HA refuses the code, else none of its URLs is reachable.
    :param tried_ha_urls: The Home Assistant URLs the code is exchanged on, in order.
    """
    get_token = AsyncMock(
        side_effect=RuntimeError("invalid_request")
        if code_refused
        else [_ha_unreachable(), _ha_unreachable()]
    )
    fetch_ha_user_id = AsyncMock(return_value="ha_alice")

    result = await _add_on_ha_login_callback(auth_manager, provider, get_token, fetch_ha_user_id)

    assert [ha_call.args[0] for ha_call in get_token.await_args_list] == tried_ha_urls
    assert not result.success
    assert result.error == "Home Assistant did not accept the sign-in"
    fetch_ha_user_id.assert_not_awaited()


def _set_hass_provider(
    mass: MusicAssistant,
    *,
    url: str | None = HA_URL,
    network_urls: dict[str, str | None] | None = None,
    ha_user_id: str = "ha_alice",
    admin: bool = False,
    details: tuple[str | None, str | None, str | None] = (None, None, None),
) -> MagicMock:
    """
    Load a mock hass plugin, marked ready, and return it.

    :param mass: The server to load the mock on.
    :param url: The Home Assistant URL the plugin is configured with.
    :param network_urls: The URLs Home Assistant reports, None when it is not connected.
    :param ha_user_id: The Home Assistant user id the plugin knows about.
    :param admin: Whether that Home Assistant account is an admin.
    :param details: The (username, display_name, picture_path) the plugin returns for the user.
    """
    hass_provider = MagicMock(domain="hass", instance_id="hass", available=True, url=url)
    hass_provider.get_user_details = AsyncMock(return_value=details)
    hass_provider.hass.connected = network_urls is not None
    group_ids = ["system-admin"] if admin else ["system-users"]

    async def send_command(command: str) -> Any:
        if command == "network/url":
            return network_urls
        return [{"id": ha_user_id, "group_ids": group_ids}]

    hass_provider.hass.send_command = AsyncMock(side_effect=send_command)
    mass._providers["hass"] = hass_provider
    mass.get_provider_ready_event("hass").set()
    return hass_provider


async def _ha_login_callback(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    ha_user_id: str,
    details: tuple[str | None, str | None, str | None],
    *,
    admin: bool = False,
    picture: bytes = b"",
) -> AuthResult:
    """
    Complete a Home Assistant login for the given HA user and return its result.

    :param auth_manager: The authentication manager the user signs in with.
    :param provider: The Home Assistant sign-in provider.
    :param ha_user_id: The Home Assistant user id the login resolves to.
    :param details: The (username, display_name, picture_path) Home Assistant returns for the user.
    :param admin: Whether the Home Assistant account is an admin.
    :param picture: The image Home Assistant serves at the picture path of the user.
    """
    hass_provider = _set_hass_provider(
        auth_manager.mass, ha_user_id=ha_user_id, admin=admin, details=details
    )
    hass_provider.resolve_image = AsyncMock(return_value=picture)
    pending = _start_pending(auth_manager, provider)
    with (
        patch.object(hass_auth, "get_token", AsyncMock(return_value={"access_token": "ha_token"})),
        patch.object(
            provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value=ha_user_id)
        ),
    ):
        return await auth_manager.handle_oauth_callback("ha_code", pending.state)


async def _link_ha_account(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    ha_user_id: str,
    details: tuple[str | None, str | None, str | None],
    user: User,
) -> dict[str, Any] | AuthFailure:
    """
    Link a Home Assistant account to a user over the remote app and return the answer.

    :param auth_manager: The authentication manager the user is signed in with.
    :param provider: The Home Assistant sign-in provider.
    :param ha_user_id: The Home Assistant user id the login resolves to.
    :param details: The (username, display_name, picture_path) Home Assistant returns for the user.
    :param user: The user who links the Home Assistant account.
    """
    _set_hass_provider(auth_manager.mass, ha_user_id=ha_user_id, details=details)
    verifier = "client-verifier-" + "v" * 40
    pending = auth_manager.pending_logins.start(
        provider.instance_id,
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        idp_code_verifier="login_verifier",
        purpose="link",
        link_user_id=user.user_id,
        redirect_target="app",
        client_code_challenge=pkce_challenge(verifier),
    )
    set_current_user(user)
    try:
        with (
            patch.object(
                hass_auth, "get_token", AsyncMock(return_value={"access_token": "ha_token"})
            ),
            patch.object(
                provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value=ha_user_id)
            ),
        ):
            return await auth_manager.exchange_authorization_code(
                pending.state, "ha_code", verifier
            )
    finally:
        set_current_user(None)


async def _add_on_ha_login_callback(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
    get_token: AsyncMock,
    fetch_ha_user_id: AsyncMock,
) -> AuthResult:
    """
    Complete a HA login as add-on, with Home Assistant on an internal and an external URL.

    :param auth_manager: The authentication manager the user signs in with.
    :param provider: The Home Assistant sign-in provider.
    :param get_token: The mock that exchanges the code for Home Assistant tokens.
    :param fetch_ha_user_id: The mock that looks up the Home Assistant user of the tokens.
    """
    _set_hass_provider(
        auth_manager.mass,
        url="http://supervisor/core/api",
        network_urls={"internal": INTERNAL_HA_URL, "external": EXTERNAL_HA_URL, "cloud": None},
        details=("alice", None, None),
    )
    pending = _start_pending(auth_manager, provider)
    with (
        patch.object(hass_auth, "get_token", get_token),
        patch.object(provider, "_fetch_ha_user_id_via_websocket", fetch_ha_user_id),
    ):
        return await auth_manager.handle_oauth_callback("ha_code", pending.state)


def _ha_unreachable() -> ClientConnectorError:
    """Return the error of a connection to Home Assistant that could not be made."""
    connection_key = ConnectionKey(
        host="homeassistant.example.ts.net",
        port=443,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
        server_hostname=None,
    )
    return ClientConnectorError(connection_key, OSError(101, "Network is unreachable"))


def _start_pending(
    auth_manager: AuthenticationManager,
    provider: HomeAssistantAuthProvider,
) -> login_flow.PendingLogin:
    """
    Start a Home Assistant sign-in that returns to the server and return it.

    :param auth_manager: The authentication manager to start the sign-in on.
    :param provider: The Home Assistant sign-in provider.
    """
    return auth_manager.pending_logins.start(
        provider.instance_id,
        AuthTransport.DIRECT,
        "http://ma.local:8095/auth/callback",
        idp_code_verifier="login_verifier",
    )


async def _start_ha_login(auth_manager: AuthenticationManager) -> str:
    """
    Start a HA login and return its OAuth state.

    :param auth_manager: The authentication manager to start the login with.
    """
    started = await auth_manager.get_authorization_url("homeassistant")
    assert started is not None
    return parse_qs(urlparse(started[0]).query)["state"][0]


async def _create_user(
    auth_manager: AuthenticationManager,
    username: str,
    *,
    ha_user_id: str | None = None,
    disabled: bool = False,
) -> User:
    """
    Create a user with display name "Old name", optionally linked to HA and disabled.

    :param auth_manager: The authentication manager to create the user with.
    :param username: The username of the user.
    :param ha_user_id: The Home Assistant user id to link the user to, if any.
    :param disabled: Whether to disable the user's account (as an admin would).
    """
    user = await auth_manager.create_user(username=username, display_name="Old name")
    if ha_user_id:
        await auth_manager.link_user_to_provider(user, AuthProviderType.HOME_ASSISTANT, ha_user_id)
    if disabled:
        admin = await auth_manager.create_user(username=f"{username}_admin", role=UserRole.ADMIN)
        set_current_user(admin)
        await auth_manager.disable_user(user.user_id)
    return user


async def _get_ha_link(
    auth_manager: AuthenticationManager, ha_user_id: str
) -> dict[str, object] | None:
    """
    Return the stored link of the given Home Assistant user id, if any.

    :param auth_manager: The authentication manager whose database holds the links.
    :param ha_user_id: The Home Assistant user id to look up.
    """
    row = await auth_manager.database.get_row(
        "user_auth_providers",
        {"provider_type": AuthProviderType.HOME_ASSISTANT.value, "provider_user_id": ha_user_id},
    )
    return dict(row) if row else None


@contextmanager
def _webserver_urls(base_url: str, external_url: str | None) -> Iterator[None]:
    """
    Make the webserver report the given base URL and External URL.

    :param base_url: The base URL the webserver reports.
    :param external_url: The External URL the webserver reports.
    """
    with (
        patch.object(
            WebserverController, "base_url", new_callable=PropertyMock, return_value=base_url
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
def _monotonic_after(seconds: float) -> Iterator[None]:
    """
    Make the pending sign-ins see a clock the given number of seconds ahead.

    :param seconds: How far ahead of the real clock the pending sign-ins' clock runs.
    """
    now = time.monotonic()
    clock = MagicMock(monotonic=MagicMock(return_value=now + seconds))
    with patch.object(login_flow, "time", clock):
        yield
