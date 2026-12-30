"""Tests for signing in a Home Assistant user, through Ingress or the Home Assistant login."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from collections.abc import AsyncGenerator
from contextlib import contextmanager
from io import BytesIO
from typing import TYPE_CHECKING
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, call, patch
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import ClientConnectionError, ClientConnectorError, web
from aiohttp.client_reqrep import ConnectionKey
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import AuthProviderType, Scope, User, UserRole
from music_assistant_models.errors import RateLimited
from PIL import Image

from music_assistant.constants import (
    CONF_AUTH_ALLOW_SELF_REGISTRATION,
    HASSIO_SUPERVISOR_IP,
    HOMEASSISTANT_SYSTEM_USER,
    INGRESS_SERVER_PORT,
)
from music_assistant.controllers.webserver import websocket_client
from music_assistant.controllers.webserver.auth import AuthenticationManager
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers import (
    auth_middleware,
    auth_providers,
    login_flow,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_authenticated_user,
    set_current_user,
)
from music_assistant.controllers.webserver.helpers.auth_providers import (
    AuthFailure,
    AuthResult,
    HomeAssistantOAuthProvider,
    HomeAssistantProviderConfig,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    AuthTransport,
)
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler
from music_assistant.helpers.pkce import pkce_challenge

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant.mass import MusicAssistant

INGRESS_IP = "172.30.32.1"
INTERNAL_HA_URL = "http://192.168.1.5:8123"
EXTERNAL_HA_URL = "https://ha.example.com"
BASE_MA_URL = "http://192.168.1.10:8095"
EXTERNAL_MA_URL = "https://music.example.com"
HA_PICTURE_PATH = "/api/image/serve/0a1b2c/512x512"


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
        await webserver.auth.close()


def _ready_hass_provider(
    mass: MusicAssistant,
    ha_user_id: str,
    *,
    admin: bool,
    details: tuple[str | None, str | None, str | None] = (None, None, None),
) -> MagicMock:
    """
    Return a mock Home Assistant provider, marked ready, that knows the given user.

    :param mass: The server whose hass provider ready event is set.
    :param ha_user_id: The Home Assistant user id the provider knows about.
    :param admin: Whether that Home Assistant account is an admin.
    :param details: The (username, display_name, picture_path) the provider returns for the user.
    """
    hass_provider = MagicMock()
    hass_provider.available = True
    hass_provider.get_user_details = AsyncMock(return_value=details)
    group_ids = ["system-admin"] if admin else ["system-users"]
    hass_provider.hass.send_command = AsyncMock(
        return_value=[{"id": ha_user_id, "group_ids": group_ids}]
    )
    mass.get_provider_ready_event("hass").set()
    return hass_provider


@contextmanager
def _ingress_request(
    mass: MusicAssistant,
    headers: dict[str, str],
    *,
    from_ingress: bool = True,
    hass_provider: MagicMock | None = None,
) -> Iterator[web.Request]:
    """
    Build a request with the given headers and patch the ingress checks for the call.

    :param mass: The minimal server serving the request.
    :param headers: The request headers, such as the ingress user headers.
    :param from_ingress: Whether the request is treated as coming from Home Assistant Ingress.
    :param hass_provider: The mock Home Assistant provider get_provider resolves to, if any.
    """
    app = web.Application()
    app["mass"] = mass
    request = make_mocked_request("GET", "/", headers=headers, app=app)
    with (
        patch.object(auth_middleware, "is_request_from_ingress", return_value=from_ingress),
        patch.object(auth_middleware, "is_request_from_ingress_proxy", return_value=from_ingress),
        patch.object(websocket_client, "is_request_from_ingress", return_value=from_ingress),
        patch.object(websocket_client, "is_request_from_ingress_proxy", return_value=from_ingress),
        patch.object(mass, "get_provider", return_value=hass_provider),
    ):
        yield request


def _socket_request(mass: MusicAssistant, headers: dict[str, str], peer_ip: str) -> web.Request:
    """
    Build a request received on the ingress site from the given peer address.

    :param mass: The minimal server serving the request.
    :param headers: The request headers, such as the ingress user headers.
    :param peer_ip: The address of the peer that opened the connection.
    """
    app = web.Application()
    app["mass"] = mass
    app["ingress_site"] = (INGRESS_IP, INGRESS_SERVER_PORT)
    extra_info = {"sockname": (INGRESS_IP, INGRESS_SERVER_PORT), "peername": (peer_ip, 54321)}
    transport = MagicMock()
    transport.get_extra_info.side_effect = extra_info.get
    return make_mocked_request("GET", "/", headers=headers, app=app, transport=transport)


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


def _oauth_provider(mass: MusicAssistant) -> HomeAssistantOAuthProvider:
    """
    Return a Home Assistant OAuth login provider for the given server.

    :param mass: The server the login provider signs users in to.
    """
    ha_config: HomeAssistantProviderConfig = {"ha_url": "http://ha.local:8123"}
    return HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)


async def _ha_login_callback(
    auth_manager: AuthenticationManager,
    ha_user_id: str,
    details: tuple[str | None, str | None, str | None],
) -> AuthResult:
    """
    Complete a Home Assistant login for the given HA user and return its result.

    :param auth_manager: The authentication manager the user signs in with.
    :param ha_user_id: The Home Assistant user id the login resolves to.
    :param details: The (username, display_name, avatar_url) Home Assistant returns for the user.
    """
    mass = auth_manager.mass
    provider = _oauth_provider(mass)
    auth_manager.login_providers["homeassistant"] = provider
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.DIRECT,
        "http://ma.local:8095/auth/callback",
        idp_code_verifier="login_verifier",
    )
    hass_provider = _ready_hass_provider(mass, ha_user_id, admin=False, details=details)
    with (
        patch.object(mass, "get_provider", return_value=hass_provider),
        patch.object(
            auth_providers, "get_token", AsyncMock(return_value={"access_token": "ha_token"})
        ),
        patch.object(
            provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value=ha_user_id)
        ),
    ):
        return await auth_manager.handle_oauth_callback("homeassistant", "ha_code", pending.state)


@pytest.mark.parametrize(
    ("admin", "expected_role"),
    [(True, UserRole.ADMIN), (False, UserRole.USER)],
    ids=["admin", "non_admin"],
)
async def test_a_new_ingress_user_gets_the_role_of_its_home_assistant_account(
    auth_manager: AuthenticationManager, admin: bool, expected_role: str
) -> None:
    """
    A user signing in through Ingress for the first time is created with its HA role.

    :param admin: Whether the Home Assistant account is an admin.
    :param expected_role: The role the created user is expected to hold.
    """
    mass = auth_manager.mass
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=admin, details=("alice", None, None)
    )
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "Alice"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is not None
    assert user.role == expected_role
    assert user.username == "alice"
    linked = await auth_manager.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT, "ha_alice"
    )
    assert linked is not None
    assert linked.user_id == user.user_id


@pytest.mark.parametrize("custom", [False, True], ids=["builtin_role", "custom_role"])
async def test_ingress_keeps_the_role_of_an_already_linked_user(
    auth_manager: AuthenticationManager, custom: bool
) -> None:
    """
    A user already linked to Home Assistant keeps its stored role on an Ingress sign-in.

    :param custom: Whether the linked user holds a custom role rather than a builtin one.
    """
    mass = auth_manager.mass
    role = (
        (await auth_manager.create_role("Kids", [Scope.LIBRARY_WRITE])).role_id
        if custom
        else UserRole.GUEST
    )
    existing = await auth_manager.create_user(username="alice", role=role)
    await auth_manager.link_user_to_provider(existing, AuthProviderType.HOME_ASSISTANT, "ha_alice")
    # the Home Assistant account is an admin and refreshes the display name, yet the stored
    # role must win over the admin status even as the sign-in does update the user
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=True, details=(None, "Alice from HA", None)
    )
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "Alice"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is not None
    assert user.user_id == existing.user_id
    assert user.role == role
    # the display name is refreshed from Home Assistant, so the user is genuinely updated
    assert user.display_name == "Alice from HA"
    # the Home Assistant admin status is never consulted for an already-linked user
    hass_provider.hass.send_command.assert_not_called()


@pytest.mark.parametrize("custom", [False, True], ids=["builtin_role", "custom_role"])
async def test_ingress_links_a_username_match_keeping_its_role(
    auth_manager: AuthenticationManager, custom: bool
) -> None:
    """
    An existing user matched by username is linked to Home Assistant, keeping its stored role.

    :param custom: Whether the matched user holds a custom role rather than a builtin one.
    """
    mass = auth_manager.mass
    role = (
        (await auth_manager.create_role("Kids", [Scope.LIBRARY_WRITE])).role_id
        if custom
        else UserRole.USER
    )
    existing = await auth_manager.create_user(username="bob", role=role)
    # the Home Assistant account is an admin, yet a username match must not re-derive the role
    hass_provider = _ready_hass_provider(mass, "ha_bob", admin=True, details=("bob", None, None))
    headers = {"X-Remote-User-ID": "ha_bob", "X-Remote-User-Name": "bob"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is not None
    assert user.user_id == existing.user_id
    assert user.role == role
    linked = await auth_manager.get_user_by_provider_link(AuthProviderType.HOME_ASSISTANT, "ha_bob")
    assert linked is not None
    assert linked.user_id == existing.user_id
    # the Home Assistant admin status is never consulted for a username match
    hass_provider.hass.send_command.assert_not_called()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Remote-User-ID": "ha_alice"},
        {"X-Remote-User-Name": "Alice"},
    ],
    ids=["no_headers", "no_username", "no_user_id"],
)
async def test_ingress_without_both_user_headers_authenticates_no_user(
    auth_manager: AuthenticationManager, headers: dict[str, str]
) -> None:
    """
    An Ingress request missing either user header authenticates nobody.

    :param headers: The incomplete set of ingress headers on the request.
    """
    with _ingress_request(auth_manager.mass, headers) as request:
        user = await get_authenticated_user(request)

    assert user is None


async def test_a_non_ingress_request_ignores_the_ingress_headers(
    auth_manager: AuthenticationManager,
) -> None:
    """A request not coming from Ingress is never authenticated from the HA user headers."""
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "Alice"}

    with _ingress_request(auth_manager.mass, headers, from_ingress=False) as request:
        user = await get_authenticated_user(request)

    assert user is None
    # the ingress headers neither created nor linked a user
    linked = await auth_manager.get_user_by_provider_link(
        AuthProviderType.HOME_ASSISTANT, "ha_alice"
    )
    assert linked is None


async def test_ingress_refuses_a_disabled_linked_user_under_another_username(
    auth_manager: AuthenticationManager,
) -> None:
    """
    A disabled user linked to the HA account is refused, even when its username differs.

    No new account is created for the Home Assistant user and the disabled user is untouched.
    """
    mass = auth_manager.mass
    disabled = await _create_user(auth_manager, "alice_old", ha_user_id="ha_alice", disabled=True)
    user_count = len(await auth_manager.list_users())
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=False, details=("alice", "Alice from HA", None)
    )
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is None
    assert len(await auth_manager.list_users()) == user_count
    row = await auth_manager.database.get_row("users", {"user_id": disabled.user_id})
    assert row is not None
    assert not row["enabled"]
    assert row["display_name"] == "Old name"


async def test_ingress_refuses_a_username_match_with_a_disabled_user(
    auth_manager: AuthenticationManager,
) -> None:
    """An unlinked HA user whose username matches a disabled user is refused, and not linked."""
    mass = auth_manager.mass
    await _create_user(auth_manager, "bob", disabled=True)
    hass_provider = _ready_hass_provider(mass, "ha_bob", admin=False, details=("bob", None, None))
    headers = {"X-Remote-User-ID": "ha_bob", "X-Remote-User-Name": "Bob"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is None
    assert await _get_ha_link(auth_manager, "ha_bob") is None


async def test_system_user_token_is_accepted_on_the_ingress_site_from_the_host(
    auth_manager: AuthenticationManager,
) -> None:
    """The HA integration connects from the host with the system user token, not headers."""
    token = await auth_manager.get_homeassistant_system_user_token()
    headers = {"Authorization": f"Bearer {token}"}

    user = await get_authenticated_user(_socket_request(auth_manager.mass, headers, "172.30.32.1"))

    assert user is not None
    assert user.username == HOMEASSISTANT_SYSTEM_USER


async def test_ingress_site_request_from_the_supervisor_authenticates_the_linked_user(
    auth_manager: AuthenticationManager,
) -> None:
    """A request on the ingress site opened by the Supervisor signs in the linked HA user."""
    created = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    # the linked user needs no HA lookup; mark the provider ready so none is awaited
    auth_manager.mass.get_provider_ready_event("hass").set()
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    user = await get_authenticated_user(
        _socket_request(auth_manager.mass, headers, HASSIO_SUPERVISOR_IP)
    )

    assert user is not None
    assert user.user_id == created.user_id


@pytest.mark.parametrize("peer_ip", ["127.0.0.1", "172.30.32.1"])
async def test_ingress_site_request_from_another_peer_authenticates_no_user(
    auth_manager: AuthenticationManager, peer_ip: str
) -> None:
    """
    A request on the ingress site from a peer other than the Supervisor ignores the HA headers.

    :param peer_ip: The address of the peer that opened the connection.
    """
    await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    user = await get_authenticated_user(_socket_request(auth_manager.mass, headers, peer_ip))

    assert user is None


async def test_ingress_does_not_link_a_username_match_unconfirmed_by_home_assistant(
    auth_manager: AuthenticationManager,
) -> None:
    """An HA user id Home Assistant can not confirm neither signs in, links nor creates a user."""
    mass = auth_manager.mass
    await auth_manager.create_user(username="bob", role=UserRole.ADMIN)
    user_count = len(await auth_manager.list_users())
    hass_provider = _ready_hass_provider(mass, "ha_unknown", admin=True)
    mass.get_provider_ready_event("hass").set()
    headers = {"X-Remote-User-ID": "ha_unknown", "X-Remote-User-Name": "bob"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is None
    assert await _get_ha_link(auth_manager, "ha_unknown") is None
    assert len(await auth_manager.list_users()) == user_count


@pytest.mark.parametrize("username", [HOMEASSISTANT_SYSTEM_USER, "admin"])
async def test_forged_ingress_headers_from_the_docker_gateway_sign_in_nobody(
    auth_manager: AuthenticationManager, username: str
) -> None:
    """
    Ingress headers forged by a request from the host gateway neither sign in nor link a user.

    Home Assistant would confirm the claimed username here, so only the peer check stands
    between the forged headers and the account.

    :param username: The existing username the forged headers claim.
    """
    mass = auth_manager.mass
    await auth_manager.get_homeassistant_system_user_token()
    await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user_count = len(await auth_manager.list_users())
    hass_provider = _ready_hass_provider(
        mass, "ha_forged", admin=True, details=(username, None, None)
    )
    headers = {"X-Remote-User-ID": "ha_forged", "X-Remote-User-Name": username}

    with patch.object(mass, "get_provider", return_value=hass_provider):
        user = await get_authenticated_user(_socket_request(mass, headers, INGRESS_IP))

    assert user is None
    assert await _get_ha_link(auth_manager, "ha_forged") is None
    assert len(await auth_manager.list_users()) == user_count
    hass_provider.get_user_details.assert_not_called()


@pytest.mark.parametrize("username", [HOMEASSISTANT_SYSTEM_USER, "admin"])
async def test_unconfirmed_ha_user_from_the_supervisor_can_not_claim_an_existing_account(
    auth_manager: AuthenticationManager, username: str
) -> None:
    """
    An HA user id Home Assistant can not confirm does not take over an existing account.

    :param username: The existing username the ingress headers claim.
    """
    mass = auth_manager.mass
    await auth_manager.get_homeassistant_system_user_token()
    await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user_count = len(await auth_manager.list_users())
    hass_provider = _ready_hass_provider(mass, "ha_forged", admin=True)
    headers = {"X-Remote-User-ID": "ha_forged", "X-Remote-User-Name": username}

    with patch.object(mass, "get_provider", return_value=hass_provider):
        user = await get_authenticated_user(_socket_request(mass, headers, HASSIO_SUPERVISOR_IP))

    assert user is None
    assert await _get_ha_link(auth_manager, "ha_forged") is None
    assert len(await auth_manager.list_users()) == user_count


async def test_ingress_links_the_username_home_assistant_confirms(
    auth_manager: AuthenticationManager,
) -> None:
    """An unlinked user is matched by the username Home Assistant returns, not the header one."""
    mass = auth_manager.mass
    existing = await auth_manager.create_user(username="bob")
    await auth_manager.create_user(username="mallory")
    hass_provider = _ready_hass_provider(
        mass, "ha_bob", admin=False, details=("bob", "Bob from HA", None)
    )
    headers = {"X-Remote-User-ID": "ha_bob", "X-Remote-User-Name": "mallory"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is not None
    assert user.user_id == existing.user_id
    assert user.display_name == "Bob from HA"
    link = await _get_ha_link(auth_manager, "ha_bob")
    assert link is not None
    assert link["user_id"] == existing.user_id


@pytest.mark.parametrize("disabled", [False, True], ids=["enabled", "disabled"])
async def test_ingress_websocket_signs_in_the_linked_user_unless_disabled(
    auth_manager: AuthenticationManager, disabled: bool
) -> None:
    """
    An Ingress websocket connection is signed in as the linked user, unless it is disabled.

    A refused connection receives no events until it authenticates with a token.

    :param disabled: Whether the linked user's account is disabled.
    """
    mass = auth_manager.mass
    linked = await _create_user(auth_manager, "alice", ha_user_id="ha_alice", disabled=disabled)
    hass_provider = _ready_hass_provider(mass, "ha_alice", admin=False)
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        client = WebsocketClientHandler(auth_manager.webserver, request)
        await client._handle_ingress_auth()

    signed_in = client._authenticated_user
    assert (signed_in.user_id if signed_in else None) == (None if disabled else linked.user_id)
    assert (client._events_unsub_callback is None) == disabled


async def test_ingress_websocket_without_user_headers_subscribes_after_token_auth(
    auth_manager: AuthenticationManager,
) -> None:
    """An Ingress websocket connection without HA user headers gets events only after token auth."""
    token = await auth_manager.get_homeassistant_system_user_token()

    with _ingress_request(auth_manager.mass, {}) as request:
        client = WebsocketClientHandler(auth_manager.webserver, request)
        await client._handle_ingress_auth()
        signed_in_before_auth = client._authenticated_user
        subscribed_before_auth = client._events_unsub_callback is not None

        with patch.object(client, "_send_message", AsyncMock()):
            await client._handle_auth_command(
                CommandMessage(message_id="1", command="auth", args={"token": token})
            )

    assert signed_in_before_auth is None
    assert not subscribed_before_auth
    assert client._authenticated_user is not None
    assert client._authenticated_user.username == HOMEASSISTANT_SYSTEM_USER
    assert client._events_unsub_callback is not None


async def test_ingress_websocket_is_closed_when_the_sign_in_fails(
    auth_manager: AuthenticationManager,
) -> None:
    """An Ingress websocket connection whose sign-in raises is closed and cleaned up."""
    mass = auth_manager.mass
    # Home Assistant confirms the username, but the role lookup does not know the id and raises
    hass_provider = _ready_hass_provider(
        mass, "ha_someone_else", admin=False, details=("alice", None, None)
    )
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    with (
        _ingress_request(mass, headers, hass_provider=hass_provider) as request,
        patch.object(mass, "dashboard", MagicMock(), create=True) as dashboard,
    ):
        client = WebsocketClientHandler(auth_manager.webserver, request)
        with (
            patch.object(client.wsock, "prepare", AsyncMock()),
            patch.object(client.wsock, "close", AsyncMock()) as close,
            patch.object(client.wsock, "receive", AsyncMock(side_effect=RuntimeError)) as receive,
            patch.object(client, "_send_message", AsyncMock()),
        ):
            await client.handle_client()

    assert client._authenticated_user is None
    assert client._writer_task is not None
    assert client._writer_task.done()
    receive.assert_not_awaited()
    close.assert_awaited_once()
    dashboard.handle_client_disconnected.assert_called_once_with(client.client_id)


async def test_ha_login_resolves_a_disabled_linked_user_under_another_username(
    auth_manager: AuthenticationManager,
) -> None:
    """
    The HA login resolves to the disabled linked user, even when its username differs.

    No new account is created for the Home Assistant user and the disabled user is untouched.
    """
    mass = auth_manager.mass
    disabled = await _create_user(auth_manager, "alice_old", ha_user_id="ha_alice", disabled=True)
    user_count = len(await auth_manager.list_users())
    hass_provider = _ready_hass_provider(mass, "ha_alice", admin=False)

    with patch.object(mass, "get_provider", return_value=hass_provider):
        user = await _oauth_provider(mass)._get_or_create_user("alice", "Alice from HA", "ha_alice")

    assert user is not None
    assert user.user_id == disabled.user_id
    assert not user.enabled
    assert user.display_name == "Old name"
    assert len(await auth_manager.list_users()) == user_count


async def test_ha_login_does_not_link_a_username_match_with_a_disabled_user(
    auth_manager: AuthenticationManager,
) -> None:
    """An unlinked HA user whose username matches a disabled user resolves to it, unlinked."""
    disabled = await _create_user(auth_manager, "bob", disabled=True)

    user = await _oauth_provider(auth_manager.mass)._get_or_create_user("Bob", None, "ha_bob")

    assert user is not None
    assert user.user_id == disabled.user_id
    assert not user.enabled
    assert await _get_ha_link(auth_manager, "ha_bob") is None


async def test_ha_login_links_a_username_match_and_refreshes_its_details(
    auth_manager: AuthenticationManager,
) -> None:
    """An existing user matched by username is linked to HA and gets the HA display name."""
    existing = await _create_user(auth_manager, "bob")

    user = await _oauth_provider(auth_manager.mass)._get_or_create_user(
        "Bob", "Bob from HA", "ha_bob"
    )

    assert user is not None
    assert user.user_id == existing.user_id
    assert user.display_name == "Bob from HA"
    link = await _get_ha_link(auth_manager, "ha_bob")
    assert link is not None
    assert link["user_id"] == existing.user_id


@pytest.mark.parametrize("display_name", [None, "Alice from HA"], ids=["no_details", "details"])
async def test_ha_login_callback_refuses_a_disabled_user(
    auth_manager: AuthenticationManager, display_name: str | None
) -> None:
    """
    The HA login callback refuses to sign in a disabled user.

    :param display_name: The display name Home Assistant returns for the user, if any.
    """
    await _create_user(auth_manager, "alice", ha_user_id="ha_alice", disabled=True)

    result = await _ha_login_callback(auth_manager, "ha_alice", ("alice", display_name, None))

    assert result == AuthResult(success=False, error="User account is disabled")


async def test_ha_login_callback_signs_in_an_enabled_linked_user(
    auth_manager: AuthenticationManager,
) -> None:
    """The HA login callback signs in the linked user and refreshes its display name."""
    linked = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")

    result = await _ha_login_callback(auth_manager, "ha_alice", ("alice", "Alice from HA", None))

    assert result.success
    assert result.user is not None
    assert result.user.user_id == linked.user_id
    assert result.user.display_name == "Alice from HA"


async def test_ha_login_callback_refuses_a_new_user_with_self_registration_off(
    auth_manager: AuthenticationManager,
) -> None:
    """With self-registration off, the HA login refuses an unknown HA user and creates nothing."""
    auth_manager.webserver.config.update({CONF_AUTH_ALLOW_SELF_REGISTRATION: False})
    user_count = len(await auth_manager.list_users())

    result = await _ha_login_callback(auth_manager, "ha_carol", ("carol", "Carol from HA", None))

    assert result == AuthResult(
        success=False, error="Self-registration is disabled. Please contact an administrator."
    )
    assert len(await auth_manager.list_users()) == user_count
    assert await _get_ha_link(auth_manager, "ha_carol") is None


async def test_ha_login_callback_exchanges_the_code_for_the_client_id_it_was_issued_to(
    auth_manager: AuthenticationManager,
) -> None:
    """The HA login exchanges its code with the client_id and PKCE pair it was started with."""
    _register_oauth_provider(auth_manager)
    with _webserver_urls("http://192.168.1.10:8095", "https://example.com/ma"):
        started = await auth_manager.get_authorization_url(
            "homeassistant", "https://example.com/ma/#/home"
        )
    assert started is not None
    query = parse_qs(urlparse(started[0]).query)
    assert query["client_id"] == ["https://example.com"]
    assert query["redirect_uri"] == [
        "https://example.com/ma/auth/callback?provider_id=homeassistant"
    ]
    assert query["code_challenge_method"] == ["S256"]

    get_token = AsyncMock(return_value={})
    with patch.object(auth_providers, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback(
            "homeassistant", "ha_code", query["state"][0]
        )

    get_token.assert_awaited_once_with(
        "http://ha.local:8123", "ha_code", client_id="https://example.com", code_verifier=ANY
    )
    assert get_token.await_args is not None
    code_verifier = get_token.await_args.kwargs["code_verifier"]
    digest = hashlib.sha256(code_verifier.encode()).digest()
    assert query["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]
    assert result == AuthResult(success=False, error="No access token received from HA")


async def test_ha_login_callback_refuses_an_expired_state(
    auth_manager: AuthenticationManager,
) -> None:
    """A HA login that completes after its sign-in expired is refused without a token exchange."""
    state = await _start_ha_login(auth_manager)

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with (
        _monotonic_after(PENDING_LOGIN_TTL),
        patch.object(auth_providers, "get_token", get_token),
    ):
        result = await auth_manager.handle_oauth_callback("homeassistant", "ha_code", state)

    assert result == AuthResult(success=False, error="Invalid or expired state parameter")
    get_token.assert_not_awaited()
    assert state not in auth_manager.pending_logins._pending


async def test_ha_login_callback_refuses_a_sign_in_that_returns_to_the_app(
    auth_manager: AuthenticationManager,
) -> None:
    """A HA login started for the remote app can not be completed on the server's callback."""
    _register_oauth_provider(auth_manager)
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge="x" * 43,
        idp_code_verifier="login_verifier",
    )

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with patch.object(auth_providers, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("homeassistant", "ha_code", pending.state)

    assert result == AuthResult(success=False, error="Invalid or expired state parameter")
    get_token.assert_not_awaited()


async def test_ha_login_callback_refuses_a_malformed_code(
    auth_manager: AuthenticationManager,
) -> None:
    """A HA login callback with a code that is not URL safe never reaches Home Assistant."""
    _register_oauth_provider(auth_manager)
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.DIRECT,
        "http://ma.local:8095/auth/callback?provider_id=homeassistant",
        idp_code_verifier="login_verifier",
    )

    get_token = AsyncMock(return_value={"access_token": "ha_token"})
    with patch.object(auth_providers, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback(
            "homeassistant", "ha_code&client_id=x", pending.state
        )

    assert result == AuthResult(success=False, error="Invalid authorization code")
    get_token.assert_not_awaited()


async def test_starting_a_ha_login_drops_expired_ones(auth_manager: AuthenticationManager) -> None:
    """Abandoned HA logins are dropped once they expired and a new one starts."""
    abandoned = [await _start_ha_login(auth_manager) for _ in range(3)]

    with _monotonic_after(PENDING_LOGIN_TTL):
        state = await _start_ha_login(auth_manager)

    assert list(auth_manager.pending_logins._pending) == [state]
    assert not set(abandoned) & set(auth_manager.pending_logins._pending)


async def test_pending_ha_logins_are_capped(auth_manager: AuthenticationManager) -> None:
    """Starting a HA login beyond the limit is refused and keeps the pending ones valid."""
    states = [await _start_ha_login(auth_manager) for _ in range(MAX_PENDING_LOGINS)]

    with pytest.raises(RateLimited):
        await auth_manager.get_authorization_url("homeassistant")
    assert list(auth_manager.pending_logins._pending) == states

    get_token = AsyncMock(return_value={})
    with patch.object(auth_providers, "get_token", get_token):
        result = await auth_manager.handle_oauth_callback("homeassistant", "ha_code", states[0])
    assert result == AuthResult(success=False, error="No access token received from HA")
    get_token.assert_awaited_once()


async def test_concurrent_ha_logins_stay_within_the_limit(
    auth_manager: AuthenticationManager,
) -> None:
    """HA logins that start together while Home Assistant is slow to answer stay within the limit."""
    provider = _register_oauth_provider(auth_manager)
    ha_answers = asyncio.Event()

    async def slow_ha_url() -> str:
        await ha_answers.wait()
        return "http://ha.local:8123"

    with patch.object(provider, "_get_external_ha_url", slow_ha_url):
        starts = [
            asyncio.create_task(auth_manager.get_authorization_url("homeassistant"))
            for _ in range(MAX_PENDING_LOGINS + 10)
        ]
        await asyncio.sleep(0)
        ha_answers.set()
        results = await asyncio.gather(*starts, return_exceptions=True)

    assert len(auth_manager.pending_logins._pending) == MAX_PENDING_LOGINS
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
    mass = auth_manager.mass
    ha_config: HomeAssistantProviderConfig = {"ha_url": configured_url}
    provider = HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge="c" * 43,
        idp_code_verifier="ha_verifier",
    )

    with patch.object(mass, "get_provider", return_value=_connected_hass_provider(network_urls)):
        supported = await provider.supports_remote_app()
        auth_url = await provider.build_authorization_url(pending)

    assert supported is (expected_ha_url is not None)
    if expected_ha_url is None:
        assert auth_url is None
        return
    assert auth_url is not None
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
        (
            EXTERNAL_MA_URL,
            {"internal": INTERNAL_HA_URL, "external": "https://ha.lan"},
            "http://ha.local:8123",
        ),
        (EXTERNAL_MA_URL, None, "http://ha.local:8123"),
        (
            BASE_MA_URL,
            {"internal": INTERNAL_HA_URL, "external": EXTERNAL_HA_URL},
            "http://ha.local:8123",
        ),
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
    mass = auth_manager.mass
    provider = _oauth_provider(mass)
    redirect_uri = f"{callback_base}/auth/callback?provider_id=homeassistant"
    pending = auth_manager.pending_logins.start(
        "homeassistant", AuthTransport.DIRECT, redirect_uri, idp_code_verifier="ha_verifier"
    )

    with (
        _webserver_urls(BASE_MA_URL, EXTERNAL_MA_URL),
        patch.object(mass, "get_provider", return_value=_connected_hass_provider(network_urls)),
    ):
        auth_url = await provider.build_authorization_url(pending)

    assert auth_url is not None
    assert auth_url.startswith(f"{expected_ha_url}/auth/authorize?")
    query = parse_qs(urlparse(auth_url).query)
    assert query["client_id"] == [callback_base]
    assert query["redirect_uri"] == [redirect_uri]


async def test_ha_network_urls_are_reused_between_sign_in_listings(
    auth_manager: AuthenticationManager,
) -> None:
    """Listing the sign-in methods again does not ask Home Assistant for its URLs again."""
    mass = auth_manager.mass
    ha_config: HomeAssistantProviderConfig = {"ha_url": "http://supervisor/core/api"}
    provider = HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)
    hass_provider = _connected_hass_provider({"external": "https://ha.example.com"})

    with patch.object(mass, "get_provider", return_value=hass_provider):
        assert await provider.supports_remote_app()
        assert await provider.supports_remote_app()

    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


async def test_concurrent_sign_in_listings_share_one_ha_lookup(
    auth_manager: AuthenticationManager,
) -> None:
    """Sign-in listings that arrive together ask Home Assistant for its URLs once."""
    mass = auth_manager.mass
    ha_config: HomeAssistantProviderConfig = {"ha_url": "http://supervisor/core/api"}
    provider = HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)
    hass_provider = _connected_hass_provider({"external": "https://ha.example.com"})

    with patch.object(mass, "get_provider", return_value=hass_provider):
        results = await asyncio.gather(*(provider.supports_remote_app() for _ in range(5)))

    assert all(results)
    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


async def test_a_failed_ha_lookup_is_not_retried_right_away(
    auth_manager: AuthenticationManager,
) -> None:
    """After Home Assistant fails to report its URLs, listings wait before asking again."""
    mass = auth_manager.mass
    ha_config: HomeAssistantProviderConfig = {"ha_url": "http://supervisor/core/api"}
    provider = HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)
    hass_provider = _connected_hass_provider({})
    hass_provider.hass.send_command.side_effect = TimeoutError

    with patch.object(mass, "get_provider", return_value=hass_provider):
        assert not await provider.supports_remote_app()
        assert not await provider.supports_remote_app()

    hass_provider.hass.send_command.assert_awaited_once_with("network/url")


@pytest.mark.parametrize(
    ("disabled", "self_registration", "translation_key"),
    [(True, True, "user_account_disabled"), (False, False, "self_registration_disabled")],
    ids=["disabled_user", "self_registration_off"],
)
async def test_ha_login_exchange_refuses_a_user_that_may_not_sign_in(
    auth_manager: AuthenticationManager,
    disabled: bool,
    self_registration: bool,
    translation_key: str,
) -> None:
    """
    The remote app exchange refuses a disabled user and an unknown one without self-registration.

    :param disabled: Whether the linked user exists and is disabled (else no user exists).
    :param self_registration: Whether self-registration is allowed.
    :param translation_key: The expected translation key of the error.
    """
    mass = auth_manager.mass
    auth_manager.webserver.config.update({CONF_AUTH_ALLOW_SELF_REGISTRATION: self_registration})
    if disabled:
        await _create_user(auth_manager, "alice", ha_user_id="ha_alice", disabled=True)
    user_count = len(await auth_manager.list_users())
    provider = _register_oauth_provider(auth_manager)
    verifier = "client-verifier-" + "v" * 40
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.REMOTE,
        "https://app.music-assistant.io/auth/callback/",
        redirect_target="app",
        client_code_challenge=pkce_challenge(verifier),
        idp_code_verifier="ha_verifier",
    )
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=False, details=("alice", None, None)
    )
    get_token = AsyncMock(return_value={"access_token": "ha_token"})

    with (
        patch.object(mass, "get_provider", return_value=hass_provider),
        patch.object(auth_providers, "get_token", get_token),
        patch.object(
            provider, "_fetch_ha_user_id_via_websocket", AsyncMock(return_value="ha_alice")
        ),
    ):
        result = await auth_manager.exchange_authorization_code(pending.state, "ha_code", verifier)

    assert isinstance(result, AuthFailure)
    assert result.success is False
    assert result.translation_key == translation_key
    get_token.assert_awaited_once_with(
        "http://ha.local:8123",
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
    auth_manager: AuthenticationManager, internal_url_reachable: bool, tried_ha_urls: list[str]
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

    result = await _add_on_ha_login_callback(auth_manager, get_token, fetch_ha_user_id)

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
    auth_manager: AuthenticationManager, code_refused: bool, tried_ha_urls: list[str]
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

    result = await _add_on_ha_login_callback(auth_manager, get_token, fetch_ha_user_id)

    assert [ha_call.args[0] for ha_call in get_token.await_args_list] == tried_ha_urls
    assert result == AuthResult(success=False, error="Home Assistant did not accept the sign-in")
    fetch_ha_user_id.assert_not_awaited()


async def test_a_refused_ha_login_start_returns_429(auth_manager: AuthenticationManager) -> None:
    """Starting a HA login over HTTP while too many are pending answers with a 429."""
    webserver = auth_manager.mass.webserver
    request = make_mocked_request("GET", "/auth/authorize?provider_id=homeassistant")
    with patch.object(
        auth_manager, "get_authorization_url", AsyncMock(side_effect=RateLimited("busy"))
    ):
        response = await webserver._handle_auth_authorize(request)

    assert response.status == 429


async def _link_by_username(
    auth_manager: AuthenticationManager, ha_user_id: str, username: str, *, ha_admin: bool
) -> User | None:
    """
    Sign in the given Home Assistant user through get_or_create_ha_user.

    :param auth_manager: The authentication manager the user signs in with.
    :param ha_user_id: The Home Assistant user id signing in.
    :param username: The Home Assistant username.
    :param ha_admin: Whether Home Assistant reports the user as an admin.
    """
    mass = auth_manager.mass
    hass_provider = _ready_hass_provider(mass, ha_user_id, admin=ha_admin)
    with patch.object(mass, "get_provider", return_value=hass_provider):
        return await auth_providers.get_or_create_ha_user(
            mass, ha_user_id, username, None, None, allow_create=True
        )


@pytest.mark.parametrize(
    ("ha_admin", "ma_role", "allowed"),
    [
        (False, UserRole.ADMIN, False),
        (True, UserRole.ADMIN, True),
        (False, UserRole.USER, True),
    ],
    ids=["non_admin_to_admin", "admin_to_admin", "non_admin_to_user"],
)
async def test_ha_username_link_needs_ha_admin_for_an_admin_account(
    auth_manager: AuthenticationManager, ha_admin: bool, ma_role: UserRole, allowed: bool
) -> None:
    """
    Only a Home Assistant admin is linked by username to an admin account.

    :param ha_admin: Whether Home Assistant reports the user as an admin.
    :param ma_role: The role of the account with the same username.
    :param allowed: Whether the link is expected to be made.
    """
    existing = await auth_manager.create_user(username="alice", role=ma_role)

    if allowed:
        user = await _link_by_username(auth_manager, "ha_alice", "Alice", ha_admin=ha_admin)
        assert user is not None
        assert user.user_id == existing.user_id
        assert user.role == ma_role
    else:
        with pytest.raises(auth_providers.HomeAssistantLinkRefused):
            await _link_by_username(auth_manager, "ha_alice", "Alice", ha_admin=ha_admin)
    assert (await _get_ha_link(auth_manager, "ha_alice") is not None) is allowed
    assert len(await auth_manager.database.get_rows("users")) == 1


@pytest.mark.parametrize("exists", [True, False], ids=["system_user", "reserved_name_only"])
async def test_ha_username_link_refuses_the_system_account(
    auth_manager: AuthenticationManager, exists: bool
) -> None:
    """
    A Home Assistant user named like the system account is neither linked nor created.

    :param exists: Whether the Home Assistant system user exists already.
    """
    if exists:
        await auth_manager.get_homeassistant_system_user()

    with pytest.raises(auth_providers.HomeAssistantLinkRefused) as err:
        await _link_by_username(auth_manager, "ha_sys", HOMEASSISTANT_SYSTEM_USER, ha_admin=True)

    assert err.value.translation_key == "home_assistant_link_refused"

    assert await _get_ha_link(auth_manager, "ha_sys") is None
    assert len(await auth_manager.database.get_rows("users")) == int(exists)


async def test_ha_username_link_refuses_an_account_linked_to_another_ha_user(
    auth_manager: AuthenticationManager,
) -> None:
    """An account already linked to one Home Assistant user is not linked to another."""
    await _create_user(auth_manager, "alice", ha_user_id="ha_alice")

    with pytest.raises(auth_providers.HomeAssistantLinkRefused):
        await _link_by_username(auth_manager, "ha_other", "alice", ha_admin=True)

    assert await _get_ha_link(auth_manager, "ha_other") is None


async def test_ha_username_link_leaves_an_already_linked_admin_signing_in(
    auth_manager: AuthenticationManager,
) -> None:
    """An admin already linked to a non-admin Home Assistant user signs in as before."""
    existing = await auth_manager.create_user(username="alice", role=UserRole.ADMIN)
    await auth_manager.link_user_to_provider(existing, AuthProviderType.HOME_ASSISTANT, "ha_alice")

    user = await _link_by_username(auth_manager, "ha_alice", "renamed", ha_admin=False)

    assert user is not None
    assert user.user_id == existing.user_id
    assert user.role == UserRole.ADMIN


async def test_ha_username_link_returns_a_disabled_match_unlinked(
    auth_manager: AuthenticationManager,
) -> None:
    """A disabled account matched by username is returned for the caller to refuse."""
    existing = await _create_user(auth_manager, "alice", disabled=True)

    user = await _link_by_username(auth_manager, "ha_alice", "alice", ha_admin=False)

    assert user is not None
    assert user.user_id == existing.user_id
    assert not user.enabled
    assert await _get_ha_link(auth_manager, "ha_alice") is None


async def test_ingress_refuses_a_non_admin_matching_an_admin_account(
    auth_manager: AuthenticationManager,
) -> None:
    """An Ingress sign-in of a non-admin named like an admin account authenticates nobody."""
    mass = auth_manager.mass
    await auth_manager.create_user(username="alice", role=UserRole.ADMIN)
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=False, details=("alice", None, None)
    )
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}

    with _ingress_request(mass, headers, hass_provider=hass_provider) as request:
        user = await get_authenticated_user(request)

    assert user is None
    assert await _get_ha_link(auth_manager, "ha_alice") is None
    assert len(await auth_manager.database.get_rows("users")) == 1


def _connected_hass_provider(network_urls: dict[str, str | None] | None) -> MagicMock:
    """
    Return a mock hass provider whose Home Assistant reports the given URLs.

    :param network_urls: The URLs Home Assistant reports, None when it is not connected.
    """
    hass_provider = MagicMock()
    hass_provider.hass.connected = network_urls is not None
    hass_provider.hass.send_command = AsyncMock(return_value=network_urls)
    return hass_provider


def _register_oauth_provider(auth_manager: AuthenticationManager) -> HomeAssistantOAuthProvider:
    """
    Register a Home Assistant OAuth login provider on the auth manager and return it.

    :param auth_manager: The authentication manager to register the login provider on.
    """
    provider = _oauth_provider(auth_manager.mass)
    auth_manager.login_providers["homeassistant"] = provider
    return provider


async def _add_on_ha_login_callback(
    auth_manager: AuthenticationManager, get_token: AsyncMock, fetch_ha_user_id: AsyncMock
) -> AuthResult:
    """
    Complete a HA login as add-on, with Home Assistant on an internal and an external URL.

    :param auth_manager: The authentication manager the user signs in with.
    :param get_token: The mock that exchanges the code for Home Assistant tokens.
    :param fetch_ha_user_id: The mock that looks up the Home Assistant user of the tokens.
    """
    mass = auth_manager.mass
    ha_config: HomeAssistantProviderConfig = {"ha_url": "http://supervisor/core/api"}
    provider = HomeAssistantOAuthProvider(mass, "homeassistant", ha_config)
    auth_manager.login_providers["homeassistant"] = provider
    pending = auth_manager.pending_logins.start(
        "homeassistant",
        AuthTransport.DIRECT,
        "http://ma.local:8095/auth/callback",
        idp_code_verifier="login_verifier",
    )
    network_urls = {"internal": INTERNAL_HA_URL, "external": EXTERNAL_HA_URL, "cloud": None}
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=False, details=("alice", None, None)
    )
    with (
        patch.object(mass, "get_provider", return_value=hass_provider),
        patch.object(provider, "_get_network_urls", AsyncMock(return_value=network_urls)),
        patch.object(auth_providers, "get_token", get_token),
        patch.object(provider, "_fetch_ha_user_id_via_websocket", fetch_ha_user_id),
    ):
        return await auth_manager.handle_oauth_callback("homeassistant", "ha_code", pending.state)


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


async def _start_ha_login(auth_manager: AuthenticationManager) -> str:
    """
    Start a HA login and return its OAuth state.

    :param auth_manager: The authentication manager to start the login with.
    """
    if "homeassistant" not in auth_manager.login_providers:
        _register_oauth_provider(auth_manager)
    started = await auth_manager.get_authorization_url("homeassistant")
    assert started is not None
    return parse_qs(urlparse(started[0]).query)["state"][0]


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


def _picture_provider(
    mass: MusicAssistant, picture_path: str | None = HA_PICTURE_PATH, picture: bytes | None = None
) -> MagicMock:
    """
    Return a mock Home Assistant provider that knows the user "ha_alice" and its picture.

    :param mass: The server whose hass provider ready event is set.
    :param picture_path: The picture path of the user in Home Assistant, if any.
    :param picture: The image Home Assistant serves at that path, a transparent PNG by default.
    """
    if picture is None:
        buffer = BytesIO()
        Image.new("RGBA", (512, 256), (200, 30, 30, 128)).save(buffer, "PNG")
        picture = buffer.getvalue()
    hass_provider = _ready_hass_provider(
        mass, "ha_alice", admin=False, details=("alice", "Alice", picture_path)
    )
    hass_provider.resolve_image = AsyncMock(return_value=picture)
    return hass_provider


async def _sign_in_alice(mass: MusicAssistant, hass_provider: MagicMock, times: int = 1) -> None:
    """
    Sign "ha_alice" in through Ingress and wait until its picture is dealt with.

    :param mass: The minimal server serving the request.
    :param hass_provider: The mock Home Assistant provider.
    :param times: The number of requests sent at the same time.
    """
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}
    with _ingress_request(mass, headers, hass_provider=hass_provider):
        users = await asyncio.gather(
            *(auth_middleware.resolve_ingress_user(mass, headers) for _ in range(times))
        )
        assert all(users)
        await asyncio.gather(
            *(task for key, task in mass._tracked_tasks.items() if key.startswith("ha_picture"))
        )


async def _get_alice(auth_manager: AuthenticationManager) -> User:
    """
    Return the stored user that "ha_alice" signs in as.

    :param auth_manager: The authentication manager the user is stored in.
    """
    user = await auth_manager.get_user_by_provider_link(AuthProviderType.HOME_ASSISTANT, "ha_alice")
    assert user is not None
    return user


async def test_a_new_ha_user_gets_its_picture_stored_as_a_small_jpeg(
    auth_manager: AuthenticationManager,
) -> None:
    """The picture of a new Home Assistant user is kept in Music Assistant itself."""
    hass_provider = _picture_provider(auth_manager.mass)

    await _sign_in_alice(auth_manager.mass, hass_provider)

    avatar_url = (await _get_alice(auth_manager)).avatar_url
    assert avatar_url is not None
    assert avatar_url.startswith("data:image/jpeg;base64,")
    with Image.open(BytesIO(base64.b64decode(avatar_url.partition(",")[2]))) as image:
        assert image.format == "JPEG"
        assert image.size == (128, 64)
    hass_provider.resolve_image.assert_awaited_once_with(HA_PICTURE_PATH)


@pytest.mark.parametrize(
    ("avatar_url", "picture_path"),
    [
        ("https://ha.example.com/api/image/serve/previous/512x512", HA_PICTURE_PATH),
        ("http://192.168.1.2:8123/local/alice.jpg", "/local/alice.jpg"),
    ],
    ids=["uploaded", "local_file"],
)
async def test_a_stored_ha_picture_url_is_replaced_by_the_picture(
    auth_manager: AuthenticationManager, avatar_url: str, picture_path: str
) -> None:
    """
    A user whose picture is an address on Home Assistant gets the picture itself.

    :param avatar_url: The stored picture URL.
    :param picture_path: The picture path of the user in Home Assistant.
    """
    user = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    await auth_manager.update_user(user, avatar_url=avatar_url)

    await _sign_in_alice(auth_manager.mass, _picture_provider(auth_manager.mass, picture_path))

    stored = (await _get_alice(auth_manager)).avatar_url
    assert stored is not None
    assert stored.startswith("data:image/jpeg;base64,")


@pytest.mark.parametrize(
    "avatar_url",
    ["https://example.com/alice.jpg", "data:image/jpeg;base64,/9j/", "http://[not a url"],
    ids=["typed_by_the_user", "already_read", "malformed"],
)
async def test_another_stored_picture_is_kept_without_a_read(
    auth_manager: AuthenticationManager, avatar_url: str
) -> None:
    """
    A picture that is no address on Home Assistant is left alone, the name still refreshes.

    :param avatar_url: The stored picture.
    """
    user = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    await auth_manager.update_user(user, avatar_url=avatar_url)
    hass_provider = _picture_provider(auth_manager.mass)

    await _sign_in_alice(auth_manager.mass, hass_provider)

    stored = await _get_alice(auth_manager)
    assert stored.avatar_url == avatar_url
    assert stored.display_name == "Alice"
    hass_provider.resolve_image.assert_not_awaited()


async def test_a_cleared_picture_is_read_from_home_assistant_again(
    auth_manager: AuthenticationManager,
) -> None:
    """Clearing the picture picks up the current one, also when its path did not change."""
    mass = auth_manager.mass
    await _sign_in_alice(mass, _picture_provider(mass, "/local/alice.png"))
    user = await _get_alice(auth_manager)
    first = user.avatar_url
    await auth_manager.update_user(user, avatar_url="")
    buffer = BytesIO()
    Image.new("RGB", (64, 64), (0, 200, 0)).save(buffer, "PNG")

    await _sign_in_alice(mass, _picture_provider(mass, "/local/alice.png", buffer.getvalue()))

    second = (await _get_alice(auth_manager)).avatar_url
    assert first is not None
    assert second is not None
    assert second.startswith("data:image/jpeg;base64,")
    assert second != first


async def test_a_failed_picture_read_keeps_the_sign_in_and_waits_before_a_retry(
    auth_manager: AuthenticationManager,
) -> None:
    """A failed read leaves the stored value alone and is only tried again after a while."""
    mass = auth_manager.mass
    old_url = f"https://ha.example.com{HA_PICTURE_PATH}"
    user = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    await auth_manager.update_user(user, avatar_url=old_url)
    hass_provider = _picture_provider(mass)
    picture = hass_provider.resolve_image.return_value
    hass_provider.resolve_image.side_effect = [ClientConnectionError("gone"), picture]

    await _sign_in_alice(mass, hass_provider)
    await _sign_in_alice(mass, hass_provider)

    assert (await _get_alice(auth_manager)).avatar_url == old_url
    hass_provider.resolve_image.assert_awaited_once()

    auth_manager.ha_picture_retry_at[user.user_id] -= auth_providers.HA_PICTURE_RETRY_DELAY
    await _sign_in_alice(mass, hass_provider)

    stored = (await _get_alice(auth_manager)).avatar_url
    assert stored is not None
    assert stored.startswith("data:image/jpeg;base64,")


async def test_no_picture_in_home_assistant_means_no_read(
    auth_manager: AuthenticationManager,
) -> None:
    """A Home Assistant user without a picture signs in without one."""
    hass_provider = _picture_provider(auth_manager.mass, picture_path=None)

    await _sign_in_alice(auth_manager.mass, hass_provider)

    assert (await _get_alice(auth_manager)).avatar_url is None
    hass_provider.resolve_image.assert_not_awaited()


async def test_an_oversized_picture_is_not_stored(auth_manager: AuthenticationManager) -> None:
    """A picture that stays over the size limit is not stored."""
    hass_provider = _picture_provider(auth_manager.mass)

    with patch.object(auth_providers, "HA_PICTURE_MAX_LENGTH", 100):
        await _sign_in_alice(auth_manager.mass, hass_provider)

    assert (await _get_alice(auth_manager)).avatar_url is None
    hass_provider.resolve_image.assert_awaited_once()


async def test_a_picture_that_does_not_become_a_jpeg_is_not_stored(
    auth_manager: AuthenticationManager,
) -> None:
    """An SVG, which is not converted, is not stored."""
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    hass_provider = _picture_provider(auth_manager.mass, picture=svg)

    await _sign_in_alice(auth_manager.mass, hass_provider)

    assert (await _get_alice(auth_manager)).avatar_url is None
    hass_provider.resolve_image.assert_awaited_once()


async def test_sign_ins_at_the_same_time_read_the_picture_once_without_waiting_for_it(
    auth_manager: AuthenticationManager,
) -> None:
    """Parallel requests of one user are answered while a single read is still running."""
    mass = auth_manager.mass
    await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    hass_provider = _picture_provider(mass)
    picture: bytes = hass_provider.resolve_image.return_value
    answer = asyncio.Event()

    async def _slow_read(_path: str) -> bytes:
        await answer.wait()
        return picture

    hass_provider.resolve_image.side_effect = _slow_read
    headers = {"X-Remote-User-ID": "ha_alice", "X-Remote-User-Name": "alice"}
    with _ingress_request(mass, headers, hass_provider=hass_provider):
        async with asyncio.timeout(10):
            users = await asyncio.gather(
                *(auth_middleware.resolve_ingress_user(mass, headers) for _ in range(5))
            )
    assert all(user is not None and user.avatar_url is None for user in users)

    answer.set()
    await _sign_in_alice(mass, hass_provider)

    hass_provider.resolve_image.assert_awaited_once()
    assert (await _get_alice(auth_manager)).avatar_url is not None


async def test_a_picture_set_during_the_read_is_kept(auth_manager: AuthenticationManager) -> None:
    """A picture the user sets while the one of Home Assistant is read wins."""
    mass = auth_manager.mass
    user = await _create_user(auth_manager, "alice", ha_user_id="ha_alice")
    hass_provider = _picture_provider(mass)
    picture: bytes = hass_provider.resolve_image.return_value

    async def _read_while_the_user_sets_one(_path: str) -> bytes:
        await auth_manager.update_user(user, avatar_url="https://example.com/alice.jpg")
        return picture

    hass_provider.resolve_image.side_effect = _read_while_the_user_sets_one

    await _sign_in_alice(mass, hass_provider)

    assert (await _get_alice(auth_manager)).avatar_url == "https://example.com/alice.jpg"
